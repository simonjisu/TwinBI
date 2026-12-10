"""W1's explicit cost test-run. No model, graph, source writes or inferred scope."""

import json
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

from odoo_cost_guard import MAPPING, VIEW
from odoo_cost_mapping import cost_preview
from postgres_source import SourceRejected
from scoped_query import load_dataset, superset_query_client

COST_TABS = ("TAB-cost-profit", "TAB-cost-comparison", "TAB-cost-portfolio")
COST_FILTERS = {
    "NATIVE_FILTER-cost-product": "product",
    "NATIVE_FILTER-cost-month": "invoice_month",
}
COMPARISON_SCOPE = "전월 비교 및 월별 변화 charts는 월 filter와 무관한 전체 완결월 추이입니다. 원가 요약은 선택 월과 직전 달만 사용합니다."
POLICY = {
    "company": "한빛상품",
    "currency": "KRW",
    "unit": "ea",
    "cost_basis": "FIFO/perpetual",
    "target_margin": "0.45",
    "target_origin": "synthetic scenario policy",
}


def margin_target(revenue, profit):
    target = revenue * Decimal(POLICY["target_margin"])
    return target, profit - target


def margin_comparison(current):
    revenue, profit = Decimal(current["revenue"]), Decimal(current["gross_profit"])
    target, gap = margin_target(revenue, profit)
    if not revenue:
        status = "not_computable"
    elif gap < 0:
        status = "below_target"
    elif gap > 0:
        status = "above_target"
    else:
        status = "at_target"
    margin_gap = (profit / revenue - Decimal(POLICY["target_margin"])) * 100 if revenue else None
    return {
        "status": status,
        "margin_gap_percentage_points": str(margin_gap) if margin_gap is not None else None,
        "target_profit": str(target),
        "profit_gap": str(gap),
        "target_margin": POLICY["target_margin"],
    }


def unit_cost_period_comparison(inputs, result, state):
    """검증된 같은 상품 요약의 직전달만 비교한다. 새 조회나 사용자 수치는 받지 않는다."""
    selected = {item["column"]: item["values"] for item in state["filters"]}
    months, products = selected.get("invoice_month", []), selected.get("product", ["A", "B"])
    if (state["normalization_version"] != 3 or state.get("chart_selection") is not None
        or len(months) != 1 or inputs["current_month"] != month_value(months[0])
        or set(inputs["products"]) != set(products)):
        raise SourceRejected("cost_period_basis_invalid")
    month = date.fromisoformat(month_value(inputs["current_month"]))
    previous = date(month.year - (month.month == 1), month.month - 1 or 12, 1).isoformat()
    if (inputs["comparison_month"] != previous or not inputs["products"]
        or len(inputs["products"]) != len(set(inputs["products"])) or set(inputs["products"]) - {"A", "B"}):
        raise SourceRejected("cost_period_basis_invalid")
    current, prior = result["current"]["unit_cost"], (result["comparison"] or {}).get("unit_cost")
    difference = Decimal(current) - Decimal(prior) if current is not None and prior is not None else None
    if result["comparison"] is None:
        status = "missing_previous"
    elif current is None:
        status = "missing_current_value"
    elif prior is None:
        status = "missing_previous_value"
    elif Decimal(prior) == 0:
        status = "zero_previous"
    else:
        status = "ready"
    return {"status": status, "current_unit_cost": current, "previous_unit_cost": prior,
        "difference": str(difference) if difference is not None else None,
        "change_ratio": str(difference / Decimal(prior)) if status == "ready" else None,
        "unit": "KRW/ea", "policy_version": "unit-cost-period-v1", "denominator": "previous_month_unit_cost"}


def month_value(value):
    if type(value) in (int, float):
        try:
            parsed = datetime.fromtimestamp(value / 1000, timezone.utc)
            if parsed.day != 1 or (
                parsed.hour,
                parsed.minute,
                parsed.second,
                parsed.microsecond,
            ) != (0, 0, 0, 0):
                raise ValueError()
            return parsed.date().isoformat()
        except (ValueError, OverflowError, OSError):
            raise SourceRejected("cost_month_filter_invalid") from None
    if isinstance(value, str):
        try:
            parsed = date.fromisoformat(value)
            if parsed.day == 1 and parsed.isoformat() == value:
                return value
        except ValueError:
            pass
    raise SourceRejected("cost_month_filter_invalid")


