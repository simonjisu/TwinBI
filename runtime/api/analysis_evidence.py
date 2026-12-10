"""Immutable owner evidence. No model or business recomputation; live policy probes remain."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import os
from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException

from analysis_scope import find_owned_dashboard
from cost_context import POLICY, month_value, verify_binding
from mcp_functions import bounded_connect
from mcp_contract import APPROVED, revision as tool_revision
from postgres_source import SourceRejected, inspect_postgresql
from scoped_query import source_connection, superset_query_client, probe_loaded
from source_policy import unique_object
from mini_erp_fixture import native_fixture, endpoint_identity, read_config

MAX_BYTES = 1024 * 1024
MAX_ROWS = 500
TTL = 300
CONTRACT = "state_grounded_chart_contract_v1"
METADATA_ERRORS = {"mcp_metadata_busy", "mcp_metadata_unavailable"}
MINI_DATASET = "982d8f00-acde-4bd1-9463-50e1d09ecbcb"
MINI_DATABASE = "2d713078-7c64-4c20-bc35-544b73af424f"
METRICS = {
    "매출 (KRW)": ("revenue", "KRW", "SUM(revenue)"),
    "판매원가 (KRW)": ("cogs", "KRW", "SUM(cogs)"),
    "매출총이익 (KRW)": ("gross_profit", "KRW", "SUM(gross_profit)"),
    "마진율": ("margin_ratio", "ratio", "SUM(gross_profit)/NULLIF(SUM(revenue),0)"),
    "가중 단위원가 (KRW/ea)": ("unit_cost", "KRW/ea", "SUM(cogs)/NULLIF(SUM(quantity),0)"),
    "수량 (ea)": ("quantity", "ea", "SUM(quantity)"),
    "목표 마진율 (합성 정책)": ("target_margin", "ratio", "0.45"),
    "목표 대비 이익 (KRW)": ("target_gap", "KRW", "SUM(gross_profit)-SUM(revenue)*0.45"),
    "sum_revenue": ("category_revenue", "KRW", "SUM(revenue)"),
    "sum_cost": ("category_cost", "KRW", "SUM(cost)"),
    "gross_margin": ("category_profit", "KRW", "SUM(revenue) - SUM(cost)"),
}
MIGRATIONS = (
    """CREATE TABLE IF NOT EXISTS analytical_evidence (
        evidence_id uuid PRIMARY KEY, session_id uuid NOT NULL,
        superset_dashboard_id bigint NOT NULL, fingerprint text NOT NULL,
        record_json jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE(session_id,superset_dashboard_id,fingerprint),
        FOREIGN KEY(session_id,superset_dashboard_id)
          REFERENCES analysis_states(session_id,superset_dashboard_id))""",
    """CREATE TABLE IF NOT EXISTS evidence_chart_requests (
        session_id uuid NOT NULL, superset_dashboard_id bigint NOT NULL,
        chart_id bigint NOT NULL, sequence bigint NOT NULL DEFAULT 1,
        PRIMARY KEY(session_id,superset_dashboard_id,chart_id))""",
)


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


def decode(raw):
    return json.loads(raw, parse_float=Decimal, object_pairs_hook=unique_object,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))


def timestamp(value):
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except (ValueError, OverflowError):
        return None


def metric_specs(metrics):
    result = []
    for metric in metrics:
        label = metric if isinstance(metric, str) else metric.get("label")
        if label not in METRICS:
            raise ValueError()
        name, unit, expression = METRICS[label]
        if not isinstance(metric, str) and (
            metric.get("expressionType") != "SQL" or metric.get("sqlExpression") != expression
        ):
            raise ValueError()
        result.append({"id": name, "label": label, "unit": unit})
    return result


def filters(items, kind):
    if not isinstance(items, list) or len(items) > 2:
        raise ValueError()
    result = {}
    for item in items:
        if not isinstance(item, dict) or set(item) != {"col", "op", "val"}:
            raise ValueError()
        column, values = item["col"], item["val"]
        if item["op"] != "IN" or column not in (
            {"product", "invoice_month"} if kind == "cost" else {"region"}
        ) or not isinstance(values, list) or not 1 <= len(values) <= 100:
            raise ValueError()
        if column == "invoice_month":
            values = [month_value(value) for value in values]
        elif any(not isinstance(value, str) or len(value) > 256 for value in values):
            raise ValueError()
        if column == "product" and set(values) - {"A", "B"}:
            raise ValueError()
        values = set(values)
        if column in result:
            if kind == "cost":
                raise ValueError()
            values.intersection_update(result[column]["values"])
            if not values:
                raise ValueError()  # Empty intersection is not the cleared/all scope.
        result[column] = {"column": column, "operator": "IN", "values": sorted(values)}
    return sorted(result.values(), key=encoded)


def query_contract(payload, dashboard, params, source):
    """Validate actual query, not just the saved chart's friendly name."""
    form, queries = payload["form_data"], payload["queries"]
    if (not isinstance(queries, list) or len(queries) != 1
        or payload.get("result_format", "json") != "json"
        or payload.get("result_type", "full") != "full"):
        raise ValueError()
    query = queries[0]
    if not isinstance(query, dict):
        raise ValueError()
    columns, metrics = params["groupby"], params["metrics"]
    if (form.get("viz_type") != "table" or form.get("groupby") != columns
        or form.get("metrics", metrics) != metrics or query.get("columns") != columns
        or query.get("metrics") != metrics or form.get("dashboardId") != dashboard.dashboard_id
        or form.get("datasource") != params["datasource"]
        or payload.get("datasource") != {"id": source["bi_id"], "type": "table"}
        or type(query.get("row_limit")) is not int
        or query["row_limit"] != params.get("row_limit")
        or not 1 <= query["row_limit"] <= MAX_ROWS):
        raise ValueError()
    allowed = {"filters", "columns", "metrics", "row_limit", "orderby", "order_desc",
               "extras", "applied_time_extras", "annotation_layers", "url_params",
               "custom_params", "custom_form_data", "series_columns", "series_limit",
               "time_range", "time_shift", "is_timeseries", "post_processing",
               "granularity", "series_limit_metric", "group_others_when_limit_reached", "time_offsets"}
    if set(query) - allowed:
        raise ValueError()
    for key in allowed - {"filters", "columns", "metrics", "row_limit", "orderby", "order_desc",
                          "extras", "time_range", "granularity", "series_limit_metric", "url_params"}:
        if query.get(key) not in (None, False, 0, "", [], {}):
            raise ValueError()
    if query.get("time_range") not in (None, "No filter"):
        raise ValueError()
    extras = query.get("extras") or {}
    if (not isinstance(extras, dict) or set(extras) - {"time_grain_sqla", "having", "where"}
        or extras.get("having") not in (None, "") or extras.get("where") not in (None, "")
        or extras.get("time_grain_sqla") not in (None, params.get("time_grain_sqla", "P1D"))
        or query.get("granularity") not in (None, params.get("granularity_sqla", "invoice_month" if dashboard.kind == "cost" else "sale_date"))
        or query.get("series_limit_metric") not in (None, params.get("timeseries_limit_metric"))):
        raise ValueError()
    url_params = query.get("url_params") or {}
    if (not isinstance(url_params, dict) or set(url_params) - {"native_filters_key"}
        or any(not isinstance(value, str) or not 1 <= len(value) <= 512 for value in url_params.values())
        or url_params != (form.get("url_params") or {})):
        raise ValueError()
    labels = {metric["label"] for metric in metric_specs(metrics)}
    for order in query.get("orderby", []):
        if (not isinstance(order, list) or len(order) != 2 or type(order[1]) is not bool
            or (order[0] if isinstance(order[0], str) else order[0].get("label")) not in labels):
            raise ValueError()
        if not isinstance(order[0], str) and order[0] not in metrics:
            raise ValueError()
    extra = form.get("extra_form_data") or {}
    if not isinstance(extra, dict) or set(extra) - {"filters"}:
        raise ValueError()
    actual = filters(query.get("filters", []), dashboard.kind)
    if actual != filters(extra.get("filters", []), dashboard.kind):
        raise ValueError()
    if form.get("adhoc_filters", []) != params.get("adhoc_filters", []):
        raise ValueError()
    mapped = {item["column"]: item["values"] for item in actual}
    if dashboard.kind == "cost":
        if "product" not in mapped:
            raise ValueError()
        if source["contract"] == "cost_profit" and len(mapped.get("invoice_month", [])) != 1:
            raise ValueError()
        if source["contract"] == "cost_months" and "invoice_month" in mapped:
            raise ValueError()
    return {"filters": actual, "dimensions": columns, "metrics": metric_specs(metrics),
            "result_limit": query["row_limit"],
            "period_scope": "all_closed_months" if source["contract"] == "cost_months"
            else "all_fixture_dates" if source["contract"] == "mini_category" else "selected_month",
            "policy_version": "w1-v1" if dashboard.kind == "cost" else "mini_erp_v1"}


