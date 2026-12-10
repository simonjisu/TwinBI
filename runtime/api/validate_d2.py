"""Small deterministic boundary check. Independent acceptance uses separate literal oracles."""

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
from datetime import datetime, timedelta, timezone
from uuid import UUID
from uuid import uuid4
from unittest.mock import MagicMock, patch
import json

from analysis_scope import OwnedDashboard
from analysis_evidence import metric_specs, MINI_DATASET
from evidence_retrieval import Intent, create, retrieve, language_baseline, make_card, claims_for, record_hash


def unit_cost_comparison_checks(record, dashboard, state):
    intent = Intent(metric="unit_cost", scope="compare").model_dump()
    assert claims_for([object()], intent) == []  # Reject before reading cards or doing arithmetic.
    for index, (message, amounts) in enumerate([
        ("전월보다 얼마나 올랐어?", ("120", "210")),
        ("A와 B의 단위원가 차이", ("999", "1")),
        ("another wording", (None, "0")),
    ]):
        current, previous = deepcopy(record), deepcopy(record)
        current["id"], previous["id"] = f"current-{index}", f"previous-{index}"
        previous["scope"]["filters"][0]["values"] = ["B"]
        for item, amount in zip((current, previous), amounts):
            item["scope"]["metrics"] = metric_specs(["가중 단위원가 (KRW/ea)"])
            item["result"] = {"rows": [{"product": item["scope"]["filters"][0]["values"][0], "unit_cost": amount}]}
        parent = {"status": "resolved", "selected": [previous["id"]]}
        cards = [make_card(item, dashboard, intent, "질문 당시") for item in (current, previous)]
        assert claims_for(cards, intent) == []
        for scope in ("current", "previous"):
            assert claims_for(cards[:1], {**intent, "scope": scope})[0]["value_paths"] == ["rows.0.unit_cost"]
        # Period/ID/values cannot enable this unsupported scalar comparison path.
        changed = deepcopy(cards)
        changed[0].update(evidence_id="another-id", scope="another product and period")
        assert claims_for(changed, intent) == []
        body = {"message": message, "intent": intent, "parent_turn_id": "parent", "idempotency_key": str(uuid4())}
        def read(_connect, _dashboard, _state, evidence_id=None):
            return previous if evidence_id else {"records": [current, previous]}
        for model in (False, True):
            reservation = {"turn_id": "reserved", "request_hash": "reserved-hash"} if model else None
            resolver = {"decision": "resolved", "reason": "model_proposal", "model_called": True,
                "model_output_contract": "d3-difference-ref-plan-v1",
                "model_plan_selection": {"status": "resolved", "plan_ref": "unchanged-native-selection"},
                "catalog_decision": {"status": "resolved", **intent, "candidate_refs": [current["id"], previous["id"]]},
                "source_binding": {"diagnostic": "original attempted pair"},
                "candidate_hashes": {item["id"]: record_hash(item) for item in (current, previous)},
                "expected_selected": [current["id"], previous["id"]], "history_hashes": {}} if model else None
            original_resolver = deepcopy(resolver)
            database = MagicMock()
            database.__enter__.return_value = database
            def execute(query, *_):
                cursor = MagicMock()
                cursor.fetchone.return_value = ("reserved", "reserved-hash", {"status": "resolving", "question_state": state,
                    "resolver": {"deadline": (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()}}) if model and "request_hash,evidence_json" in query else None
                return cursor
            database.execute.side_effect = execute
            with patch("evidence_retrieval.aer.read", side_effect=read), patch("evidence_retrieval.get", return_value=parent), patch(
                    "evidence_retrieval.find_owned_dashboard", return_value=dashboard):
                result = create(lambda: database, dashboard, state, body, resolver=resolver, reservation=reservation)
            assert result["status"] == "needs_evidence" and result["reason"] == "unit_cost_comparison_requires_approved_basis"
            assert result["selected_hashes"] == {} and all(result[key] == [] for key in ("selected", "cards", "claims"))
            assert not any(item["selected"] for item in result["decisions"])
            assert result["assistant_message"] == "단위원가 비교에는 승인된 비교 근거가 필요합니다. 새 계산은 실행하지 않았습니다."
            assert result["new_business_queries"] == result["new_mcp_calls"] == 0
            if model:
                assert resolver["final_status"] == "needs_evidence" and resolver["model_selection_accepted"] is False
                assert all(resolver[key] == original_resolver[key] for key in original_resolver)
                for status, reason in [("ambiguous", "resolver_selection_disagrees_with_server"),
                                       ("needs_evidence", "model_needs_evidence"),
                                       ("needs_evidence", "server_refresh_required")]:
                    withheld = deepcopy(original_resolver)
                    if status == "ambiguous":
                        withheld["expected_selected"].reverse()
                    else:
                        withheld.update(decision=status, reason=reason)
                    with patch("evidence_retrieval.aer.read", side_effect=read), patch("evidence_retrieval.get", return_value=parent), patch(
                            "evidence_retrieval.find_owned_dashboard", return_value=dashboard):
                        prior_status = create(lambda: database, dashboard, state, body, resolver=withheld, reservation=reservation)
                    assert prior_status["status"] == status and prior_status["reason"] == reason
                    assert prior_status["selected_hashes"] == {} and all(prior_status[key] == [] for key in ("selected", "cards", "claims"))
                    assert not any(item["selected"] for item in prior_status["decisions"])
                    assert withheld["final_status"] == status and withheld["model_selection_accepted"] is False
                    assert withheld["model_plan_selection"] == original_resolver["model_plan_selection"]
        # Existing idempotent wrong answers remain immutable, rather than being rewritten.
        old = {"assistant_message": "과거 -90 원/개 오답 원본", "status": "resolved"}
        database = MagicMock(); database.__enter__.return_value = database
        from analysis_evidence import digest
        database.execute.return_value.fetchone.return_value = ("old-turn", digest({key: value for key, value in body.items() if key != "idempotency_key"}))
        with patch("evidence_retrieval.get", return_value=old), patch("evidence_retrieval.aer.read") as unused:
            assert create(lambda: database, dashboard, state, body) is old
            unused.assert_not_called()


def pure_checks():
    dashboard = OwnedDashboard("session", "user_alpha", "ws_alpha", 2, None, None, "cost",
        UUID("11111111-1111-1111-1111-111111111111"), {"source_id": "source", "position": {
            "TAB-profit": {"type": "TAB", "meta": {"text": "상품 수익성"}},
            "CHART-2": {"parents": ["TAB-profit"], "meta": {"chartId": 2, "sliceName": "상품별 수익성 · 선택 월"}},
        }})
    state = {"filters": [{"column": "product", "values": ["A"]},
                          {"column": "invoice_month", "values": ["2026-02-01"]}],
             "chart_selection": None, "active_tabs": ["TAB-profit"], "revision": 2}
    record = {"id": "a", "owner": {"session_id": "session", "workspace_id": "ws_alpha",
        "dashboard_id": 2, "source_id": "source", "dataset_id": str(dashboard.dataset_id)},
        "origin": {"kind": "chart", "chart_id": 2, "contract": "cost_profit"},
        "scope": {"metrics": metric_specs(["매출총이익 (KRW)", "마진율"]), "dimensions": ["product"],
                  "period_scope": "selected_month", "policy_version": "w1-v1",
                  "filters": [{"column": f["column"], "values": f["values"], "operator": "IN"} for f in state["filters"]]},
        "result": {"rows": [{"product": "A", "gross_profit": "6400", "margin_ratio": "0.4"}]},
        "provenance": {"queried_at": "2026-10-22T01:00:00+00:00"},
        "eligibility": {"within_ttl": True}}
    intent = Intent(metric="gross_profit").model_dump()
    wrong = deepcopy(record)
    wrong["id"] = "wrong-scope"
    wrong["scope"]["filters"][0]["values"] = ["B"]
    wrong_source = deepcopy(record)
    wrong_source["id"] = "wrong-source"
    wrong_source["owner"]["source_id"] = "other"
    result = retrieve([wrong, wrong_source, record], dashboard, state, intent)
    assert result["selected"] == ["a"]
    assert {d["reason"] for d in result["decisions"]} >= {"scope_mismatch", "source_or_owner_mismatch"}
    for key, value, reason in [("unit", "USD", "unit_mismatch"), ("id", "revenue", "metric_mismatch")]:
        bad = deepcopy(record)
        bad["scope"]["metrics"][0][key] = value
        assert retrieve([bad], dashboard, state, intent)["decisions"][0]["reason"] == reason
    bad = deepcopy(record)
    bad["scope"]["policy_version"] = "different"
    assert retrieve([bad], dashboard, state, intent)["status"] == "needs_evidence"
    bad = deepcopy(record)
    bad["scope"].update(period_scope="all_closed_months", dimensions=["invoice_month", "product"])
    assert retrieve([bad], dashboard, state, intent)["decisions"][0]["reason"] == "grain_or_period_mismatch"
    old = deepcopy(record)
    old["eligibility"]["within_ttl"] = False
    assert retrieve([old], dashboard, state, intent)["decisions"][0]["reason"] == "refresh_required"
    refreshed = deepcopy(record)
    refreshed.update(id="new")
    refreshed["provenance"]["queried_at"] = "2026-10-22T01:00:01+00:00"
    assert retrieve([record, refreshed], dashboard, state, intent)["selected"] == ["new"]
    conflict = deepcopy(record)
    conflict.update(id="conflict")
    conflict["result"]["rows"][0]["gross_profit"] = "6401"
    assert retrieve([record, conflict], dashboard, state, intent)["status"] == "ambiguous"
    duplicate = deepcopy(record)
    duplicate["id"] = "duplicate"
    assert retrieve([record, duplicate], dashboard, state, intent)["status"] == "resolved"
    multi = deepcopy(record)
    multi["result"]["rows"].append({"product": "B", "gross_profit": "6300", "margin_ratio": "0.3"})
    assert retrieve([multi], dashboard, state, intent)["status"] == "ambiguous"
    baseline = language_baseline([record, wrong], "이 상품의 이익은?")
    assert baseline == language_baseline([wrong, record], "이 상품의 이익은?")
    changed = deepcopy(record)
    changed["provenance"]["queried_at"] = "2099-01-01T00:00:00+00:00"
    changed["eligibility"]["within_ttl"] = False
    assert language_baseline([changed], "이 상품의 이익은?") == language_baseline([record], "이 상품의 이익은?")
    assert record_hash(changed) != record_hash(record)
    changed = deepcopy(record)
    changed["eligibility"]["within_ttl"] = False
    assert record_hash(changed) == record_hash(record)
    current = deepcopy(record)
    current["result"]["rows"][0].update(product="B", margin_ratio="0.3")
    current["scope"]["filters"][0]["values"] = ["B"]
    ratio = Intent(metric="margin_ratio", scope="compare").model_dump()
    cards = [make_card(current, dashboard, ratio, "질문 당시"), make_card(record, dashboard, ratio, "이전 답변")]
    claims = claims_for(cards, ratio)
    assert claims[-1]["text"] == "현재 − 이전: -10%p"
    assert claims[-1]["calculation"] == "30% − 40% = -10%p"
    assert claims[0]["value_paths"] == ["rows.0.margin_ratio"]
    unit_cost_comparison_checks(record, dashboard, state)
    mini = replace(dashboard, dashboard_id=1, region_chart_id=1, category_chart_id=2,
                   kind="mini_erp", dataset_id=None, binding=None)
    category = deepcopy(record)
    category.update(origin={"kind": "chart", "chart_id": 2, "contract": "mini_category"},
        scope={"metrics": metric_specs(["sum_revenue"]), "dimensions": ["category"], "result_limit": 100,
               "period_scope": "all_fixture_dates", "policy_version": "mini_erp_v1",
               "filters": [{"column": "region", "values": ["Seoul"], "operator": "IN"}]},
        result={"rows": [{"category": "Software", "category_revenue": "850"},
                          {"category": "Hardware", "category_revenue": "520"}]})
    category["owner"].update(dashboard_id=1, dataset_id=MINI_DATASET, source_id="fixture:mini_erp_v1")
    region_state = {"active_tabs": ["TAB-category"], "filters": [], "chart_selection": {"values": ["Seoul"]}}
    rank = Intent(metric="category_revenue", operation="rank").model_dump()
    assert retrieve([category], mini, region_state, rank)["selected"] == ["a"]
    card = make_card(category, mini, rank, "질문 당시")
    assert card["values"][0]["value"] == "850" and len(card["values"]) == 1
    region_state["filters"] = [{"column": "region", "values": ["Busan"]}]
    assert retrieve([category], mini, region_state, rank)["status"] == "needs_evidence"
    print("D2 pure: metric/unit/source/grain/policy/scope/TTL/latest/ambiguity/link/citations/baseline passed")


def public_checks():
    from app import connect
    from validate_m2_2 import client, request, require
    from validate_m3_4 import chart_body, relay_request
    alpha, other = client("user_alpha", "ws_alpha"), client("user_alpha", "ws_alpha")
    _, session = request(alpha, "GET", "/api/session")
    _, csrf = request(alpha, "GET", "/api/v1/security/csrf_token/")
    cost_id = next(item["superset_dashboard_id"] for item in session["dashboards"] if item["kind"] == "cost")
    cost_base = f"/api/workspaces/ws_alpha/sessions/{session['session_id']}/dashboards/{cost_id}"
    with connect() as connection:
        binding = connection.execute("SELECT binding_json FROM workspace_dashboards WHERE superset_dashboard_id=%s", (cost_id,)).fetchone()[0]

    def counts():
        with connect() as connection:
            return [connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in ("cost_runs", "mcp_function_runs", "workflow_graph_runs")]

    def cost(product):
        mask = {f"NATIVE_FILTER-cost-{key}": {"id": f"NATIVE_FILTER-cost-{key}",
            "extraFormData": {"filters": [{"col": column, "op": "IN", "val": values}]},
            "filterState": {"value": values}} for key, column, values in [
                ("product", "product", [product]), ("month", "invoice_month", ["2026-02-01"]) ]}
        require(relay_request(alpha, "POST", f"/api/v1/dashboard/{cost_id}/filter_state?tab_id=d2", {"value": json.dumps(mask)}, csrf["result"])[0] == 201, "D2 cost filter")
        for chart_id, definition in binding["charts"].items():
            if definition["params"]["groupby"] != ["product"] or definition["params"]["viz_type"] != "table":
                continue
            query = deepcopy(definition["query_context"])
            actual = [{"col": "product", "op": "IN", "val": [product]},
                      {"col": "invoice_month", "op": "IN", "val": ["2026-02-01"]}]
            query["force"] = True
            query["queries"][0]["filters"] = actual
            query["form_data"] = {**definition["params"], "slice_id": int(chart_id),
                "dashboardId": cost_id, "extra_form_data": {"filters": actual}}
            require(relay_request(alpha, "POST", f"/api/v1/chart/data?dashboard_id={cost_id}", query, csrf["result"])[0] == 200, "D2 cost chart")

    def ask(base, metric, operation="value", scope="current", parent=None):
        body = {"message": "D2 typed boundary check", "idempotency_key": str(uuid4()),
            "parent_turn_id": parent, "intent": {"metric": metric, "operation": operation, "scope": scope}}
        status, response = request(alpha, "POST", base + "/chat/evidence-turns", body)
        require(status == 200, f"D2 POST failed: {status} {response}")
        return response, body

    before = counts()
    cost("A")
    profit, original_body = ask(cost_base, "gross_profit")
    require(profit["status"] == "resolved" and Decimal(profit["cards"][0]["values"][0]["value"]) == Decimal("6400"), "D2 profit literal")
    ratio, _ = ask(cost_base, "margin_ratio")
    require(ratio["status"] == "resolved" and Decimal(ratio["cards"][0]["values"][0]["value"]) == Decimal("0.4"), "D2 ratio literal")
    cost("B")
    comparison, _ = ask(cost_base, "margin_ratio", scope="compare", parent=ratio["turn_id"])
    require(comparison["status"] == "resolved" and comparison["claims"][-1]["text"] == "현재 − 이전: -10%p", "D2 two-scope citation")
    require(comparison["claims"][-1]["citations"] == [1, 2], "D2 compare references")
    ambiguous, _ = ask(cost_base, "margin_ratio", scope="previous", parent=comparison["turn_id"])
    require(ambiguous["status"] == "ambiguous" and ambiguous["cards"] == [], "D2 multiple parent references")
    previous, _ = ask(cost_base, "gross_profit", scope="previous", parent=profit["turn_id"])
    require(previous["status"] == "resolved" and previous["selected"] == profit["selected"], "D2 explicit previous")
    require(request(alpha, "GET", cost_base + "/chat/evidence-turns/" + profit["turn_id"]) == (200, profit), "D2 immutable old question")
    require(request(alpha, "POST", cost_base + "/chat/evidence-turns", original_body) == (200, profit), "D2 idempotency follows original snapshot")
    require(request(alpha, "POST", cost_base + "/chat/evidence-turns", {**original_body, "message": "changed"})[0] == 409, "D2 same key different body")
    require(request(other, "GET", cost_base + "/chat/evidence-turns/" + profit["turn_id"])[0] == 404, "D2 owner leak")
    require(request(alpha, "POST", cost_base + "/chat/evidence-turns", {**original_body, "idempotency_key": str(uuid4()), "intent": {**original_body["intent"], "scope_sql": "SELECT secret"}})[0] == 422, "D2 arbitrary scope admitted")
    _, saved = request(alpha, "GET", cost_base + "/chat/turns")
    require(next(t for t in saved["turns"] if t["turn_id"] == profit["turn_id"])["evidence"] == profit, "D2 reload history")
    # A selected record becomes unavailable: neither detail nor history may leak stored numbers.
    with connect() as connection:
        original = connection.execute("SELECT record_json FROM analytical_evidence WHERE evidence_id=%s", (profit["selected"][0],)).fetchone()[0]
        mutated = deepcopy(original)
        mutated["provenance"]["binding_hash"] = "invalid-for-d2-check"
        connection.execute("UPDATE analytical_evidence SET record_json=%s::jsonb WHERE evidence_id=%s", (json.dumps(mutated), original["id"]))
    try:
        for path in ["/chat/turns", "/chat/evidence-turns/" + comparison["turn_id"], "/chat/evidence-turns/" + profit["turn_id"]]:
            status, payload = request(alpha, "GET", cost_base + path)
            require(status == 422 and set(payload) == {"detail"}, "D2 permission drift leaked cached answer")
    finally:
        with connect() as connection:
            connection.execute("UPDATE analytical_evidence SET record_json=%s::jsonb WHERE evidence_id=%s", (json.dumps(original), original["id"]))
    mini = session["dashboard"]["superset_dashboard_id"]
    mini_base = f"/api/workspaces/ws_alpha/sessions/{session['session_id']}/dashboards/{mini}"
    with connect() as connection:
        chart = connection.execute("SELECT category_chart_id FROM workspace_dashboards WHERE superset_dashboard_id=%s", (mini,)).fetchone()[0]
    _, metadata = request(alpha, "GET", f"/api/v1/chart/{chart}")
    body = chart_body(mini, chart, metadata["result"]["datasource_id"], ["Seoul"])
    body["force"] = True
    require(relay_request(alpha, "POST", f"/api/v1/chart/data?dashboard_id={mini}", body, csrf["result"])[0] == 200, "D2 Mini relay")
    table, _ = ask(mini_base, "category_revenue", "table")
    require(table["status"] == "resolved" and {p["dimensions"]["category"]: Decimal(p["value"]) for p in table["cards"][0]["values"]} == {"Hardware": Decimal("520"), "Software": Decimal("850")}, "D2 linked category table")
    ranking, _ = ask(mini_base, "category_revenue", "rank")
    require(ranking["cards"][0]["values"][0]["dimensions"] == {"category": "Software"}, "D2 category rank")
    require(counts() == before, "D2 retrieval or GET executed a business/MCP workflow")
    print("D2 public: current/history/compare/owner/idempotency/reload/reference denial/link/no-execution passed")


if __name__ == "__main__":
    import sys
    pure_checks()
    if "--pure" not in sys.argv:
        public_checks()
