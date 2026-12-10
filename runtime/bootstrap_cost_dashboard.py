"""Create or verify W1 assets for one explicitly registered E2 dataset."""

import argparse
import hashlib
import json
import os
import re
from uuid import UUID, uuid5

try:
    import psycopg2
except ImportError:
    import psycopg as psycopg2
from odoo_cost_guard import COMPANY
from source_policy import source_target

NAMESPACE = UUID("725d5cd3-d5a7-40ec-b823-a1910ba30b37")
TABS = [
    ("profit", "상품 수익성"),
    ("comparison", "전월 비교"),
    ("portfolio", "상품군 분석"),
]
SCOPE = "전체 완결월 추이 · 월 filter 적용 안 함. Chat 요약은 선택 월/직전 달만 사용."
EXPRESSIONS = {
    "매출 (KRW)": "SUM(revenue)",
    "판매원가 (KRW)": "SUM(cogs)",
    "매출총이익 (KRW)": "SUM(gross_profit)",
    "마진율": "SUM(gross_profit)/NULLIF(SUM(revenue),0)",
    "가중 단위원가 (KRW/ea)": "SUM(cogs)/NULLIF(SUM(quantity),0)",
    "수량 (ea)": "SUM(quantity)",
    "목표 마진율 (합성 정책)": "0.45",
    "목표 대비 이익 (KRW)": "SUM(gross_profit)-SUM(revenue)*0.45",
}
REGISTRATION_FRESH_SQL = (
    "s.created_at > clock_timestamp()-interval '5 minutes' "
    "AND s.created_at <= clock_timestamp()"
)
REGISTRATION_PIN_KEYS = (
    "workspace", "schema", "table", "fingerprint", "columns", "source_kind", "status", "host",
    "port", "database", "username", "principal", "sslmode", "mapping", "mapping_status",
    "company_id", "company_name", "scope", "schema_hash", "module_hash", "view_equivalent", "visible_scope",
)


def connect_app():
    if "POSTGRES_PASSWORD" not in os.environ:
        from analysis_scope import connect
        return connect()
    return psycopg2.connect(host="app-db", dbname="twinbi_app", user="twinbi",
                            password=os.environ["POSTGRES_PASSWORD"])


def metric(name):
    return {"expressionType": "SQL", "sqlExpression": EXPRESSIONS[name], "label": name}


def binding_digest(binding):
    return "sha256:" + hashlib.sha256(
        json.dumps(binding, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def archived_kind(dashboard_id):
    return f"cost_archived_{int(dashboard_id)}"


def registration_digest(registration):
    return binding_digest({key: value for key, value in registration.items() if key != "recent"})


def lock_cost_binding(cursor, workspace):
    cursor.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0))",
                   ("cost-baseline:" + workspace,))
    if cursor.fetchone() != (True,):
        raise RuntimeError("cost baseline operation busy")
    cursor.execute(
        "SELECT dataset_id,superset_dashboard_id,binding_json FROM workspace_dashboards "
        "WHERE workspace_id=%s AND kind='cost' FOR UPDATE", (workspace,))
    return cursor.fetchone()


def baseline_registration(cursor, dataset_id, *, lock=True):
    cursor.execute(f"""SELECT d.source_id,d.workspace_id,d.schema_name,d.table_name,
        d.schema_fingerprint,d.columns_json,s.source_kind,s.status,s.host,s.hostaddr,
        s.port,s.database_name,s.username,s.query_principal,s.sslmode,
        m.mapping_id,m.mapping_status,m.company_id,m.company_name,m.scope_proof,
        m.schema_hash,m.module_hash,m.view_equivalent,m.visible_scope_json,
        d.superset_dataset_id,s.superset_database_id,
        {REGISTRATION_FRESH_SQL}
        FROM source_datasets d JOIN data_sources s ON s.source_id=d.source_id
        JOIN odoo_mappings m ON m.source_id=s.source_id AND m.dataset_id=d.dataset_id
        WHERE d.dataset_id=%s AND d.workspace_id=s.workspace_id
          AND m.workspace_id=d.workspace_id{" FOR SHARE OF d,s,m" if lock else ""}""", (dataset_id,))
    row = cursor.fetchone()
    if row is None:
        raise RuntimeError("cost baseline registration missing")
    return dict(zip(("source_id", "workspace", "schema", "table", "fingerprint", "columns",
        "source_kind", "status", "host", "hostaddr", "port", "database", "username", "principal", "sslmode",
        "mapping", "mapping_status", "company_id", "company_name", "scope", "schema_hash", "module_hash",
        "view_equivalent", "visible_scope", "bi_dataset_id", "bi_database_id", "recent"), row, strict=True))


