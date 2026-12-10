"""W1 public API checks on this checkout's synthetic cost runtime only."""

import json
import os
import sys
import time
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from urllib.parse import urlencode
from urllib.request import Request
from uuid import uuid4

import psycopg

from app import connect
from cost_context import normalize_cost_mask, summary
from source_policy import SourceRejected
from validate_m2_2 import client, request, require
from validate_m3_4 import (
    BASE_URL,
    next_state,
    relay_request,
    raw_request,
    PUBLIC_ORIGIN,
)


def metadata_connection():
    return psycopg.connect(
        host="app-db",
        dbname="twinbi_superset",
        user="twinbi",
        password=os.environ["DB_PASSWORD"],
    )


def prepare():
    with connect() as connection:
        row = connection.execute(
            "SELECT dataset_id FROM workspace_dashboards WHERE workspace_id='ws_alpha' AND kind='cost'"
        ).fetchone()
    if row:
        return str(row[0])
    with connect() as connection:
        rows = connection.execute(
            "SELECT d.dataset_id FROM source_datasets d JOIN data_sources s ON s.source_id=d.source_id WHERE s.workspace_id='ws_alpha' AND s.name='W1 synthetic scenario'"
        ).fetchall()
    if rows:
        require(len(rows) == 1, "ambiguous W1 fixture source")
        return str(rows[0][0])
    alpha = client("user_alpha", "ws_alpha")
    status, source = request(
        alpha,
        "POST",
        "/api/workspaces/ws_alpha/sources/odoo19",
        {
            "name": "W1 synthetic scenario",
            "host": "odoo-cost-db",
            "port": 5432,
            "database": "twinbi_odoo19_community_cost_v1",
            "username": "odoo_cost_analytics",
            "password": os.environ["TWINBI_COST_READER_PASSWORD"],
            "sslmode": "disable",
            "company_id": 1,
            "company_name": "한빛상품",
            "scope_proof": "database_rls",
            "mapping_id": "invoiced_product_cost_v1",
        },
    )
    require(
        status == 201 and source["status"] == "ready", f"W1 source rejected: {status}"
    )
    return source["dataset"]["dataset_id"]