def live_binding(app_connect, dashboard, chart_id=None, *, query_client_factory=None):
    try:
        if query_client_factory is None:
            return _live_binding(app_connect, dashboard, chart_id)
        return _live_binding(app_connect, dashboard, chart_id, query_client=query_client_factory())
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):
        raise SourceRejected("evidence_binding_invalid") from None


def _live_binding(app_connect, dashboard, chart_id, *, query_client=None):
    if dashboard.kind == "cost":
        dataset = verify_binding(app_connect, dashboard, False)
        endpoint = superset_query_client(dashboard.user_id)._request("GET",
            f"/internal/evidence-binding/{dataset['superset_dataset_id']}",
            None, {200}, "cost endpoint binding")["result"]
        if (endpoint["identity_override"] or endpoint["dataset_uuid"] != dashboard.binding["dataset_uuid"]
            or (endpoint["host"], endpoint["port"], endpoint["database"], endpoint["username"], endpoint["schema"], endpoint["table"])
                != (dataset["host"], dataset["port"], dataset["database"], dataset["username"], dataset["schema"], dataset["table"])):
            raise SourceRejected("evidence_binding_changed")
        # Existing E2 permission/semantic guard, not cost_preview or a new business query.
        with source_connection(dataset) as source:
            principal, readonly = source.execute(
                "SELECT current_user,current_setting('transaction_read_only')::boolean"
            ).fetchone()
            if principal != dataset["principal"] or not readonly:
                raise SourceRejected("evidence_permission_denied")
        probe_loaded(dataset, dashboard.workspace_id, dashboard.user_id)
        binding = dashboard.binding
        return {"kind": "registered", "source_id": str(dataset["source_id"]),
                "dataset_id": str(dataset["dataset_id"]), "bi_id": dataset["superset_dataset_id"],
                "binding_hash": digest([binding, endpoint]), "charts": binding["charts"]}
    client = query_client if query_client is not None else superset_query_client(dashboard.user_id)
    def get(path):
        return client._request("GET", path, None, {200}, "evidence binding")["result"]
    chart = get(f"/api/v1/chart/{dashboard.category_chart_id}")
    selector = get(f"/api/v1/chart/{dashboard.region_chart_id}")
    table = client.get_dataset(chart["datasource_id"])
    endpoint = client._request("GET", f"/internal/evidence-binding/{table['id']}",
        None, {200}, "fixture endpoint binding")["result"]
    live = get(f"/api/v1/dashboard/{dashboard.dashboard_id}")
    members = get(f"/api/v1/dashboard/{dashboard.dashboard_id}/charts")
    params = json.loads(chart["params"])
    metadata = json.loads(live["json_metadata"])
    selection_params = json.loads(selector["params"])
    native = metadata["native_filter_configuration"]
    if (str(table["uuid"]) != MINI_DATASET or endpoint["database_uuid"] != MINI_DATABASE
        or endpoint["dataset_uuid"] != MINI_DATASET
        or (endpoint["custom_connection"] and not native_fixture())
        or (native_fixture() and endpoint.get("native_mini_fixture_binding") is not True)
        or (endpoint["host"], endpoint["port"], endpoint["database"], endpoint["username"])
            != endpoint_identity()
        or table["schema"] != "public"
        or table["table_name"] != "sales_facts" or table.get("sql")
        or table.get("fetch_values_predicate") or table.get("template_params") not in (None, "", "{}")
        or str(chart["uuid"]) != "d9503927-6439-4bfb-89c9-9c9a52cc0c66"
        or chart["viz_type"] != "table" or chart["datasource_type"] != "table"
        or str(live["uuid"]) != "a7489439-15c0-47bd-9608-12cb31b13679"
        or str(selector["uuid"]) != "a9b4aee2-192d-4186-b909-0f0e80442f2f"
        or selector["viz_type"] != "pie" or selector["datasource_id"] != table["id"]
        or selection_params["groupby"] != ["region"] or selection_params["metric"] != "sum_revenue"
        or {c["column_name"] for c in table["columns"]} != {"sale_id", "sale_date", "company", "currency", "region", "category", "product", "quantity", "revenue", "cost"}
        or any(c.get("expression") for c in table["columns"])
        or {item["id"] for item in members} != {dashboard.category_chart_id, dashboard.region_chart_id}
        or params["metrics"] != ["sum_revenue", "sum_cost", "gross_margin"]
        or params["groupby"] != ["category"]
        or {m["metric_name"]: m["expression"] for m in table["metrics"]} != {
            "count": "COUNT(*)", "sum_revenue": "SUM(revenue)", "sum_cost": "SUM(cost)",
            "gross_margin": "SUM(revenue) - SUM(cost)"}
        or metadata["chart_configuration"][str(dashboard.region_chart_id)]["crossFilters"]["chartsInScope"] != [dashboard.category_chart_id]):
        raise SourceRejected("evidence_binding_changed")
    if (len(native) != 1 or native[0]["id"] != "NATIVE_FILTER-region"
        or native[0]["targets"] != [{"column": {"name": "region"}, "datasetId": table["id"]}]
        or set(native[0]["chartsInScope"]) != {dashboard.region_chart_id, dashboard.category_chart_id}
        or not metadata.get("cross_filters_enabled")
        or metadata["chart_configuration"][str(dashboard.region_chart_id)]["crossFilters"]["scope"] != "global"):
        raise SourceRejected("evidence_binding_changed")
    # Same bounded row-set equivalence gate as M2.3. These policy queries do
    # not recalculate category results, and never use the control principal.
    config = read_config()
    inspected = inspect_postgresql(config)
    probe_loaded({"dataset_id": MINI_DATASET, "host": config.host,
        "port": config.port, "database": config.database, "username": config.username,
        "password": config.password, "sslmode": config.sslmode,
        "hostaddr": inspected["hostaddr"], "schema": "public", "table": "sales_facts",
        "principal": "source_safe", "superset_dataset_id": table["id"]},
        dashboard.workspace_id, dashboard.user_id, query_client=client)
    binding = {"dataset": table["uuid"], "database": table["database"]["id"], "endpoint": endpoint,
               "columns": table["columns"], "metrics": table["metrics"],
               "params": params, "selector": selection_params, "metadata": metadata,
               "schema_fingerprint": inspected["schema_fingerprint"], "position": live["position_json"]}
    return {"kind": "fixture", "source_id": "fixture:mini_erp_v1", "dataset_id": MINI_DATASET,
            "bi_id": table["id"], "binding_hash": digest(binding),
            "charts": {str(dashboard.category_chart_id): {"params": params}}}


