import json
import os
import time
from html.parser import HTMLParser
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request
from uuid import uuid4

import psycopg

from validate_m2_2 import BASE_URL, PASSWORD, client, request, require, source_body
from validate_m3_2 import candidate


PUBLIC_ORIGIN = os.environ["TWINBI_PUBLIC_ORIGIN"]


class CsrfParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.token = None

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "input" and values.get("id") == "csrf_token":
            self.token = values.get("value")


def raw_request(opener, method, path, body=None, headers=None):
    request_headers = {"Host": urlsplit(PUBLIC_ORIGIN).netloc, **(headers or {})}
    call = Request(
        BASE_URL + path,
        data=body,
        headers=request_headers,
        method=method,
    )
    try:
        with opener.open(call, timeout=30) as response:
            return response.status, response.read()
    except HTTPError as error:
        return error.code, error.read()


def relay_request(opener, method, path, body, csrf):
    encoded = json.dumps(body).encode()
    status, raw = raw_request(
        opener,
        method,
        path,
        encoded,
        {
            "Content-Type": "application/json",
            "Origin": PUBLIC_ORIGIN,
            "Referer": PUBLIC_ORIGIN + "/superset/",
            "X-CSRFToken": csrf,
        },
    )
    return status, json.loads(raw) if raw else None


def selection_body(chart_id, values):
    mask = {
        str(chart_id): {
            "extraFormData": {
                "filters": (
                    [{"col": "region", "op": "IN", "val": values}]
                    if values else []
                ),
            },
            "filterState": {
                "value": [[value] for value in values] or None,
                "selectedValues": values or None,
            },
        }
    }
    return {"value": json.dumps(mask, separators=(",", ":"))}


def chart_body(dashboard_id, chart_id, dataset_id, values):
    filters = (
        [{"col": "region", "op": "IN", "val": values}]
        if values else []
    )
    return {
        "datasource": {"id": dataset_id, "type": "table"},
        "force": False,
        "queries": [{
            "filters": filters,
            "columns": ["category"],
            "metrics": ["sum_revenue", "sum_cost", "gross_margin"],
            "row_limit": 100,
            "order_desc": True,
        }],
        "form_data": {
            "datasource": f"{dataset_id}__table",
            "viz_type": "table",
            "slice_id": chart_id,
            "groupby": ["category"],
            "extra_form_data": {"filters": filters},
            "dashboardId": dashboard_id,
        },
        "result_format": "json",
        "result_type": "full",
    }


def next_state(stream):
    fields = {}
    while True:
        raw = stream.readline()
        require(raw, "state stream ended")
        line = raw.decode().rstrip("\r\n")
        if not line:
            if fields.get("event") == "state" and "data" in fields:
                return json.loads(fields["data"])
            fields = {}
            continue
        if line.startswith(":"):
            continue
        name, separator, value = line.partition(":")
        if separator:
            fields[name] = value.lstrip()


def dashboard_path(session, dashboard_id):
    return (
        f"/api/workspaces/ws_alpha/sessions/{session['session_id']}"
        f"/dashboards/{dashboard_id}"
    )