def normalize_cost_mask(raw, browser_tab):
    if not isinstance(browser_tab, str) or not 1 <= len(browser_tab) <= 128:
        raise SourceRejected("cost_browser_tab_invalid")
    try:
        mask = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        raise SourceRejected("cost_filter_invalid") from None
    if not isinstance(mask, dict) or set(mask) - COST_FILTERS.keys():
        raise SourceRejected("cost_filter_unsupported")
    result = []
    for key, column in COST_FILTERS.items():
        native = mask.get(key, {})
        if not isinstance(native, dict) or native.get("id", key) != key:
            raise SourceRejected("cost_filter_invalid")
        extra = native.get("extraFormData") or {}
        state = native.get("filterState") or {}
        if (
            not isinstance(extra, dict)
            or set(extra) - {"filters"}
            or not isinstance(state, dict)
        ):
            raise SourceRejected("cost_filter_unsupported")
        filters = extra.get("filters", [])
        if not isinstance(filters, list) or len(filters) > 1:
            raise SourceRejected("cost_filter_invalid")
        values = []
        if filters:
            item = filters[0]
            if (
                not isinstance(item, dict)
                or set(item) != {"col", "op", "val"}
                or item["col"] != column
                or item["op"] != "IN"
            ):
                raise SourceRejected("cost_filter_unsupported")
            values = item["val"]

        def canonical(items):
            if not isinstance(items, list) or len(items) > 100:
                raise SourceRejected("cost_filter_invalid")
            if column == "invoice_month":
                return sorted(set(month_value(value) for value in items))
            if any(not isinstance(value, str) or len(value) > 256 for value in items):
                raise SourceRejected("cost_filter_invalid")
            return sorted(set(items))

        values = canonical(values)
        if "value" in state and canonical(state["value"] or []) != values:
            raise SourceRejected("cost_filter_inconsistent")
        if values:
            result.append(
                {
                    "scope": "native",
                    "native_filter_id": key,
                    "column": column,
                    "operator": "IN",
                    "values": values,
                }
            )
    return result, None


def verify_binding(app_connect, dashboard, stored_queries=True):
    try:
        return _verify_binding(app_connect, dashboard, stored_queries)
    except (KeyError, TypeError, ValueError, IndexError):
        raise SourceRejected("cost_binding_invalid") from None


def _verify_binding(app_connect, dashboard, stored_queries):
    if dashboard.kind != "cost" or not dashboard.dataset_id or not dashboard.binding:
        raise SourceRejected("cost_dashboard_required")
    dataset = load_dataset(
        app_connect, dashboard.workspace_id, str(dashboard.dataset_id)
    )
    binding = dashboard.binding
    if (
        dataset["mapping_id"] != MAPPING
        or dataset["table"] != VIEW
        or str(dataset["source_id"]) != binding["source_id"]
        or dataset["schema_fingerprint"] != binding["schema_fingerprint"]
    ):
        raise SourceRejected("cost_binding_changed")
    client = superset_query_client(dashboard.user_id)

    def get(path):
        return client._request("GET", path, None, {200}, "cost binding")["result"]

    table = client.get_dataset(dataset["superset_dataset_id"])
    columns = sorted(
        (column["column_name"], column["type"], column.get("expression"))
        for column in table["columns"]
    )
    if (
        str(table["uuid"]) != binding["dataset_uuid"]
        or table.get("sql")
        or table.get("fetch_values_predicate")
        or table.get("template_params") not in (None, "", "{}")
        or table.get("main_dttm_col") != "invoice_month"
        or [list(column) for column in columns] != binding["columns"]
    ):
        raise SourceRejected("cost_binding_changed")
    live = get(f"/api/v1/dashboard/{dashboard.dashboard_id}")
    if (table["database"]["id"], table["schema"], table["table_name"]) != (
        binding["database_id"],
        "public",
        VIEW,
    ):
        raise SourceRejected("cost_binding_changed")
    if (
        json.loads(live["json_metadata"]) != binding["metadata"]
        or json.loads(live["position_json"]) != binding["position"]
    ):
        raise SourceRejected("cost_binding_changed")
    members = get(f"/api/v1/dashboard/{dashboard.dashboard_id}/charts")
    if {str(chart["id"]) for chart in members} != set(binding["charts"]):
        raise SourceRejected("cost_binding_changed")
    # Pinned Superset 6.1's dashboard API returns Slice.form_data; the browser
    # builds chart queries from it, not the saved Slice.query_context. Compare
    # the entire authoritative form, including added filters/SQL, without TTLs.
    for chart in members:
        expected = {
            **binding["charts"][str(chart["id"])]["params"],
            "slice_id": chart["id"],
        }
        if chart["form_data"] != expected:
            raise SourceRejected("cost_binding_changed")
    if not stored_queries:
        return dataset
    for chart_id, expected in binding["charts"].items():
        chart = get(f"/api/v1/chart/{chart_id}")
        if (
            chart["datasource_id"] != dataset["superset_dataset_id"]
            or chart["datasource_type"] != "table"
            or chart["viz_type"] != expected["params"]["viz_type"]
            or json.loads(chart["params"]) != expected["params"]
            or json.loads(chart["query_context"]) != expected["query_context"]
        ):
            raise SourceRejected("cost_binding_changed")
    return dataset