def start_request(connection, dashboard, chart_id):
    return connection.execute("""INSERT INTO evidence_chart_requests
        (session_id,superset_dashboard_id,chart_id) VALUES(%s,%s,%s)
        ON CONFLICT(session_id,superset_dashboard_id,chart_id)
        DO UPDATE SET sequence=evidence_chart_requests.sequence+1 RETURNING sequence""",
        (dashboard.session_id, dashboard.dashboard_id, chart_id)).fetchone()[0]


def latest_request(connection, dashboard, chart_id, sequence):
    row = connection.execute("""SELECT sequence FROM evidence_chart_requests
        WHERE session_id=%s AND superset_dashboard_id=%s AND chart_id=%s""",
        (dashboard.session_id, dashboard.dashboard_id, chart_id)).fetchone()
    return row is not None and row[0] == sequence


def invalidate_requests(connection, dashboard):
    connection.execute("""UPDATE evidence_chart_requests SET sequence=sequence+1
        WHERE session_id=%s AND superset_dashboard_id=%s""",
        (dashboard.session_id, dashboard.dashboard_id))


def prepare(app_connect, dashboard, raw, state, *, query_client_factory=None):
    app_connect = bounded_connect(app_connect)
    try:
        payload = json.loads(raw, object_pairs_hook=unique_object)
        chart_id = payload["form_data"]["slice_id"]
        if type(chart_id) is not int:
            return None
        if dashboard.kind == "cost":
            definition = (dashboard.binding or {}).get("charts", {}).get(str(chart_id))
            if not definition:
                return None
            columns = definition["params"].get("groupby")
            contract = {("product",): "cost_profit", ("invoice_month", "product"): "cost_months"}.get(tuple(columns or []))
            if not contract or definition["params"].get("viz_type") != "table":
                return None
            if contract == "cost_months" and [m.get("label") for m in definition["params"]["metrics"]] != [
                "수량 (ea)", "판매원가 (KRW)", "가중 단위원가 (KRW/ea)"
            ]:
                return None
        elif chart_id == dashboard.category_chart_id:
            contract = "mini_category"
        else:
            return None
        source = (live_binding(app_connect, dashboard, chart_id) if query_client_factory is None
                  else live_binding(app_connect, dashboard, chart_id, query_client_factory=query_client_factory))
        source["contract"] = contract
        scope = query_contract(payload, dashboard, source["charts"][str(chart_id)]["params"], source)
        return {"source": {key: value for key, value in source.items() if key != "charts"},
                "scope": scope, "chart_id": chart_id, "request_hash": hashlib.sha256(raw).hexdigest(),
                "state_revision": state["revision"], "started_at": datetime.now(timezone.utc).isoformat()}
    except SourceRejected as error:
        if error.reason in METADATA_ERRORS:
            raise
        return None
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return None