def adoption_preflight(cursor, workspace, current, dataset_id, adopt_from, expected_binding, expected_source, decision_ref):
    """Operator-only new basis. A fresh normal registration is not same-DB proof."""
    if (current is None or str(current[0]) != adopt_from or dataset_id == adopt_from
            or binding_digest(current[2]) != expected_binding
            or not isinstance(decision_ref, str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", decision_ref) is None):
        raise RuntimeError("explicit cost baseline approval or binding changed")
    old, new = baseline_registration(cursor, adopt_from), baseline_registration(cursor, dataset_id)
    if registration_digest(old) != expected_source:
        raise RuntimeError("cost baseline original registration changed")
    if (str(old["source_id"]) == str(new["source_id"])
            or old["bi_dataset_id"] == new["bi_dataset_id"]
            or old["bi_database_id"] == new["bi_database_id"]
            or current[2].get("source_id") != str(old["source_id"])
            or current[2].get("dataset_id") != adopt_from
            or current[2].get("schema_fingerprint") != old["fingerprint"]
            or new["recent"] is not True):
        raise RuntimeError("cost baseline requires distinct fresh registered source and dataset")
    if any(old[key] is None or old[key] != new[key] for key in REGISTRATION_PIN_KEYS):
        raise RuntimeError("cost baseline reader or contract pins changed")
    if (new["workspace"] != workspace or new["schema"] != "public"
            or new["table"] != "twinbi_invoiced_product_cost_v1"
            or new["mapping"] != "invoiced_product_cost_v1" or new["source_kind"] != "odoo19"
            or new["status"] != "ready" or new["mapping_status"] != "validated"
            or new["username"] != new["principal"] or not new["username"]
            or new["view_equivalent"] is not True or not new["columns"]
            or type(new["company_id"]) is not int or new["company_id"] != 1
            or new["company_name"] != COMPANY or new["scope"] != "database_rls"
            or new["visible_scope"] != {"companies": [1], "moves": [1], "lines": [1]}
            or any(not isinstance(new[key], str) or re.fullmatch(r"sha256:[0-9a-f]{64}", new[key]) is None
                   for key in ("fingerprint", "schema_hash", "module_hash"))):
        raise RuntimeError("verified exact cost baseline required")
    target, ca = source_target(new["host"], new["port"], new["sslmode"])
    if target["hostaddr"] != new["hostaddr"]:
        raise RuntimeError("cost baseline source address changed")
    return {"kind": "new_target_baseline", "identity_continuity": "unproven",
            "decision_ref": decision_ref, "previous_source_id": str(old["source_id"]),
            "previous_dataset_id": adopt_from, "previous_dashboard_id": current[1],
            "previous_binding_digest": expected_binding, "previous_registration_digest": expected_source,
            "target": target, "ca": ca}


def archive_current(cursor, workspace, current):
    cursor.execute("""UPDATE workspace_dashboards SET kind=%s
        WHERE workspace_id=%s AND kind='cost' AND dataset_id=%s
          AND superset_dashboard_id=%s AND binding_json=%s::jsonb""",
        (archived_kind(current[1]), workspace, str(current[0]), current[1], json.dumps(current[2])))
    if cursor.rowcount != 1:
        raise RuntimeError("cost baseline binding race")


def rollback_baseline(cursor, workspace, dataset_id, restore_dataset, expected_binding):
    """Caller commits one app transaction; retain both dashboard rows and all history."""
    current = lock_cost_binding(cursor, workspace)
    if (not current or str(current[0]) != dataset_id or binding_digest(current[2]) != expected_binding
            or current[2].get("baseline", {}).get("previous_dataset_id") != restore_dataset):
        raise RuntimeError("cost baseline rollback binding changed")
    previous = current[2]["baseline"]
    cursor.execute("""SELECT dataset_id,superset_dashboard_id,binding_json FROM workspace_dashboards
        WHERE workspace_id=%s AND kind=%s AND dataset_id=%s FOR UPDATE""",
        (workspace, archived_kind(previous["previous_dashboard_id"]), restore_dataset))
    restored = cursor.fetchone()
    if (not restored or restored[1] != previous["previous_dashboard_id"]
            or binding_digest(restored[2]) != previous["previous_binding_digest"]
            or registration_digest(baseline_registration(cursor, restore_dataset))
                != previous["previous_registration_digest"]):
        raise RuntimeError("cost baseline rollback original binding changed")
    archive_current(cursor, workspace, current)
    cursor.execute("""UPDATE workspace_dashboards SET kind='cost'
        WHERE workspace_id=%s AND kind=%s AND dataset_id=%s AND superset_dashboard_id=%s""",
        (workspace, archived_kind(restored[1]), restore_dataset, restored[1]))
    if cursor.rowcount != 1:
        raise RuntimeError("cost baseline rollback race")
    return {"status": "configuration_restored_live_read_unverified", "dataset_id": restore_dataset,
            "dashboard_id": restored[1], "archived_dashboard_id": current[1]}


def active_cost_row(cursor, workspace):
    cursor.execute("SELECT to_jsonb(d) FROM workspace_dashboards d WHERE workspace_id=%s AND kind='cost'",
                   (workspace,))
    row = cursor.fetchone()
    if row is None:
        raise RuntimeError("active cost binding missing")
    return row[0]


def cleanup_observation(connection, session):
    failed = False
    for action in (connection.rollback, connection.close, session.rollback):
        try:
            action()
        except Exception:
            failed = True
    if failed:
        raise RuntimeError("observation cleanup uncertain; retry forbidden") from None


def inspect_adoption(cursor, workspace, dataset_id, adopt_from, expected_binding,
                     expected_source, decision_ref, source_id, dashboard_id, expected_row):
    """Read-only app/Superset observations after unknown ACK; never retry or repair."""
    from superset import db
    from superset.connectors.sqla.models import SqlaTable
    from superset.models.dashboard import Dashboard
    from superset.models.slice import Slice

    cursor.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0))",
                   ("cost-baseline:" + workspace,))
    if cursor.fetchone() != (True,):
        raise RuntimeError("cost baseline operation busy; retry forbidden")
    before = active_cost_row(cursor, workspace)
    binding = before["binding_json"]
    origin = binding.get("baseline", {})
    if (str(before["dataset_id"]) != dataset_id or before["superset_dashboard_id"] != dashboard_id
            or binding_digest(before) != expected_row or binding.get("source_id") != source_id
            or origin.get("previous_dataset_id") != adopt_from
            or origin.get("previous_binding_digest") != expected_binding
            or origin.get("previous_registration_digest") != expected_source
            or origin.get("decision_ref") != decision_ref
            or origin.get("kind") != "new_target_baseline" or origin.get("identity_continuity") != "unproven"):
        raise RuntimeError("cost baseline observation mismatch; retry forbidden")
    old, new = baseline_registration(cursor, adopt_from, lock=False), baseline_registration(cursor, dataset_id, lock=False)
    if (registration_digest(old) != expected_source or old["workspace"] != workspace or new["workspace"] != workspace
            or str(new["source_id"]) != source_id or binding.get("dataset_id") != dataset_id
            or binding.get("schema_fingerprint") != new["fingerprint"]
            or binding.get("database_id") != new["bi_database_id"]
            or binding.get("superset_dataset_id") != new["bi_dataset_id"]
            or any(old[key] is None or old[key] != new[key] for key in REGISTRATION_PIN_KEYS)
            or origin.get("target", {}).get("hostaddr") != new["hostaddr"]):
        raise RuntimeError("cost baseline registration mismatch; retry forbidden")
    cursor.execute("""SELECT binding_json FROM workspace_dashboards
        WHERE workspace_id=%s AND kind=%s AND dataset_id=%s AND superset_dashboard_id=%s""",
        (workspace, archived_kind(origin["previous_dashboard_id"]), adopt_from, origin["previous_dashboard_id"]))
    archived = cursor.fetchone()
    if not archived or binding_digest(archived[0]) != expected_binding:
        raise RuntimeError("cost baseline archived binding mismatch; retry forbidden")
    with db.session.no_autoflush:
        dataset = db.session.get(SqlaTable, new["bi_dataset_id"])
        dashboard = db.session.get(Dashboard, dashboard_id)
        if (dataset is None or dashboard is None
                or (dataset.database_id, dataset.schema, dataset.table_name) !=
                    (new["bi_database_id"], "public", "twinbi_invoiced_product_cost_v1")
                or str(dataset.uuid) != binding["dataset_uuid"]
                or dataset.sql or dataset.fetch_values_predicate
                or dataset.template_params not in (None, "", "{}") or dataset.main_dttm_col != "invoice_month"
                or [list(column) for column in sorted((column.column_name, column.type, column.expression)
                    for column in dataset.columns)] != binding["columns"]
                or dashboard.uuid != uuid5(NAMESPACE, f"{dataset_id}:dashboard")
                or json.loads(dashboard.json_metadata) != binding["metadata"]
                or json.loads(dashboard.position_json) != binding["position"]
                or {str(chart.id) for chart in dashboard.slices} != set(binding["charts"])):
            raise RuntimeError("cost baseline Superset IDs or manifest mismatch; retry forbidden")
        for chart_id, expected in binding["charts"].items():
            chart = db.session.get(Slice, int(chart_id))
            if (chart is None or (chart.datasource_id, chart.datasource_type, chart.viz_type) !=
                    (new["bi_dataset_id"], "table", expected["params"]["viz_type"])
                    or json.loads(chart.params) != expected["params"]
                    or json.loads(chart.query_context) != expected["query_context"]):
                raise RuntimeError("cost baseline Superset chart mismatch; retry forbidden")
    if (active_cost_row(cursor, workspace) != before
            or registration_digest(baseline_registration(cursor, dataset_id, lock=False)) != registration_digest(new)
            or registration_digest(baseline_registration(cursor, adopt_from, lock=False)) != expected_source):
        raise RuntimeError("cost baseline changed during observation; retry forbidden")
    return {"status": "adoption_already_applied_metadata_verified", "retry_allowed": False,
            "source_id": source_id, "dataset_id": dataset_id, "dashboard_id": dashboard_id,
            "superset_database_id": new["bi_database_id"], "superset_dataset_id": new["bi_dataset_id"],
            "active_row_digest": expected_row, "registration_recent": new["recent"], "live_read_verified": False}