def main():
    alpha = client("user_alpha", "ws_alpha")
    status, session = request(alpha, "GET", "/api/session")
    require(status == 200 and session["dashboard"], "dashboard missing")
    dashboard_id = session["dashboard"]["superset_dashboard_id"]
    with psycopg.connect(
        host="app-db",
        dbname="twinbi_app",
        user="twinbi",
        password=PASSWORD,
    ) as database:
        chart_id, category_chart_id = database.execute(
            "SELECT region_chart_id, category_chart_id FROM workspace_dashboards "
            "WHERE workspace_id = 'ws_alpha' AND kind = 'mini_erp'",
        ).fetchone()
    with psycopg.connect(
        host="app-db",
        dbname="twinbi_superset",
        user="twinbi",
        password=PASSWORD,
    ) as database:
        fixture_dataset_id = database.execute(
            "SELECT id FROM tables WHERE uuid = "
            "'982d8f00-acde-4bd1-9463-50e1d09ecbcb'",
        ).fetchone()[0]
    require(
        all(isinstance(value, int) and value > 0 for value in (
            chart_id, category_chart_id, fixture_dataset_id,
        )),
        "selection charts or dataset not bound",
    )

    status, page = raw_request(
        alpha,
        "GET",
        f"/superset/dashboard/{dashboard_id}/",
    )
    parser = CsrfParser()
    parser.feed(page.decode(errors="replace"))
    csrf = parser.token
    require(status == 200 and csrf, "Superset CSRF bootstrap failed")

    base = dashboard_path(session, dashboard_id)
    state_path = base + "/state"
    stream_call = Request(
        BASE_URL + state_path + "/events",
        headers={"Accept": "text/event-stream", "Host": urlsplit(PUBLIC_ORIGIN).netloc},
    )
    source = None
    with alpha.open(stream_call, timeout=60) as stream:
        initial = next_state(stream)
        require(
            initial["source"] == "snapshot"
            and initial["state"]["normalization_version"] == 2
            and initial["state"]["chart_selection"] is None,
            f"initial selection state drifted: {initial}",
        )

        create_path = f"/api/v1/dashboard/{dashboard_id}/filter_state?tab_id=1"
        started = time.monotonic()
        status, created = relay_request(
            alpha,
            "POST",
            create_path,
            selection_body(chart_id, ["Seoul"]),
            csrf,
        )
        require(status == 201, f"selection relay failed: {status} {created}")
        key = created.get("key") if isinstance(created, dict) else None
        if key is None and isinstance(created, dict):
            result = created.get("result")
            key = result.get("key") if isinstance(result, dict) else result
        require(isinstance(key, str) and key, "Superset state key missing")

        selected = next_state(stream)
        require(time.monotonic() - started < 3, "selection was not real-time")
        expected_selection = {
            "kind": "cross_filter",
            "chart_id": chart_id,
            "chart_name": "Revenue by region",
            "column": "region",
            "operator": "IN",
            "values": ["Seoul"],
            "source": "superset_cross_filter",
        }
        require(
            selected["source"] == "selection"
            and selected["state"]["revision"] == 1
            and selected["state"]["filters"] == []
            and selected["state"]["chart_selection"] == expected_selection,
            f"typed selection drifted: {selected}",
        )

        update_path = (
            f"/api/v1/dashboard/{dashboard_id}/filter_state/{key}?tab_id=1"
        )
        status, _ = relay_request(
            alpha,
            "PUT",
            update_path,
            selection_body(chart_id, ["Seoul"]),
            csrf,
        )
        require(status == 200, "selection retry failed")
        status, unchanged = request(alpha, "GET", state_path)
        require(
            status == 200 and unchanged["revision"] == 1,
            "selection retry advanced revision",
        )

        unsupported = selection_body(chart_id + 999999, ["Busan"])
        status, _ = relay_request(
            alpha,
            "POST",
            create_path,
            unsupported,
            csrf,
        )
        require(status == 422, "unsupported chart selection was accepted")
        malformed = selection_body(chart_id, ["Busan"])
        malformed_mask = json.loads(malformed["value"])
        malformed_mask[str(chart_id)]["extraFormData"]["filters"][0]["col"] = "product"
        malformed["value"] = json.dumps(malformed_mask)
        status, _ = relay_request(alpha, "POST", create_path, malformed, csrf)
        require(status == 422, "unsupported selection column was accepted")
        status, after_rejection = request(alpha, "GET", state_path)
        require(after_rejection == unchanged, "rejected selection changed state")

        hover = urlencode({
            "events": json.dumps([{
                "event_name": "chart_hover",
                "dashboard_id": dashboard_id,
                "slice_id": chart_id,
                "value": "Busan",
            }])
        }).encode()
        status, _ = raw_request(
            alpha,
            "POST",
            "/superset/log/?explode=events",
            hover,
            {
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": PUBLIC_ORIGIN,
                "Referer": f"{PUBLIC_ORIGIN}/superset/dashboard/{dashboard_id}/",
            },
        )
        require(status == 200, "Superset hover telemetry failed")
        status, after_hover = request(alpha, "GET", state_path)
        require(after_hover == unchanged, "hover changed canonical state")

        second = client("user_alpha", "ws_alpha")
        status, second_session = request(second, "GET", "/api/session")
        status, isolated = request(
            second,
            "GET",
            dashboard_path(second_session, dashboard_id) + "/state",
        )
        require(
            status == 200
            and isolated["revision"] == 0
            and isolated["chart_selection"] is None,
            "selection leaked across sessions",
        )

        chat_path = base + "/chat/turns"
        status, turn = request(
            alpha,
            "POST",
            chat_path,
            {"message": "이 차트 선택을 현재 질문의 근거로 저장해줘"},
        )
        require(
            status == 200
            and turn["analysis_state"]["chart_selection"] == expected_selection,
            f"chat did not capture selection: {status} {turn}",
        )

        try:
            status, source = request(
                alpha,
                "POST",
                "/api/workspaces/ws_alpha/sources/postgresql",
                source_body(f"M3.4 selection {uuid4().hex[:8]}"),
            )
            require(status == 201, f"source create failed: {status} {source}")
            dataset_id = source["dataset"]["dataset_id"]
            dataset_path = f"/api/workspaces/ws_alpha/datasets/{dataset_id}"
            status, _ = request(alpha, "POST", dataset_path + "/profile")
            require(status == 200, "profile failed")
            status, discovery = request(alpha, "GET", dataset_path + "/candidates")
            require(status == 200, "candidate discovery failed")
            selected_candidate = candidate(discovery, "region", "revenue")
            status, _ = request(
                alpha,
                "POST",
                dataset_path + "/workflow-activation",
                {"candidate_id": selected_candidate["candidate_id"]},
            )
            require(status == 200, "workflow activation failed")
            status, run = request(alpha, "POST", base + "/workflow-runs")
            require(
                status == 200
                and run["input"] == {"regions": ["Seoul"]}
                and run["result"]["rows"] == [{
                    "rank": 1,
                    "region": "Seoul",
                    "revenue": "1370.00",
                    "contributing_rows": 4,
                }]
                and run["evidence"]["analysis_state"]["chart_selection"]
                == expected_selection,
                f"workflow did not bind selection: {status} {run}",
            )
        finally:
            if source:
                request(
                    alpha,
                    "DELETE",
                    f"/api/workspaces/ws_alpha/sources/{source['source_id']}",
                )

        started = time.monotonic()
        status, _ = relay_request(
            alpha,
            "PUT",
            update_path,
            selection_body(chart_id, []),
            csrf,
        )
        require(status == 200, "selection clear failed")
        cleared = next_state(stream)
        require(
            time.monotonic() - started < 3
            and cleared["source"] == "selection"
            and cleared["state"]["revision"] == 2
            and cleared["state"]["chart_selection"] is None,
            f"selection clear drifted: {cleared}",
        )
        status, history = request(alpha, "GET", chat_path)
        stored = next(
            item for item in history["turns"] if item["turn_id"] == turn["turn_id"]
        )
        require(
            status == 200
            and stored["analysis_state"]["chart_selection"] == expected_selection
            and stored["state_revision"] == 1,
            "past chat evidence changed after selection clear",
        )

        started = time.monotonic()
        status, _ = relay_request(
            alpha,
            "POST",
            f"/api/v1/chart/data?dashboard_id={dashboard_id}",
            chart_body(
                dashboard_id,
                category_chart_id,
                fixture_dataset_id,
                ["Busan"],
            ),
            csrf,
        )
        require(status == 200, "observed chart query failed")
        observed = next_state(stream)
        require(
            time.monotonic() - started < 3
            and observed["source"] == "selection"
            and observed["state"]["revision"] == 3
            and observed["state"]["chart_selection"]["values"] == ["Busan"],
            f"chart query selection drifted: {observed}",
        )
        status, _ = relay_request(
            alpha,
            "POST",
            f"/api/v1/chart/data?dashboard_id={dashboard_id}",
            chart_body(
                dashboard_id,
                category_chart_id,
                fixture_dataset_id,
                ["Busan"],
            ),
            csrf,
        )
        status, query_retry = request(alpha, "GET", state_path)
        require(
            status == 200 and query_retry["revision"] == 3,
            "identical chart query advanced revision",
        )

    beta = client("user_beta", "ws_beta")
    status, beta_session = request(beta, "GET", "/api/session")
    require(
        status == 200 and beta_session["dashboard"] is None,
        "unassigned workspace gained chart state",
    )
    print("M3.4 typed chart selection, isolation, workflow, and evidence passed")


if __name__ == "__main__":
    main()