def typed_result(pin, raw):
    if len(raw) > MAX_BYTES:
        raise ValueError()
    payload = decode(raw)
    results = payload["result"]
    if not isinstance(results, list) or len(results) != 1:
        raise ValueError()
    result = results[0]
    rows, names, types = result["data"], result["colnames"], result["coltypes"]
    dims, metrics = pin["scope"]["dimensions"], pin["scope"]["metrics"]
    expected = dims + [metric["label"] for metric in metrics]
    if (result.get("status") != "success" or result.get("error")
        or result.get("rejected_filters") or names != expected
        or not isinstance(types, list) or any(type(item) is not int for item in types)
        or types != [2 if dim == "invoice_month" else 1 for dim in dims] + [0] * len(metrics)
        or not isinstance(rows, list) or len(rows) > MAX_ROWS
        or len(rows) >= pin["scope"]["result_limit"]
        or type(result.get("rowcount")) is not int or result["rowcount"] != len(rows)):
        raise ValueError()
    output, seen = [], set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != set(expected):
            raise ValueError()
        value = {}
        for dim in dims:
            item = row[dim]
            if dim == "invoice_month":
                if isinstance(item, Decimal) and item == item.to_integral_value():
                    item = int(item)
                item = month_value(item)
            elif not isinstance(item, str) or len(item) > 256:
                raise ValueError()
            value[dim] = item
        key = encoded(value)
        if key in seen:
            raise ValueError()
        seen.add(key)
        for metric in metrics:
            item = row[metric["label"]]
            if item is None:
                if metric["id"] not in {"unit_cost", "margin_ratio"}:
                    raise ValueError()
            elif type(item) not in (int, Decimal) or not Decimal(item).is_finite() or len(str(item)) > 100:
                raise ValueError()
            value[metric["id"]] = str(item) if item is not None else None
        values = {item["column"]: item["values"] for item in pin["scope"]["filters"]}
        if "product" in value and value["product"] not in values.get("product", []):
            raise ValueError()
        output.append(value)
    now = datetime.now(timezone.utc)
    queried = timestamp(result.get("queried_dttm"))
    if queried is None or queried > now:
        raise ValueError()
    cached = timestamp(result.get("cached_dttm"))
    if result.get("cached_dttm") is not None and (cached is None or cached > now):
        raise ValueError()
    if result.get("is_cached") is not None and type(result["is_cached"]) is not bool:
        raise ValueError()
    if not isinstance(result.get("query"), str) or not result["query"].strip():
        raise ValueError()
    return {"rows": output}, {"queried_at": queried.isoformat(),
        "cached_at": cached.isoformat() if cached else None, "is_cached": result.get("is_cached"),
        "expires_at": (queried + timedelta(seconds=TTL)).isoformat(),
        "query_hash": hashlib.sha256(result.get("query", "").encode()).hexdigest()}