def main():
    alpha, other, beta = (
        client("user_alpha", "ws_alpha"),
        client("user_alpha", "ws_alpha"),
        client("user_beta", "ws_beta"),
    )
    _, session = request(alpha, "GET", "/api/session")
    cost = next(item for item in session["dashboards"] if item["kind"] == "cost")
    dashboard = cost["superset_dashboard_id"]
    base = f"/api/workspaces/ws_alpha/sessions/{session['session_id']}/dashboards/{dashboard}"
    require(
        session["dashboard"]["superset_dashboard_id"] != dashboard,
        "legacy default replaced",
    )
    status, csrf_body = request(alpha, "GET", "/api/v1/security/csrf_token/")
    require(status == 200, "BI csrf")
    csrf = csrf_body["result"]

    def state(products, months):
        mask = {}
        for key, column, values in [
            ("product", "product", products),
            ("month", "invoice_month", months),
        ]:
            mask[f"NATIVE_FILTER-cost-{key}"] = {
                "id": f"NATIVE_FILTER-cost-{key}",
                "extraFormData": {
                    "filters": [{"col": column, "op": "IN", "val": values}]
                }
                if values
                else {},
                # Observed in Superset 6.1 browser PUT: DATE is epoch ms, label is ISO.
                "filterState": {
                    "value": values or None,
                    "label": ", ".join(str(value) for value in values),
                    "excludeFilterValues": True,
                },
                "ownState": {},
            }
        return {"value": json.dumps(mask)}

    def change(products, months, expected=201):
        status, payload = relay_request(
            alpha,
            "POST",
            f"/api/v1/dashboard/{dashboard}/filter_state?tab_id=w1",
            state(products, months),
            csrf,
        )
        require(status == expected, f"cost filter status {status}: {payload}")
        return request(alpha, "GET", base + "/state")[1]

    first = change(["A"], [1769904000000])
    require(
        first["normalization_version"] == 3
        and first["filters"][1]["values"] == ["2026-02-01"],
        "DATE filter normalization",
    )
    repeated = change(["A"], [1769904000000])
    require(repeated["revision"] == first["revision"], "retry changed revision")
    key = repeated["superset_filter_state_key"]
    restore_path = f"/api/v1/dashboard/{dashboard}/filter_state/{key}"
    status, restored = request(alpha, "GET", restore_path)
    require(status == 200 and restored, "same-session BI reload key rejected")
    require(request(alpha, "GET", base + "/state")[1] == repeated, "GET mutated state")
    for reader, path in [
        (other, restore_path),
        (beta, restore_path),
        (
            alpha,
            f"/api/v1/dashboard/{session['dashboard']['superset_dashboard_id']}/filter_state/{key}",
        ),
        (alpha, f"/api/v1/dashboard/{dashboard}/filter_state/unknown-w1-key"),
    ]:
        require(
            request(reader, "GET", path)[0] == 404,
            "foreign/unknown reload key accepted",
        )
        _, reader_csrf = request(reader, "GET", "/api/v1/security/csrf_token/")
        require(
            relay_request(
                reader,
                "PUT",
                path,
                state(["B"], [1769904000000]),
                reader_csrf["result"],
            )[0]
            == 404,
            "foreign/unknown filter key was writable",
        )
    require(
        request(alpha, "GET", restore_path) == (status, restored),
        "foreign PUT changed BI scope",
    )
    require(
        relay_request(
            alpha,
            "PUT",
            restore_path + "?tab_id=w1",
            state(["A"], [1769904000000]),
            csrf,
        )[0]
        == 200,
        "owner could not update issued key",
    )
    status, run = request(alpha, "POST", base + "/cost-runs", {})
    require(status == 200, f"cost run {status}: {run}")
    expected = {
        "quantity": "80",
        "revenue": "16000",
        "cogs": "9600",
        "gross_profit": "6400",
        "margin_rate": "0.4",
        "unit_cost": "120",
        "target_gap": "-800",
    }
    require(
        all(
            Decimal(run["result"]["current"][key]) == Decimal(value)
            for key, value in expected.items()
        ),
        "A-Feb oracle",
    )
    require(Decimal(run["result"]["comparison"]["cogs"]) == 10000, "A-Jan comparison")
    require(
        run["evidence"]["analysis_state"] == first
        and run["evidence"]["model_called"] is False,
        "snapshot/model boundary",
    )
    zero = summary(
        [{"quantity": "0", "revenue": "0", "cogs": "0", "gross_profit": "0"}]
    )
    require(
        zero["margin_rate"] is None and zero["unit_cost"] is None,
        "zero denominator coerced",
    )
    for raw in [
        "[]",
        '{"unknown":{}}',
        '{"NATIVE_FILTER-cost-month":{"extraFormData":{"time_range":"Last month"}}}',
        '{"NATIVE_FILTER-cost-month":{"extraFormData":{"filters":[{"col":"invoice_month","op":"IN","val":[true]}]}}}',
    ]:
        try:
            normalize_cost_mask(raw, "w1")
        except SourceRejected:
            pass
        else:
            raise AssertionError("malformed cost mask accepted")
    with connect() as connection:
        binding = connection.execute(
            "SELECT binding_json FROM workspace_dashboards WHERE superset_dashboard_id=%s",
            (dashboard,),
        ).fetchone()[0]
    require(
        binding["metadata"].get("label_colors") == {"A": "#1F77B4", "B": "#FF7F0E"},
        "fixture product colors must remain distinct across filter changes",
    )

    def refresh_chart(item):
        chart_id, definition = item
        query = deepcopy(definition["query_context"])
        query["force"] = True
        query["queries"][0]["filters"] = [{"col": "product", "op": "IN", "val": ["B"]}]
        query["form_data"] = {
            **definition["params"],
            "slice_id": int(chart_id),
            "dashboardId": dashboard,
        }
        return relay_request(
            alpha, "POST", f"/api/v1/chart/data?dashboard_id={dashboard}", query, csrf
        )[0]

    with alpha.open(
        Request(
            BASE_URL + base + "/state/events",
            headers={"Host": PUBLIC_ORIGIN.split("//", 1)[1]},
        ),
        timeout=5,
    ) as stream:
        require(
            next_state(stream)["state"]["revision"] == first["revision"],
            "SSE initial state",
        )
        with ThreadPoolExecutor(max_workers=8) as pool:
            started = time.monotonic()
            refreshes = [
                pool.submit(refresh_chart, item) for item in binding["charts"].items()
            ]
            change(["B"], [1769904000000])
            update = next_state(stream)
            elapsed = time.monotonic() - started
            require(
                elapsed < 3 and update["state"]["filters"][0]["values"] == ["B"],
                "concurrent chart/SSE deadline/scope",
            )
            require(
                all(refresh.result() == 200 for refresh in refreshes),
                "concurrent chart query failed",
            )
            print(f"W1 eight-chart refresh + filter/SSE: {elapsed:.3f}s")
    change(["A"], [1769904000000])
    with connect() as connection:
        binding = connection.execute(
            "SELECT binding_json FROM workspace_dashboards WHERE superset_dashboard_id=%s",
            (dashboard,),
        ).fetchone()[0]
    require(
        request(
            alpha, "DELETE", "/api/workspaces/ws_alpha/sources/" + binding["source_id"]
        )[0]
        == 409,
        "bound source deletion was not explicit",
    )
    # Only this synthetic runtime's generated metadata is mutated, then restored.
    chart_id = int(next(iter(binding["charts"])))
    with metadata_connection() as database:
        original = database.execute(
            "SELECT datasource_id,params FROM slices WHERE id=%s", (chart_id,)
        ).fetchone()
        replacement = database.execute(
            "SELECT id FROM tables WHERE id<>%s ORDER BY id LIMIT 1", (original[0],)
        ).fetchone()[0]
        database.execute(
            "UPDATE slices SET datasource_id=%s WHERE id=%s", (replacement, chart_id)
        )
    try:
        require(
            request(alpha, "POST", base + "/cost-runs", {})[0] == 422,
            "different dataset with same chart accepted",
        )
        change(["A"], [1769904000000], 422)
    finally:
        with metadata_connection() as database:
            database.execute(
                "UPDATE slices SET datasource_id=%s WHERE id=%s",
                (original[0], chart_id),
            )
    with metadata_connection() as database:
        original_viz = database.execute(
            "SELECT viz_type FROM slices WHERE id=%s", (chart_id,)
        ).fetchone()[0]
        database.execute("UPDATE slices SET viz_type='pie' WHERE id=%s", (chart_id,))
    try:
        require(
            request(alpha, "POST", base + "/cost-runs", {})[0] == 422,
            "actual chart plugin drift accepted",
        )
    finally:
        with metadata_connection() as database:
            database.execute(
                "UPDATE slices SET viz_type=%s WHERE id=%s", (original_viz, chart_id)
            )
    with metadata_connection() as database:
        database.execute(
            "DELETE FROM dashboard_slices WHERE dashboard_id=%s AND slice_id=%s",
            (dashboard, chart_id),
        )
    try:
        require(
            request(alpha, "POST", base + "/cost-runs", {})[0] == 422,
            "removed dashboard chart accepted",
        )
    finally:
        with metadata_connection() as database:
            database.execute(
                "INSERT INTO dashboard_slices(dashboard_id,slice_id) VALUES(%s,%s)",
                (dashboard, chart_id),
            )
    changed = deepcopy(binding["metadata"])
    altered_params = deepcopy(binding["charts"][str(chart_id)]["params"])
    altered_params["adhoc_filters"] = [
        {"expressionType": "SQL", "sqlExpression": "false", "clause": "WHERE"}
    ]
    with metadata_connection() as database:
        database.execute(
            "UPDATE slices SET params=%s WHERE id=%s",
            (json.dumps(altered_params), chart_id),
        )
    try:
        change(["A"], [1769904000000], 422)
        require(
            request(alpha, "POST", base + "/cost-runs", {})[0] == 422,
            "added chart SQL accepted",
        )
    finally:
        with metadata_connection() as database:
            database.execute(
                "UPDATE slices SET params=%s WHERE id=%s", (original[1], chart_id)
            )
    with metadata_connection() as database:
        original_query = database.execute(
            "SELECT query_context FROM slices WHERE id=%s", (chart_id,)
        ).fetchone()[0]
        database.execute(
            "UPDATE slices SET query_context='{}' WHERE id=%s", (chart_id,)
        )
    try:
        # The browser regenerates its query from unchanged authoritative form_data.
        # State observation remains valid, but a test-run also verifies stored SQL.
        change(["A"], [1769904000000])
        require(
            request(alpha, "POST", base + "/cost-runs", {})[0] == 422,
            "stored query drift accepted by run",
        )
    finally:
        with metadata_connection() as database:
            database.execute(
                "UPDATE slices SET query_context=%s WHERE id=%s",
                (original_query, chart_id),
            )
    changed["native_filter_configuration"][1]["targets"][0]["column"]["name"] = (
        "product"
    )
    with metadata_connection() as database:
        original_meta = database.execute(
            "SELECT json_metadata FROM dashboards WHERE id=%s", (dashboard,)
        ).fetchone()[0]
        database.execute(
            "UPDATE dashboards SET json_metadata=%s WHERE id=%s",
            (json.dumps(changed), dashboard),
        )
    try:
        require(
            request(alpha, "POST", base + "/cost-runs", {})[0] == 422,
            "changed month semantic binding accepted",
        )
    finally:
        with metadata_connection() as database:
            database.execute(
                "UPDATE dashboards SET json_metadata=%s WHERE id=%s",
                (original_meta, dashboard),
            )
    with connect() as connection:
        source = connection.execute(
            "SELECT host FROM data_sources WHERE source_id=%s", (binding["source_id"],)
        ).fetchone()[0]
        connection.execute(
            "UPDATE data_sources SET host='unapproved.invalid' WHERE source_id=%s",
            (binding["source_id"],),
        )
    try:
        require(
            request(alpha, "POST", base + "/cost-runs", {})[0] == 422,
            "revoked source endpoint accepted",
        )
    finally:
        with connect() as connection:
            connection.execute(
                "UPDATE data_sources SET host=%s WHERE source_id=%s",
                (source, binding["source_id"]),
            )
    require(
        request(alpha, "POST", base + "/cost-runs", {})[0] == 200,
        "binding/source recovery",
    )

    def log_events(events):
        status, _ = raw_request(
            alpha,
            "POST",
            "/superset/log/?explode=events",
            urlencode({"events": json.dumps(events)}).encode(),
            {
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": PUBLIC_ORIGIN,
            },
        )
        require(status == 200, "cost mount/select log rejected")
        return request(alpha, "GET", base + "/state")[1]

    tick = int(time.time() * 1000)
    mount = {"event_name": "mount_dashboard", "dashboard_id": dashboard, "ts": tick + 1}
    selected = {
        "event_name": "select_dashboard_tab",
        "dashboard_id": dashboard,
        "target_id": "TAB-cost-portfolio",
        "ts": tick,
    }
    require(
        log_events([selected])["active_tabs"] == ["TAB-cost-portfolio"],
        "explicit tab missing",
    )
    require(log_events([mount])["active_tabs"] == [], "reload preserved stale tab")
    require(
        change(["A"], [1769904000000])["active_tabs"] == [],
        "filter guessed initial tab",
    )
    selected["ts"] = tick + 2
    selected_state = log_events([selected])
    require(
        log_events([mount]) == selected_state,
        "duplicate mount erased later explicit tab",
    )
    require(
        log_events([{**mount, "ts": tick - 1}]) == selected_state,
        "delayed mount erased later explicit tab",
    )
    for invalid_ms in [True, "1788853659627", 0, 4102444800000]:
        require(
            log_events([{**mount, "ts": invalid_ms}]) == selected_state,
            "invalid timestamp changed tab",
        )
    selected.update(target_id="TAB-cost-comparison", ts=tick + 4)
    require(
        log_events([{**mount, "ts": tick + 3}, selected])["active_tabs"]
        == ["TAB-cost-comparison"],
        "batch mount won over select",
    )
    selected.update(target_id="TAB-cost-portfolio", ts=tick + 5)
    require(
        log_events([selected, {**mount, "ts": tick + 6}])["active_tabs"]
        == ["TAB-cost-portfolio"],
        "batch trailing mount won over select",
    )
    wrong_tab = urlencode(
        {
            "events": json.dumps(
                [
                    {
                        "event_name": "select_dashboard_tab",
                        "dashboard_id": dashboard,
                        "target_id": "TAB-region",
                        "ts": tick + 7,
                    }
                ]
            )
        }
    ).encode()
    require(
        raw_request(
            alpha,
            "POST",
            "/superset/log/?explode=events",
            wrong_tab,
            {
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": PUBLIC_ORIGIN,
            },
        )[0]
        == 422,
        "cross-kind tab accepted",
    )
    for products, months in [
        (["A"], []),
        (["A"], ["2026-01-01", "2026-02-01"]),
        (["A"], ["2026-04-01"]),
        (["B"], ["2026-03-01"]),
        (["unknown"], ["2026-02-01"]),
        (["A"], ["0001-01-01"]),
    ]:
        change(products, months)
        require(
            request(alpha, "POST", base + "/cost-runs", {})[0] == 422,
            "invalid scope ran",
        )
    change(["A"], ["2026-02-15"], 422)
    change([], ["2026-02-01"])
    status, total = request(alpha, "POST", base + "/cost-runs", {})
    require(
        status == 200 and Decimal(total["result"]["current"]["cogs"]) == 24300,
        "A/B total",
    )
    saved = request(alpha, "GET", base + "/cost-runs")[1]["runs"]
    require(
        next(item for item in saved if item["run_id"] == run["run_id"])["evidence"]
        == run["evidence"],
        "past evidence changed",
    )
    require(request(other, "GET", base + "/cost-runs")[0] == 404, "session leak")
    require(request(beta, "GET", base + "/cost-runs")[0] == 404, "workspace leak")
    require(
        request(alpha, "POST", base + "/cost-runs", {"parent_run_id": str(uuid4())})[0]
        == 422,
        "unknown parent accepted",
    )
    require(
        request(alpha, "POST", base + "/cost-runs", {"parent_run_id": run["run_id"]})[0]
        == 200,
        "same scope parent rejected",
    )
    require(
        request(alpha, "POST", base + "/workflow-runs")[0] == 422,
        "legacy workflow on cost dashboard",
    )
    status, turn = request(
        alpha, "POST", base + "/chat/turns", {"message": "상품 A 원가 분석해줘"}
    )
    require(
        status == 200 and turn["agent"]["model_called"] is False,
        "cost natural-language path called model",
    )
    print(
        "W1 canonical DATE/product scope, fixed decimal oracle, prior/total, missing/ambiguous scope, immutable runs, parent/session/workspace and model-deny passed"
    )


if __name__ == "__main__":
    if sys.argv[1:] == ["--prepare"]:
        print("W1_DATASET " + prepare())
    elif not sys.argv[1:]:
        main()
    else:
        raise SystemExit(64)