def bootstrap(dataset_id, *, adopt_from=None, expected_binding=None, expected_source=None, decision_ref=None):
    from superset import db, security_manager
    from superset.connectors.sqla.models import SqlaTable
    from superset.models.dashboard import Dashboard
    from superset.models.slice import Slice

    with connect_app() as connection:
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout='15s'")
            cursor.execute("SET LOCAL lock_timeout='2s'")
            cursor.execute(
                """SELECT d.workspace_id,d.source_id,d.superset_dataset_id,d.schema_fingerprint,s.superset_database_id
                FROM source_datasets d JOIN data_sources s ON s.source_id=d.source_id
                JOIN odoo_mappings m ON m.source_id=s.source_id
                WHERE d.dataset_id=%s AND m.mapping_id='invoiced_product_cost_v1'
                AND m.mapping_status='validated' AND d.schema_name='public' AND d.table_name='twinbi_invoiced_product_cost_v1'""",
                (dataset_id,),
            )
            row = cursor.fetchone()
            if not row:
                raise RuntimeError("explicit validated E2 dataset required")
            workspace, source_id, bi_id, fingerprint, database_id = row
            existing = lock_cost_binding(cursor, workspace)
            baseline = None
            if adopt_from is not None:
                baseline = adoption_preflight(cursor, workspace, existing, dataset_id,
                                              adopt_from, expected_binding, expected_source, decision_ref)
            if existing and str(existing[0]) != dataset_id:
                if baseline is None:
                    raise RuntimeError(
                        "workspace already has another cost dataset; no automatic rebind"
                    )
            title = "한빛상품 원가 시나리오" + (
                " · 새 검증 기준" if baseline is not None or existing and "baseline" in existing[2] else "")
            dataset = db.session.get(SqlaTable, bi_id)
            if not dataset or (
                dataset.database_id,
                dataset.schema,
                dataset.table_name,
            ) != (database_id, "public", "twinbi_invoiced_product_cost_v1"):
                raise RuntimeError("E2 dataset binding changed")
            dataset_key = f"{bi_id}__table"
            specs = [
                (
                    "profit",
                    "kpi",
                    "원가 요약 · 선택 월 · KRW / ea",
                    [],
                    list(EXPRESSIONS),
                    "table",
                ),
                (
                    "profit",
                    "products",
                    "상품별 수익성 · 선택 월",
                    ["product"],
                    list(EXPRESSIONS),
                    "table",
                ),
                (
                    "comparison",
                    "months",
                    "상품·월별 수량 / 원가 / 단위원가 · 전체 완결월",
                    ["invoice_month", "product"],
                    ["수량 (ea)", "판매원가 (KRW)", "가중 단위원가 (KRW/ea)"],
                    "table",
                ),
                (
                    "comparison",
                    "cost-trend",
                    "월별 원가 추이 · 전체 완결월",
                    [],
                    ["판매원가 (KRW)"],
                    "echarts_timeseries_line",
                ),
                (
                    "portfolio",
                    "revenue",
                    "상품별 매출 구성 · 선택 월",
                    ["product"],
                    ["매출 (KRW)"],
                    "pie",
                ),
                (
                    "portfolio",
                    "cogs",
                    "상품별 원가 구성 · 선택 월",
                    ["product"],
                    ["판매원가 (KRW)"],
                    "pie",
                ),
                (
                    "portfolio",
                    "profit-share",
                    "상품별 이익 구성 · 선택 월",
                    ["product"],
                    ["매출총이익 (KRW)"],
                    "pie",
                ),
                (
                    "portfolio",
                    "changes",
                    "상품·월별 매출 / 원가 / 이익 · 전체 완결월",
                    ["invoice_month", "product"],
                    ["매출 (KRW)", "판매원가 (KRW)", "매출총이익 (KRW)"],
                    "table",
                ),
            ]
            charts, expected, excluded = [], {}, []
            tab_charts = {tab: [] for tab, _ in TABS}
            for tab, key, name, columns, names, viz in specs:
                metrics = [metric(name) for name in names]
                params = {
                    "datasource": dataset_key,
                    "viz_type": viz,
                    "groupby": columns,
                    "adhoc_filters": [],
                    "time_range": "No filter",
                    "row_limit": 500,
                    "query_mode": "aggregate",
                    "metrics": metrics,
                    "all_columns": [],
                    "order_desc": False,
                    "show_legend": True,
                    "color_scheme": "supersetColors",
                    "show_labels": True,
                    "label_type": "key",
                    "number_format": "SMART_NUMBER",
                }
                params["column_config"] = {
                    name: {"d3NumberFormat": ".1%" if "마진율" in name else ",.0f"}
                    for name in names
                }
                params["column_config"]["invoice_month"] = {"d3TimeFormat": "%Y-%m"}
                if viz == "pie":
                    params.update(
                        metric=metrics[0],
                        donut=False,
                        labels_outside=True,
                        label_line=True,
                        outerRadius=70,
                        queryFields={"groupby": "groupby", "metric": "metrics"},
                    )
                query = {
                    "datasource": {"id": bi_id, "type": "table"},
                    "force": False,
                    "queries": [
                        {
                            "filters": [],
                            "columns": columns,
                            "metrics": metrics,
                            "row_limit": 500,
                        }
                    ],
                    "result_format": "json",
                    "result_type": "full",
                }
                if viz == "echarts_timeseries_line":
                    params.update(
                        x_axis="invoice_month",
                        time_grain_sqla="P1M",
                        seriesType="line",
                        markerEnabled=True,
                        x_axis_time_format="%Y-%m",
                        tooltipTimeFormat="%Y-%m",
                        y_axis_format=",.0f",
                        show_legend=False,
                    )
                    query["queries"][0].update(
                        columns=["invoice_month"],
                        series_columns=[],
                        orderby=[["invoice_month", True]],
                        post_processing=[
                            {
                                "operation": "pivot",
                                "options": {
                                    "index": ["invoice_month"],
                                    "columns": [],
                                    "aggregates": {names[0]: {"operator": "mean"}},
                                    "drop_missing_columns": True,
                                },
                            },
                            {"operation": "flatten"},
                        ],
                    )
                asset_uuid = uuid5(NAMESPACE, f"{dataset_id}:chart:{key}")
                chart = db.session.query(Slice).filter_by(uuid=asset_uuid).one_or_none()
                if chart is None:
                    chart = Slice(
                        uuid=asset_uuid,
                        slice_name=name,
                        datasource_id=bi_id,
                        datasource_type="table",
                        viz_type=viz,
                        params=json.dumps(params),
                        query_context=json.dumps(query),
                        description=SCOPE
                        if key in {"months", "cost-trend", "changes"}
                        else "한빛상품 · FIFO / KRW / ea · 목표 45%는 합성 시나리오 정책",
                    )
                    db.session.add(chart)
                    db.session.flush()
                elif (
                    chart.datasource_id,
                    chart.datasource_type,
                    chart.viz_type,
                    json.loads(chart.params),
                    json.loads(chart.query_context),
                ) != (bi_id, "table", viz, params, query):
                    raise RuntimeError("tracked cost chart changed; refusing overwrite")
                charts.append(chart)
                tab_charts[tab].append(chart)
                expected[str(chart.id)] = {"params": params, "query_context": query}
                if key in {"months", "cost-trend", "changes"}:
                    excluded.append(chart.id)
            position = {
                "DASHBOARD_VERSION_KEY": "v2",
                "ROOT_ID": {"id": "ROOT_ID", "type": "ROOT", "children": ["GRID_ID"]},
                "GRID_ID": {
                    "id": "GRID_ID",
                    "type": "GRID",
                    "parents": ["ROOT_ID"],
                    "children": ["ROW-help", "TABS-cost"],
                },
                "HEADER_ID": {
                    "id": "HEADER_ID",
                    "type": "HEADER",
                    "meta": {"text": title},
                },
                "TABS-cost": {
                    "id": "TABS-cost",
                    "type": "TABS",
                    "parents": ["ROOT_ID", "GRID_ID"],
                    "children": [f"TAB-cost-{tab}" for tab, _ in TABS],
                    "meta": {},
                },
            }
            position["ROW-help"] = {
                "id": "ROW-help",
                "type": "ROW",
                "parents": ["ROOT_ID", "GRID_ID"],
                "children": ["MARKDOWN-help"],
                "meta": {"background": "BACKGROUND_TRANSPARENT"},
            }
            position["MARKDOWN-help"] = {
                "id": "MARKDOWN-help",
                "type": "MARKDOWN",
                "parents": ["ROOT_ID", "GRID_ID", "ROW-help"],
                "children": [],
                "meta": {
                    "width": 12,
                    "height": 12,
                    "code": "**한빛상품 · FIFO · KRW / ea · 목표 45%는 합성 시나리오 정책**\n\n월 미선택 chart는 전체 완결기간입니다. Chat 원가 요약은 기준 월 1개 선택이 필요합니다. 전월 비교·월별 변화는 월 filter를 적용하지 않는 전체 완결월 추이입니다.",
                },
            }
            for tab, name in TABS:
                tab_id = f"TAB-cost-{tab}"
                parents = ["ROOT_ID", "GRID_ID", "TABS-cost"]
                position[tab_id] = {
                    "id": tab_id,
                    "type": "TAB",
                    "parents": parents,
                    "children": [],
                    "meta": {"text": name},
                }
                for index, chart in enumerate(tab_charts[tab]):
                    compact = tab == "portfolio" and index < 3
                    row_id = "ROW-portfolio-pies" if compact else f"ROW-{chart.id}"
                    chart_key = f"CHART-{chart.id}"
                    if row_id not in position:
                        position[tab_id]["children"].append(row_id)
                        position[row_id] = {
                            "id": row_id,
                            "type": "ROW",
                            "parents": parents + [tab_id],
                            "children": [],
                            "meta": {"background": "BACKGROUND_TRANSPARENT"},
                        }
                    position[row_id]["children"].append(chart_key)
                    height = 22 if tab == "profit" else 40
                    position[chart_key] = {
                        "id": chart_key,
                        "type": "CHART",
                        "parents": parents + [tab_id, row_id],
                        "children": [],
                        "meta": {
                            "chartId": chart.id,
                            "height": height,
                            "width": 4 if compact else 12,
                            "sliceName": chart.slice_name,
                            "uuid": str(chart.uuid),
                        },
                    }
            filters = []
            for key, column, name in [
                ("product", "product", "상품"),
                ("month", "invoice_month", "요약 기준 월 (완결월 1개)"),
            ]:
                blocked = excluded if key == "month" else []
                filters.append(
                    {
                        "id": f"NATIVE_FILTER-cost-{key}",
                        "name": name,
                        "filterType": "filter_select",
                        "targets": [{"column": {"name": column}, "datasetId": bi_id}],
                        "defaultDataMask": {
                            "extraFormData": {},
                            "filterState": {},
                            "ownState": {},
                        },
                        "controlValues": {
                            "defaultToFirstItem": False,
                            "enableEmptyFilter": False,
                            "inverseSelection": False,
                            "multiSelect": True,
                            "searchAllOptions": False,
                        },
                        "cascadeParentIds": [],
                        "scope": {"rootPath": ["ROOT_ID"], "excluded": blocked},
                        "type": "NATIVE_FILTER",
                        "chartsInScope": [
                            chart.id for chart in charts if chart.id not in blocked
                        ],
                        "tabsInScope": [
                            f"TAB-cost-{tab}"
                            for tab, _ in TABS
                            if key == "product" or tab != "comparison"
                        ],
                    }
                )
            metadata = {
                "color_scheme": "supersetColors",
                # Keep fixture products distinct after single-product filter changes.
                "label_colors": {"A": "#1F77B4", "B": "#FF7F0E"},
                "default_filters": "{}",
                "refresh_frequency": 0,
                "cross_filters_enabled": False,
                "native_filter_configuration": filters,
            }
            dashboard_uuid = uuid5(NAMESPACE, f"{dataset_id}:dashboard")
            dashboard = (
                db.session.query(Dashboard).filter_by(uuid=dashboard_uuid).one_or_none()
            )
            if dashboard is None:
                dashboard = Dashboard(
                    uuid=dashboard_uuid,
                    dashboard_title=title,
                    slug=f"cost-{dataset_id}",
                    published=True,
                    position_json=json.dumps(position),
                    json_metadata=json.dumps(metadata),
                    slices=charts,
                )
                db.session.add(dashboard)
                db.session.flush()
            elif (
                json.loads(dashboard.position_json) != position
                or json.loads(dashboard.json_metadata) != metadata
                or {chart.id for chart in dashboard.slices}
                != {chart.id for chart in charts}
            ):
                raise RuntimeError("tracked cost dashboard changed; refusing overwrite")
            binding = {
                "contract": "w1-v1",
                "source_id": str(source_id),
                "dataset_id": dataset_id,
                "schema_fingerprint": fingerprint,
                "dataset_uuid": str(dataset.uuid),
                "columns": [
                    list(column)
                    for column in sorted(
                        (column.column_name, column.type, column.expression)
                        for column in dataset.columns
                    )
                ],
                "database_id": database_id,
                "superset_dataset_id": bi_id,
                "charts": expected,
                "metadata": metadata,
                "position": position,
            }
            if baseline is not None:
                # All assets have new IDs. Old source/address/binding and approvals are unchanged.
                binding["baseline"] = baseline
            elif existing and "baseline" in existing[2]:
                binding["baseline"] = existing[2]["baseline"]
            db.session.commit()
            if baseline is not None:
                fresh = adoption_preflight(cursor, workspace, existing, dataset_id,
                                           adopt_from, expected_binding, expected_source, decision_ref)
                if fresh != baseline:
                    raise RuntimeError("cost baseline policy changed during preparation")
                archive_current(cursor, workspace, existing)
            cursor.execute(
                """INSERT INTO workspace_dashboards(workspace_id,superset_dashboard_id,kind,name,dataset_id,binding_json)
                VALUES(%s,%s,'cost',%s,%s,%s::jsonb) ON CONFLICT(workspace_id,kind) DO NOTHING""",
                (
                    workspace,
                    dashboard.id,
                    dashboard.dashboard_title,
                    dataset_id,
                    json.dumps(binding),
                ),
            )
            cursor.execute(
                "SELECT binding_json FROM workspace_dashboards WHERE workspace_id=%s AND kind='cost'",
                (workspace,),
            )
            if cursor.fetchone()[0] != binding:
                raise RuntimeError("stored cost binding changed; refusing overwrite")
            return {
                "dataset_id": dataset_id,
                "dashboard_id": dashboard.id,
                "url": f"/superset/dashboard/{dashboard.id}/",
                "charts": [chart.id for chart in charts],
            }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("dataset_id", type=lambda value: str(UUID(value)))
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--adopt-from", type=lambda value: str(UUID(value)))
    operation.add_argument("--rollback-to", type=lambda value: str(UUID(value)))
    operation.add_argument("--inspect-adoption-from", type=lambda value: str(UUID(value)))
    parser.add_argument("--expected-binding")
    parser.add_argument("--expected-source")
    parser.add_argument("--decision-ref")
    parser.add_argument("--source-id", type=lambda value: str(UUID(value)))
    parser.add_argument("--dashboard-id", type=int)
    parser.add_argument("--expected-row")
    args = parser.parse_args()
    if (args.adopt_from or args.rollback_to or args.inspect_adoption_from) and not args.expected_binding:
        parser.error("explicit baseline operation requires --expected-binding")
    if (args.adopt_from or args.inspect_adoption_from) and (not args.decision_ref or not args.expected_source):
        parser.error("new baseline requires --decision-ref and --expected-source")
    if not (args.adopt_from or args.rollback_to or args.inspect_adoption_from) and (args.expected_binding or args.expected_source or args.decision_ref):
        parser.error("baseline approval fields require an explicit operation")
    if args.rollback_to and (args.expected_source or args.decision_ref):
        parser.error("rollback uses the stored original baseline, not a new approval")
    if args.inspect_adoption_from and not (args.source_id and args.dashboard_id and args.expected_row):
        parser.error("inspection requires --source-id, --dashboard-id and --expected-row")
    if not args.inspect_adoption_from and (args.source_id or args.dashboard_id or args.expected_row):
        parser.error("active row pins require an explicit inspection")
    dataset_id = args.dataset_id
    if args.rollback_to:
        with connect_app() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL statement_timeout='15s'")
                cursor.execute("SET LOCAL lock_timeout='2s'")
                registration = baseline_registration(cursor, dataset_id)
                result = rollback_baseline(cursor, registration["workspace"], dataset_id,
                                           args.rollback_to, args.expected_binding)
        print("W1_BASELINE_ROLLBACK " + json.dumps(result, sort_keys=True))
        raise SystemExit(0)
    from superset.app import create_app

    with create_app().app_context():
        if args.inspect_adoption_from:
            from sqlalchemy import text
            from superset import db
            connection = connect_app()
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION READ ONLY")
                    cursor.execute("SET LOCAL statement_timeout='15s'")
                    cursor.execute("SET LOCAL lock_timeout='2s'")
                    db.session.rollback()
                    db.session.execute(text("SET TRANSACTION READ ONLY"))
                    registration = baseline_registration(cursor, dataset_id, lock=False)
                    result = inspect_adoption(cursor, registration["workspace"], dataset_id,
                        args.inspect_adoption_from, args.expected_binding, args.expected_source,
                        args.decision_ref, args.source_id, args.dashboard_id, args.expected_row)
            finally:
                cleanup_observation(connection, db.session)
            print("W1_ADOPTION_OBSERVATION " + json.dumps(result, sort_keys=True))
        else:
            print("W1_DASHBOARD " + json.dumps(bootstrap(dataset_id, adopt_from=args.adopt_from,
                expected_binding=args.expected_binding, expected_source=args.expected_source,
                decision_ref=args.decision_ref), sort_keys=True))