def successful_response(raw):
    """A failed/invalid upstream query is not a chart-selection event either."""
    try:
        payload = decode(raw)
        results = payload["result"]
        if not isinstance(results, list) or len(results) != 1:
            return False
        result = results[0]
        rows, names = result["data"], result["colnames"]
        return (result.get("status") == "success" and not result.get("error")
            and not result.get("rejected_filters") and isinstance(rows, list)
            and len(rows) <= MAX_ROWS and type(result.get("rowcount")) is int
            and result["rowcount"] == len(rows) and isinstance(names, list)
            and all(isinstance(name, str) for name in names) and len(set(names)) == len(names)
            and all(isinstance(row, dict) and set(row) == set(names) for row in rows))
    except (ValueError, KeyError, TypeError, RecursionError):
        return False


def insert(app_connect, dashboard, record, fingerprint):
    with app_connect() as connection:
        if find_owned_dashboard(connection, dashboard.session_id, dashboard.workspace_id,
            dashboard.session_id, dashboard.dashboard_id) != dashboard:
            raise SourceRejected("evidence_scope_changed")
        connection.execute("""INSERT INTO analytical_evidence
            (evidence_id,session_id,superset_dashboard_id,fingerprint,record_json)
            VALUES(%s,%s,%s,%s,%s::jsonb) ON CONFLICT DO NOTHING""",
            (record["id"], dashboard.session_id, dashboard.dashboard_id, fingerprint, encoded(record)))


