"""Small admission checks and actual owner-scoped relay/record round trip."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json

from analysis_evidence import MAX_BYTES, matches, query_contract, typed_result, metric_specs, successful_response, filters as normalize_filters
from analysis_scope import OwnedDashboard


def pure_checks():
    dashboard = OwnedDashboard("s", "user_alpha", "ws_alpha", 2, None, None, "cost")
    metrics = [{"expressionType": "SQL", "label": "마진율",
                "sqlExpression": "SUM(gross_profit)/NULLIF(SUM(revenue),0)"}]
    params = {"datasource": "16__table", "groupby": ["product"], "metrics": metrics, "row_limit": 500}
    filters = [{"col": "product", "op": "IN", "val": ["A"]},
               {"col": "invoice_month", "op": "IN", "val": ["2026-02-01"]}]
    body = {"datasource": {"id": 16, "type": "table"},
            "queries": [{"columns": ["product"], "metrics": metrics, "filters": filters, "row_limit": 500}],
            "form_data": {"datasource": "16__table", "groupby": ["product"], "metrics": metrics,
                          "viz_type": "table", "dashboardId": 2, "extra_form_data": {"filters": filters}}}
    source = {"bi_id": 16, "contract": "cost_profit"}
    scope = query_contract(body, dashboard, params, source)
    pin = {"scope": scope}
    now = datetime.now(timezone.utc) - timedelta(seconds=1)
    result = {"result": [{"status": "success", "error": None, "data": [{"product": "A", "마진율": 0.4}],
             "colnames": ["product", "마진율"], "coltypes": [1, 0], "rowcount": 1,
             "queried_dttm": now.isoformat(), "is_cached": None, "cached_dttm": None, "query": "fixed query"}]}
    assert typed_result(pin, json.dumps(result).encode())[0]["rows"] == [{"product": "A", "margin_ratio": "0.4"}]

    def rejects(function, *args):
        try:
            function(*args)
        except (ValueError, KeyError, TypeError):
            return
        raise AssertionError("invalid evidence accepted")

    for key, value in [("status", "failed"), ("error", "bad"), ("rowcount", 501),
                       ("coltypes", [1, 1]), ("colnames", ["product", "other"]),
                       ("queried_dttm", None), ("queried_dttm", (now + timedelta(days=1)).isoformat()),
                       ("queried_dttm", "0001-01-01T00:00:00+14:00"),
                       ("cached_dttm", "invalid")]:
        changed = deepcopy(result)
        changed["result"][0][key] = value
        rejects(typed_result, pin, json.dumps(changed).encode())
        if key in {"status", "error", "rowcount"}:
            assert not successful_response(json.dumps(changed).encode())
    for value in [True, "0.4", float("nan"), float("inf")]:
        changed = deepcopy(result)
        changed["result"][0]["data"][0]["마진율"] = value
        rejects(typed_result, pin, json.dumps(changed).encode())
    category = deepcopy(result)
    category["result"][0].update(data=[{"category": None, "sum_revenue": 300}], colnames=["category", "sum_revenue"])
    rejects(typed_result, {"scope": {**scope, "dimensions": ["category"], "filters": [],
        "metrics": metric_specs(["sum_revenue"])}}, json.dumps(category).encode())
    changed = deepcopy(result)
    changed["result"].append(changed["result"][0])
    rejects(typed_result, pin, json.dumps(changed).encode())
    rejects(typed_result, pin, b" " * (MAX_BYTES + 1))
    for key, value in [("post_processing", [{"operation": "pivot"}]), ("row_limit", 501),
                       ("row_limit", 1),
                       ("extras", {"where": "1=1"}), ("metrics", ["sum_revenue"]),
                       ("orderby", [[{**metrics[0], "sqlExpression": "MAX(secret)"}, True]])]:
        changed = deepcopy(body)
        changed["queries"][0][key] = value
        rejects(query_contract, changed, dashboard, params, source)
    changed = deepcopy(body)
    changed["queries"].append(changed["queries"][0])
    rejects(query_contract, changed, dashboard, params, source)
    rejects(normalize_filters, [{"col": "product", "op": "IN", "val": ["A"]},
                               {"col": "product", "op": "IN", "val": ["B"]}], "cost")
    rejects(normalize_filters, [{"col": "region", "op": "IN", "val": ["Seoul"]},
                               {"col": "region", "op": "IN", "val": ["Busan"]}], "mini_erp")
    assert normalize_filters([{"col": "region", "op": "IN", "val": ["Seoul", "Busan"]},
                              {"col": "region", "op": "IN", "val": ["Busan"]}], "mini_erp") == [
        {"column": "region", "operator": "IN", "values": ["Busan"]}]
    region_scope = {"filters": [{"column": "region", "values": ["Busan"]}], "period_scope": "all_fixture_dates"}
    region_state = {"filters": [{"column": "region", "values": ["Seoul"]}], "chart_selection": {"values": ["Busan"]}}
    assert not matches(region_scope, region_state)
    assert not matches({"filters": [], "period_scope": "all_fixture_dates"}, region_state)
    region_state["filters"][0]["values"] = ["Seoul", "Busan"]
    region_state["chart_selection"]["values"] = ["Busan", "Daegu"]
    assert matches(region_scope, region_state)
    assert not matches({**region_scope, "filters": [{"column": "region", "values": ["Busan", "Daegu"]}]}, region_state)
    state = {"filters": [{"column": f["col"], "values": f["val"]} for f in filters], "chart_selection": None}
    assert matches(scope, state)
    state["filters"][0]["values"] = ["B"]
    assert not matches(scope, state)
    # A whole-period chart never becomes a February-only record.
    months = {"scope": {"dimensions": ["invoice_month", "product"], "filters": [f for f in scope["filters"] if f["column"] == "product"],
              "metrics": metric_specs(["가중 단위원가 (KRW/ea)"]), "period_scope": "all_closed_months", "result_limit": 500}}
    changed = deepcopy(result)
    changed["result"][0].update(data=[{"invoice_month": 1769904000000.0, "product": "A", "가중 단위원가 (KRW/ea)": 120.0}],
        colnames=["invoice_month", "product", "가중 단위원가 (KRW/ea)"], coltypes=[2, 1, 0])
    assert typed_result(months, json.dumps(changed).encode())[0]["rows"][0]["invoice_month"] == "2026-02-01"
    print("D1 pure admission: decimal/schema/size/query/freshness/scope checks passed")


def forwarding_check():
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread
    import os
    from app import forward_superset_request, chart_query_filter_groups, selection_from_query, REGION_FILTER_ID
    chart = {"form_data": {"slice_id": 1, "dashboardId": 1, "viz_type": "table", "groupby": ["category"]},
             "queries": [{"columns": ["category"], "filters": []}]}
    dashboard = OwnedDashboard("s", "user_alpha", "ws_alpha", 1, 2, 1)
    raw_chart = json.dumps(chart).encode()
    assert chart_query_filter_groups(raw_chart, dashboard) == []
    duplicate_chart = raw_chart[:-1] + b',"queries":' + json.dumps(chart["queries"]).encode() + b'}'
    assert chart_query_filter_groups(duplicate_chart, dashboard) is None
    native = [{"native_filter_id": REGION_FILTER_ID, "values": ["Seoul"]}]
    assert selection_from_query(native, [["Seoul"], ["Busan"]]) == ["Busan"]
    assert selection_from_query(native, [["Seoul"]]) is None
    assert selection_from_query(native, [["Seoul"], ["Seoul", "Busan"]]) == ["Busan", "Seoul"]
    try:
        selection_from_query([], [["Seoul"], ["Busan"]])
    except ValueError:
        pass
    else:
        raise AssertionError("empty chart intersection became a clear event")
    payload = b"x" * (MAX_BYTES + 10000)
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)
        def log_message(self, *_):
            pass
    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    old = os.environ.get("SUPERSET_INTERNAL_URL")
    try:
        os.environ["SUPERSET_INTERNAL_URL"] = f"http://127.0.0.1:{server.server_port}"
        status, _, response = forward_superset_request("POST", "/", b"{}", {}, MAX_BYTES)
        import asyncio
        async def collect():
            chunks = []
            async for chunk in response.body_iterator:
                chunks.append(chunk)
            await response.background()
            return b"".join(chunks)
        assert status == 200 and asyncio.run(collect()) == payload
    finally:
        if old is None:
            os.environ.pop("SUPERSET_INTERNAL_URL", None)
        else:
            os.environ["SUPERSET_INTERNAL_URL"] = old
        server.shutdown()
        server.server_close()
    print("D1 over-limit upstream body preserved by bounded streaming")


def public_checks():
    from app import connect
    from validate_m2_2 import client, request, require
    from validate_m3_4 import chart_body, relay_request, raw_request
    from scoped_query import superset_query_client
    from superset_client import SupersetClient, SupersetError
    import os
    alpha, other = client("user_alpha", "ws_alpha"), client("user_alpha", "ws_alpha")
    _, session = request(alpha, "GET", "/api/session")
    _, csrf = request(alpha, "GET", "/api/v1/security/csrf_token/")
    mini = session["dashboard"]["superset_dashboard_id"]
    with connect() as connection:
        chart, region_chart = connection.execute("SELECT category_chart_id,region_chart_id FROM workspace_dashboards WHERE superset_dashboard_id=%s", (mini,)).fetchone()
    status, metadata = request(alpha, "GET", f"/api/v1/chart/{chart}")
    require(status == 200, "mini metadata")
    dataset = metadata["result"]["datasource_id"]
    body = chart_body(mini, chart, dataset, ["Seoul"])
    body["force"] = True
    status, response = relay_request(alpha, "POST", f"/api/v1/chart/data?dashboard_id={mini}", body, csrf["result"])
    require(status == 200, "mini actual relay")
    base = f"/api/workspaces/ws_alpha/sessions/{session['session_id']}/dashboards/{mini}"
    status, records = request(alpha, "GET", base + "/evidence")
    require(status == 200 and len(records["records"]) == 1, f"mini evidence admission {status}")
    evidence = records["records"][0]
    rows = {row["category"]: Decimal(row["category_revenue"]) for row in evidence["result"]["rows"]}
    require(rows == {"Hardware": Decimal("520"), "Software": Decimal("850")}, "mini literal values")
    require(evidence["eligibility"]["current_eligible"], "mini current scope")
    require(request(other, "GET", base + "/evidence/" + evidence["id"])[0] == 404, "evidence session leak")
    status, saved = request(alpha, "GET", base + "/evidence/" + evidence["id"])
    require(status == 200 and saved == evidence, "immutable detail")
    busan = chart_body(mini, chart, dataset, ["Busan"])
    busan["force"] = True
    require(relay_request(alpha, "POST", f"/api/v1/chart/data?dashboard_id={mini}", busan, csrf["result"])[0] == 200, "Busan-only evidence")
    conflict_mask = {
        "NATIVE_FILTER-region": {"id": "NATIVE_FILTER-region",
            "extraFormData": {"filters": [{"col": "region", "op": "IN", "val": ["Seoul"]}]},
            "filterState": {"value": ["Seoul"]}},
        str(region_chart): {"extraFormData": {"filters": [{"col": "region", "op": "IN", "val": ["Busan"]}]},
            "filterState": {"value": [["Busan"]], "selectedValues": ["Busan"]}},
    }
    require(relay_request(alpha, "POST", f"/api/v1/dashboard/{mini}/filter_state?tab_id=d1-conflict",
        {"value": json.dumps(conflict_mask)}, csrf["result"])[0] == 201, "native/cross conflict setup")
    status, conflicted = request(alpha, "GET", base + "/evidence")
    require(status == 200 and len(conflicted["records"]) == 2
        and all(not item["eligibility"]["current_eligible"] for item in conflicted["records"]),
        "disjoint native/cross filters reused old regional evidence")
    require(relay_request(alpha, "POST", f"/api/v1/dashboard/{mini}/filter_state?tab_id=d1-native-only",
        {"value": json.dumps({"NATIVE_FILTER-region": conflict_mask["NATIVE_FILTER-region"]})}, csrf["result"])[0] == 201,
        "native-only setup before query-derived cross scope")
    empty_query = deepcopy(body)
    empty_filters = [{"col": "region", "op": "IN", "val": [region]} for region in ["Seoul", "Busan"]]
    empty_query["queries"][0]["filters"] = empty_filters
    empty_query["form_data"]["extra_form_data"]["filters"] = empty_filters
    status, empty_result = relay_request(alpha, "POST", f"/api/v1/chart/data?dashboard_id={mini}", empty_query, csrf["result"])
    require(status == 200 and empty_result["result"][0]["rowcount"] == 0, "actual disjoint query result")
    status, conflicted = request(alpha, "GET", base + "/evidence")
    require(status == 200 and len(conflicted["records"]) == 2
        and all(not item["eligibility"]["current_eligible"] for item in conflicted["records"]),
        "empty query cleared cross-filter scope and reused old evidence")
    endpoint = f"/internal/evidence-binding/{dataset}"
    allowed = superset_query_client("user_alpha")._request("GET", endpoint, None, {200}, "endpoint")["result"]
    require(set(allowed) == {"database_uuid", "dataset_uuid", "host", "port", "database",
        "username", "schema", "table", "custom_connection", "identity_override", "access_fingerprint"}, "metadata endpoint field leak")
    require(isinstance(allowed["access_fingerprint"], str) and len(allowed["access_fingerprint"]) == 64
        and all(char in "0123456789abcdef" for char in allowed["access_fingerprint"]), "RLS fingerprint schema")
    for principal, path in [
        (SupersetClient(os.environ["SUPERSET_INTERNAL_URL"]), endpoint),
        (superset_query_client("user_beta"), endpoint),
        (superset_query_client("user_alpha"), "/internal/evidence-binding/999999999"),
    ]:
        try:
            principal._request("GET", path, None, {200}, "denied endpoint")
        except SupersetError as error:
            require(error.status in {401, 403, 404}, "unexpected endpoint denial")
        else:
            raise AssertionError("metadata endpoint crossed access boundary")
    require(raw_request(alpha, "GET", endpoint)[0] == 404, "public internal endpoint")
    cost = next(item["superset_dashboard_id"] for item in session["dashboards"] if item["kind"] == "cost")
    cost_base = f"/api/workspaces/ws_alpha/sessions/{session['session_id']}/dashboards/{cost}"
    with connect() as connection:
        binding = connection.execute("SELECT binding_json FROM workspace_dashboards WHERE superset_dashboard_id=%s", (cost,)).fetchone()[0]
    mask = {f"NATIVE_FILTER-cost-{key}": {"id": f"NATIVE_FILTER-cost-{key}",
        "extraFormData": {"filters": [{"col": column, "op": "IN", "val": values}]},
        "filterState": {"value": values}} for key, column, values in [
            ("product", "product", ["A"]), ("month", "invoice_month", ["2026-02-01"]) ]}
    require(relay_request(alpha, "POST", f"/api/v1/dashboard/{cost}/filter_state?tab_id=d1", {"value": json.dumps(mask)}, csrf["result"])[0] == 201, "cost filter")
    for chart_id, definition in binding["charts"].items():
        columns = definition["params"]["groupby"]
        if columns not in (["product"], ["invoice_month", "product"]) or definition["params"]["viz_type"] != "table":
            continue
        if columns == ["invoice_month", "product"] and len(definition["params"]["metrics"]) != 3:
            continue
        if columns == ["invoice_month", "product"] and definition["params"]["metrics"][0]["label"] != "수량 (ea)":
            continue
        query = deepcopy(definition["query_context"])
        actual_filters = [{"col": "product", "op": "IN", "val": ["A"]}]
        if columns == ["product"]:
            actual_filters.append({"col": "invoice_month", "op": "IN", "val": ["2026-02-01"]})
        query["force"] = True
        query["queries"][0]["filters"] = actual_filters
        query["form_data"] = {**definition["params"], "slice_id": int(chart_id),
            "dashboardId": cost, "extra_form_data": {"filters": actual_filters}}
        require(relay_request(alpha, "POST", f"/api/v1/chart/data?dashboard_id={cost}", query, csrf["result"])[0] == 200, "cost chart relay")
    status, records = request(alpha, "GET", cost_base + "/evidence")
    require(status == 200, "cost evidence GET")
    indexed = {r["origin"].get("contract"): r for r in records["records"]}
    require(set(indexed) == {"cost_profit", "cost_months"}, "exact registered cost tables")
    require(Decimal(indexed["cost_profit"]["result"]["rows"][0]["gross_profit"]) == Decimal("6400"), "cost literal profit")
    require({r["invoice_month"]: Decimal(r["unit_cost"]) for r in indexed["cost_months"]["result"]["rows"]}.get("2026-01-01") == Decimal("100"), "whole-month scope")
    require(request(alpha, "POST", cost_base + "/cost-runs", {})[0] == 200, "native saved cost")
    status, wrapped = request(alpha, "GET", cost_base + "/evidence")
    require(status == 200 and any(r.get("result_ref", {}).get("kind") == "cost" for r in wrapped["records"]), "owned native result reference")
    for record in wrapped["records"]:
        if "result_ref" in record:
            require(record["provenance"]["queried_at"] is None and not record["eligibility"]["current_eligible"], "legacy run timestamp invented")
    storage_checks(alpha, csrf["result"], mini, base, body)
    print("D1 public relay and immutable owner evidence passed")


def storage_checks(alpha, csrf, dashboard_id, base, chart):
    """Local synthetic runtime only; transaction exit always releases each lock."""
    from time import monotonic
    from app import connect
    from validate_m2_2 import request, require
    from validate_m3_4 import relay_request
    path = f"/api/v1/chart/data?dashboard_id={dashboard_id}"
    for table in ("analytical_evidence", "evidence_chart_requests"):
        with connect() as connection:
            connection.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
            if table == "analytical_evidence":
                started = monotonic()
                status, payload = request(alpha, "GET", base + "/evidence")
                require(status == 503 and isinstance(payload.get("detail"), str)
                    and monotonic() - started < 3, "locked evidence read did not fail bounded")
            started = monotonic()
            status, payload = relay_request(alpha, "POST", path, chart, csrf)
            require(status == 503 and isinstance(payload.get("detail"), str)
                and monotonic() - started < 3, "locked evidence write/sequence did not fail bounded")
        require(relay_request(alpha, "POST", path, chart, csrf)[0] == 200, "chart failed after metadata lock release")
        require(request(alpha, "GET", base + "/evidence")[0] == 200, "evidence failed after metadata lock release")
    print("D1 evidence storage and sequence locks: bounded 503 and recovery passed")


if __name__ == "__main__":
    import sys
    pure_checks()
    forwarding_check()
    if "--pure" not in sys.argv:
        public_checks()