def summary(rows):
    numbers = {
        name: sum(Decimal(row[name]) for row in rows)
        for name in ("quantity", "revenue", "cogs", "gross_profit")
    }

    def ratio(numerator, denominator):
        return numerator / denominator if denominator else None

    numbers["margin_rate"] = ratio(numbers["gross_profit"], numbers["revenue"])
    numbers["unit_cost"] = ratio(numbers["cogs"], numbers["quantity"])
    numbers["target_profit"], numbers["target_gap"] = margin_target(numbers["revenue"], numbers["gross_profit"])
    return {
        name: str(value) if value is not None else None
        for name, value in numbers.items()
    }


def run_cost(app_connect, dashboard, state, parent_run_id=None):
    dataset = verify_binding(app_connect, dashboard)
    if parent_run_id:
        with app_connect() as connection:
            parent = connection.execute(
                "SELECT 1 FROM cost_runs WHERE run_id=%s AND session_id=%s AND superset_dashboard_id=%s",
                (parent_run_id, dashboard.session_id, dashboard.dashboard_id),
            ).fetchone()
        if not parent:
            raise SourceRejected("cost_parent_not_found")
    if state["normalization_version"] != 3 or state["chart_selection"] is not None:
        raise SourceRejected("cost_state_unsupported")
    filters = {item["column"]: item["values"] for item in state["filters"]}
    months, products = (
        filters.get("invoice_month", []),
        filters.get("product", ["A", "B"]),
    )
    if len(months) != 1:
        raise SourceRejected("cost_needs_input_one_complete_month")
    if not products or set(products) - {"A", "B"}:
        raise SourceRejected("cost_product_unsupported")
    month = date.fromisoformat(months[0])
    if month.year != 2026 or month.month not in (1, 2, 3):
        raise SourceRejected("cost_needs_input_supported_month")
    previous = date(
        month.year - (month.month == 1), month.month - 1 or 12, 1
    ).isoformat()
    queried_at = datetime.now(timezone.utc).isoformat()
    preview = cost_preview(
        app_connect,
        dashboard.workspace_id,
        str(dataset["dataset_id"]),
        dashboard.user_id,
    )
    current = [
        row
        for row in preview["rows"]
        if row["invoice_month"] == months[0] and row["product"] in products
    ]
    prior = [
        row
        for row in preview["rows"]
        if row["invoice_month"] == previous and row["product"] in products
    ]
    if {row["product"] for row in current} != set(products):
        raise SourceRejected("cost_needs_data_complete_product_month")
    result = {
        "workflow": "invoiced_product_cost_summary",
        "current": summary(current),
        "comparison": summary(prior)
        if {row["product"] for row in prior} == set(products)
        else None,
        "comparison_status": "ready"
        if {row["product"] for row in prior} == set(products)
        else "needs_data",
    }
    inputs = {
        "products": products,
        "current_month": months[0],
        "comparison_month": previous,
        "parent_run_id": str(parent_run_id) if parent_run_id else None,
    }
    evidence = {
        **preview["evidence"],
        "queried_at": queried_at,
        "workflow_contract_version": "w1-v1",
        "analysis_state": state,
        "binding": dashboard.binding,
        "dataset_id": str(dataset["dataset_id"]),
        "closed_through": preview["closed_through"],
        "comparison_chart_scope": COMPARISON_SCOPE,
        "policy": POLICY,
        "monthly_snapshot": current + prior,
        "model_called": False,
    }
    run_id = str(uuid4())
    with app_connect() as connection:
        connection.execute(
            "INSERT INTO cost_runs(run_id,session_id,superset_dashboard_id,input_json,result_json,evidence_json) VALUES(%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb)",
            (
                run_id,
                dashboard.session_id,
                dashboard.dashboard_id,
                json.dumps(inputs),
                json.dumps(result),
                json.dumps(evidence),
            ),
        )
    return {"run_id": run_id, "input": inputs, "result": result, "evidence": evidence}


def list_cost_runs(app_connect, dashboard):
    with app_connect() as connection:
        rows = connection.execute(
            "SELECT run_id,input_json,result_json,evidence_json,created_at FROM cost_runs WHERE session_id=%s AND superset_dashboard_id=%s ORDER BY created_at DESC LIMIT 20",
            (dashboard.session_id, dashboard.dashboard_id),
        ).fetchall()
    return [
        {
            "run_id": str(row[0]),
            "input": row[1],
            "result": row[2],
            "evidence": row[3],
            "created_at": row[4],
        }
        for row in rows
    ]