def base_record(dashboard, source, scope, origin, queried_at):
    return {"id": str(uuid4()), "schema_version": 1,
        "owner": {"workspace_id": dashboard.workspace_id, "session_id": dashboard.session_id,
                  "dashboard_id": dashboard.dashboard_id, "source_id": source["source_id"],
                  "source_kind": source["kind"], "dataset_id": source["dataset_id"]},
        "origin": origin, "scope": scope,
        "provenance": {"binding_hash": source["binding_hash"], "queried_at": queried_at},
        "egress": {"model_allowed": False, "reason": "not_approved_or_cohort_unverified",
                   "policy": "default_deny", "contributing_rows_verified": False}}


def admit(app_connect, dashboard, pin, raw, *, query_client_factory=None):
    app_connect = bounded_connect(app_connect)
    try:
        result, times = typed_result(pin, raw)
    except (ValueError, KeyError, TypeError, AttributeError, SourceRejected, RecursionError):
        return "rejected"
    source = (live_binding(app_connect, dashboard) if query_client_factory is None
              else live_binding(app_connect, dashboard, query_client_factory=query_client_factory))
    if source["binding_hash"] != pin["source"]["binding_hash"]:
        raise SourceRejected("evidence_binding_changed")
    record = base_record(dashboard, source, pin["scope"],
        {"kind": "chart", "chart_id": pin["chart_id"], "contract": pin["source"]["contract"]}, times["queried_at"])
    record["result"] = result
    record["provenance"].update(times, request_hash=pin["request_hash"],
        response_hash=hashlib.sha256(raw).hexdigest(), received_at=datetime.now(timezone.utc).isoformat(),
        request_state_revision=pin["state_revision"], request_started_at=pin["started_at"],
        scope_hash=digest(pin["scope"]), source_snapshot_shared=False)
    insert(app_connect, dashboard, record, digest([pin["request_hash"], record["provenance"]["response_hash"]]))
    return "accepted"


def matches(scope, state):
    current = {item["column"]: item["values"] for item in state["filters"]}
    if state.get("chart_selection"):
        selected = set(state["chart_selection"]["values"])
        if "region" in current:
            selected.intersection_update(current["region"])
        if not selected:
            return False  # Conflicting IN filters are not a cleared/all scope.
        current["region"] = sorted(selected)
    actual = {item["column"]: item["values"] for item in scope["filters"]}
    if scope["period_scope"] == "all_closed_months":
        current.pop("invoice_month", None)
    if scope["period_scope"] != "all_fixture_dates":
        current.setdefault("product", ["A", "B"])
    return actual == current


def materialize_runs(app_connect, dashboard, source):
    """Bounded, idempotent reference materialization, not business execution."""
    if dashboard.kind != "cost":
        return
    with app_connect() as connection:
        native = connection.execute("""SELECT run_id,input_json,result_json,evidence_json,created_at
            FROM cost_runs WHERE session_id=%s AND superset_dashboard_id=%s
            ORDER BY created_at DESC LIMIT 20""", (dashboard.session_id, dashboard.dashboard_id)).fetchall()
        calls = connection.execute("""SELECT run_id,scope_json,result_json,tool_name,revision,created_at,build_pin,finished_at
            FROM mcp_function_runs WHERE session_id=%s AND superset_dashboard_id=%s
            AND status='succeeded' ORDER BY created_at DESC LIMIT 20""",
            (dashboard.session_id, dashboard.dashboard_id)).fetchall()
        nodes = connection.execute("""SELECT r.run_id,r.scope_json,n.output_json,n.node_id,r.version_id,n.finished_at,
              m.tool_name,m.revision,m.build_pin
            FROM workflow_graph_runs r JOIN workflow_node_runs n USING(run_id)
            JOIN mcp_function_runs m ON m.run_id=n.mcp_run_id
            WHERE r.session_id=%s AND r.superset_dashboard_id=%s
              AND n.status='succeeded' AND m.status='succeeded'
            ORDER BY r.created_at DESC,n.node_id LIMIT 20""",
            (dashboard.session_id, dashboard.dashboard_id)).fetchall()
    entries = []
    for run_id, inputs, result, evidence, created in native:
        if (evidence.get("binding") != dashboard.binding or evidence.get("policy") != POLICY
            or evidence.get("dataset_id") != source["dataset_id"]):
            continue
        entries.append(("cost", str(run_id), None, None, inputs, result, created, {}))
    for run_id, scope, result, tool, revision, created, build, finished in calls:
        if (scope.get("dataset_id") != source["dataset_id"] or scope.get("source_id") != source["source_id"]
            or scope.get("dashboard", {}).get("binding") != dashboard.binding or not result):
            continue
        entries.append(("mcp", str(run_id), scope.get("node_id"), (scope.get("graph") or {}).get("version_id"),
            result["input"], result["result"], finished if tool == "cost.compare_unit_cost_period" else created,
            {"tool_name": tool, "tool_revision": revision, "build_pin": build,
             "_evidence": result["evidence"], "summary_run_id": result.get("summary_run_id")}))
    for run_id, scope, output, node, version, finished, tool, rev, build in nodes:
        if (scope.get("dataset_id") != source["dataset_id"] or scope.get("source_id") != source["source_id"]
            or scope.get("approval", {}).get("binding") != dashboard.binding or not output):
            continue
        entries.append(("graph_node", str(run_id), node, str(version) if version else None,
                        output["input"], output["result"], finished,
                        {"tool_name": tool, "tool_revision": rev, "build_pin": build,
                         "_evidence": output["evidence"], "summary_run_id": output.get("summary_run_id"),
                         "period_approval": scope.get("period_approval")}))
    for kind, run_id, node, version, inputs, result, created, extra in entries:
        if not {"products", "current_month"} <= set(inputs):
            continue
        saved_evidence = extra.pop("_evidence", {})
        period = extra.get("tool_name") == "cost.compare_unit_cost_period"
        if period and (extra["tool_revision"] != tool_revision(APPROVED["cost.compare_unit_cost_period"])
            or not timestamp(saved_evidence.get("queried_at"))
            or not timestamp(saved_evidence.get("derived_at"))):
            continue
        scope = {"filters": [{"column": "product", "operator": "IN", "values": inputs["products"]},
                              {"column": "invoice_month", "operator": "IN", "values": [inputs["current_month"]]}],
                 "dimensions": [], "metrics": metric_specs([
                     "매출 (KRW)", "판매원가 (KRW)", "매출총이익 (KRW)", "마진율", "가중 단위원가 (KRW/ea)", "수량 (ea)"
                 ]) if "current" in result else metric_specs(["목표 대비 이익 (KRW)"]),
                 "period_scope": "selected_month", "policy_version": "w1-v1"}
        if period:
            scope.update(metrics=[{"id": "unit_cost_period_change", "label": "승인된 직전달 단위원가 변화", "unit": "KRW/ea"}],
                period_scope="approved_month_pair", policy_version="unit-cost-period-v1",
                periods={"current": inputs["current_month"], "previous": inputs["comparison_month"]})
        origin = {"kind": "workflow", "run_kind": kind, "run_id": run_id,
                  "node_id": node, "version_id": version, **extra}
        record = base_record(dashboard, source, scope, origin, None)
        record["result_ref"] = {"kind": kind, "run_id": run_id, "node_id": node, "result_hash": digest(result)}
        record["provenance"].update(recorded_at=created.isoformat() if hasattr(created, "isoformat") else created,
            timestamp_basis="legacy_run_has_no_original_query_timestamp", expires_at=None)
        if period:
            record["provenance"].update(queried_at=saved_evidence["queried_at"],
                derived_at=saved_evidence["derived_at"], summary_hash=saved_evidence["summary_hash"],
                summary_run_id=extra["summary_run_id"], timestamp_basis="original_query_and_separate_derivation",
                accepted_at=record["provenance"]["recorded_at"], erp_reaggregated=False)
        insert(app_connect, dashboard, record, digest([kind, run_id, node]))


def resolve_run(connection, dashboard, reference):
    kind, run_id = reference["kind"], reference["run_id"]
    if kind in {"cost", "mcp"}:
        table = "cost_runs" if kind == "cost" else "mcp_function_runs"
        row = connection.execute(f"""SELECT result_json FROM {table}
            WHERE run_id=%s AND session_id=%s AND superset_dashboard_id=%s"""
            + (" AND status='succeeded'" if kind == "mcp" else ""),
            (run_id, dashboard.session_id, dashboard.dashboard_id)).fetchone()
        value = row[0] if row and kind == "cost" else row[0]["result"] if row else None
    else:
        row = connection.execute("""SELECT n.output_json FROM workflow_node_runs n
            JOIN workflow_graph_runs r USING(run_id) JOIN mcp_function_runs m ON m.run_id=n.mcp_run_id
            WHERE r.run_id=%s AND n.node_id=%s AND r.session_id=%s AND r.superset_dashboard_id=%s
              AND n.status='succeeded' AND m.status='succeeded'""",
            (run_id, reference["node_id"], dashboard.session_id, dashboard.dashboard_id)).fetchone()
        value = row[0]["result"] if row else None
    if value is None or digest(value) != reference["result_hash"]:
        raise SourceRejected("evidence_reference_changed")
    return {"value": value}


def read(app_connect, dashboard, state, evidence_id=None, *, evidence_ids=None):
    if evidence_ids is not None and len(evidence_ids) > 200:
        raise ValueError("at most 200 internal owner references")
    app_connect = bounded_connect(app_connect)
    source = live_binding(app_connect, dashboard)
    materialize_runs(app_connect, dashboard, source)
    with app_connect() as connection:
        rows = connection.execute("""SELECT record_json FROM analytical_evidence
            WHERE session_id=%s AND superset_dashboard_id=%s"""
            + (" AND evidence_id=%s" if evidence_id else " AND evidence_id=ANY(%s::uuid[])" if evidence_ids is not None else "")
            + " ORDER BY created_at DESC,evidence_id LIMIT " + ("200" if evidence_ids is not None else "100"),
            (dashboard.session_id, dashboard.dashboard_id, evidence_id) if evidence_id
            else (dashboard.session_id, dashboard.dashboard_id, evidence_ids) if evidence_ids is not None
            else (dashboard.session_id, dashboard.dashboard_id)).fetchall()
    if evidence_id and not rows:
        raise HTTPException(404, "resource not found")
    records = []
    for (record,) in rows:
        if (record["provenance"]["binding_hash"] != source["binding_hash"]
            or record["owner"]["dataset_id"] != source["dataset_id"]):
            if evidence_id:
                raise SourceRejected("evidence_binding_changed")
            continue
        expiry = timestamp(record["provenance"].get("expires_at"))
        within = expiry is not None and datetime.now(timezone.utc) <= expiry
        same = matches(record["scope"], state)
        record["eligibility"] = {"current_scope_matches": same, "within_ttl": within,
            "current_eligible": same and within, "historical_available": True,
            "checked_state_revision": state["revision"]}
        if "result_ref" in record:
            with app_connect() as connection:
                record["result"] = resolve_run(connection, dashboard, record["result_ref"])
        records.append(record)
    with app_connect() as connection:
        if find_owned_dashboard(connection, dashboard.session_id, dashboard.workspace_id,
            dashboard.session_id, dashboard.dashboard_id) != dashboard:
            raise SourceRejected("evidence_scope_changed")
    return records[0] if evidence_id else {"records": records}
