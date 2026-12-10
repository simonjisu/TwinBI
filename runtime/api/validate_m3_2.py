import json
from uuid import uuid4

import psycopg

from validate_m2_2 import PASSWORD, client, request, require, source_body


EXPECTED_ROWS = [
    {"rank": 1, "region": "Seoul", "revenue": "1370.00", "contributing_rows": 4},
    {"rank": 2, "region": "Incheon", "revenue": "1310.00", "contributing_rows": 3},
    {"rank": 3, "region": "Busan", "revenue": "940.00", "contributing_rows": 3},
    {"rank": 4, "region": "", "revenue": "120.00", "contributing_rows": 1},
    {"rank": 5, "region": None, "revenue": "90.00", "contributing_rows": 1},
]


def candidate(discovery, dimension, measure):
    for item in discovery["candidates"]:
        columns = {column["slot"]: column["name"] for column in item["required_columns"]}
        if columns == {"dimension": dimension, "measure": measure}:
            return item
    raise RuntimeError(f"candidate missing: {dimension}/{measure}")


def source_hash():
    with psycopg.connect(
        host="fixture-db",
        dbname="mini_erp_v1",
        user="source_safe",
        password=PASSWORD,
    ) as connection:
        return connection.execute(
            """
            SELECT md5(string_agg(row_to_json(item)::text, '' ORDER BY sale_id))
            FROM public.sales_facts AS item
            """
        ).fetchone()[0]


def set_state(session, filters, revision):
    with psycopg.connect(
        host="app-db",
        dbname="twinbi_app",
        user="twinbi",
        password=PASSWORD,
    ) as connection:
        connection.execute(
            """
            UPDATE analysis_states
            SET filters = %s::jsonb, revision = %s, observed_at = now()
            WHERE session_id = %s AND superset_dashboard_id = %s
            """,
            (
                json.dumps(filters),
                revision,
                session["session_id"],
                session["dashboard"]["superset_dashboard_id"],
            ),
        )


def region_filter(value):
    return [
        {
            "scope": "native",
            "native_filter_id": "NATIVE_FILTER-region",
            "column": "region",
            "operator": "IN",
            "values": [value],
        }
    ]


def main():
    alpha = client("user_alpha", "ws_alpha")
    beta = client("user_beta", "ws_beta")
    status, session = request(alpha, "GET", "/api/session")
    require(status == 200 and session["dashboard"], "alpha dashboard missing")
    dashboard_id = session["dashboard"]["superset_dashboard_id"]
    run_path = (
        f"/api/workspaces/ws_alpha/sessions/{session['session_id']}"
        f"/dashboards/{dashboard_id}/workflow-runs"
    )
    source = None
    status, missing = request(alpha, "POST", run_path)
    require(
        status == 409 and missing == {"detail": "workflow_not_activated"},
        f"inactive workflow ran: {status} {missing}",
    )
    try:
        suffix = uuid4().hex[:8]
        status, source = request(
            alpha,
            "POST",
            "/api/workspaces/ws_alpha/sources/postgresql",
            source_body(f"M3.2 workflow {suffix}"),
        )
        require(status == 201, f"source create failed: {status} {source}")
        source_id = source["source_id"]
        dataset_id = source["dataset"]["dataset_id"]
        dataset_path = f"/api/workspaces/ws_alpha/datasets/{dataset_id}"
        status, profile = request(alpha, "POST", dataset_path + "/profile")
        require(status == 200 and profile["method"] == "exact", "profile failed")
        status, discovery = request(alpha, "GET", dataset_path + "/candidates")
        require(status == 200, f"candidate discovery failed: {status} {discovery}")
        selected = candidate(discovery, "region", "revenue")
        unsupported = candidate(discovery, "company", "revenue")

        status, rejected = request(
            alpha,
            "POST",
            dataset_path + "/workflow-activation",
            {"candidate_id": unsupported["candidate_id"]},
        )
        require(
            status == 422
            and rejected == {"detail": "workflow_candidate_not_supported"},
            f"second workflow activated: {status} {rejected}",
        )
        status, activation = request(
            alpha,
            "POST",
            dataset_path + "/workflow-activation",
            {"candidate_id": selected["candidate_id"]},
        )
        require(status == 200 and activation["active"] is True, "activation failed")
        require(
            activation["dimension_column"] == "region"
            and activation["measure_column"] == "revenue",
            f"wrong workflow activated: {activation}",
        )
        require(
            activation["schema_fingerprint"] == discovery["schema_fingerprint"]
            and activation["role_mapping_fingerprint"]
            == discovery["role_mapping_fingerprint"],
            "activation did not pin the catalog snapshot",
        )

        status, active = request(
            alpha,
            "GET",
            "/api/workspaces/ws_alpha/workflow-activation",
        )
        require(status == 200 and active["activation"] == activation, "activation lost")
        status, hidden = request(
            beta,
            "GET",
            "/api/workspaces/ws_alpha/workflow-activation",
        )
        require(status == 404, f"activation crossed workspace: {status} {hidden}")

        before_hash = source_hash()
        status, run = request(alpha, "POST", run_path)
        require(status == 200, f"workflow run failed: {status} {run}")
        require(
            run["result"] == {
                "workflow": "region_revenue_ranking",
                "rows": EXPECTED_ROWS,
            },
            f"independent oracle mismatch: {run['result']}",
        )
        require(run["input"] == {"regions": []}, "unexpected default input")
        evidence = run["evidence"]
        require(evidence["workflow_contract_version"] == "m3.2-v1", "contract drifted")
        require(evidence["principal"] == "source_safe", "principal drifted")
        require(evidence["row_set_equivalent"] is True, "scope equivalence missing")
        require(
            evidence["query"]["read_only"] is True
            and evidence["query"]["explained"] is True
            and evidence["query"]["values_bound"] is False,
            f"query evidence drifted: {evidence['query']}",
        )
        require(
            evidence["query"]["budget"] == {
                "max_relation_bytes": 104857600,
                "query_timeout_ms": 5000,
                "temporary_max_bytes": 33554432,
                "max_result_rows": 500,
                "max_result_bytes": 1048576,
                "source_concurrency": 1,
            },
            "workflow budget drifted",
        )
        initial_state = evidence["analysis_state"]
        require(initial_state["revision"] == 0, "initial state revision drifted")

        status, stored = request(alpha, "GET", run_path)
        require(
            status == 200
            and stored["runs"][0]["run_id"] == run["run_id"]
            and stored["runs"][0]["evidence"]["analysis_state"] == initial_state,
            "workflow evidence was not persisted",
        )

        set_state(session, region_filter("Seoul"), 1)
        status, filtered = request(alpha, "POST", run_path)
        require(status == 200, f"filtered run failed: {status} {filtered}")
        require(
            filtered["input"] == {"regions": ["Seoul"]}
            and filtered["result"]["rows"] == [EXPECTED_ROWS[0]]
            and filtered["evidence"]["query"]["values_bound"] is True,
            f"bound region filter failed: {filtered}",
        )
        status, stored = request(alpha, "GET", run_path)
        require(
            stored["runs"][1]["evidence"]["analysis_state"] == initial_state,
            "past run evidence changed after BI state update",
        )

        set_state(session, region_filter("Seoul') OR TRUE --"), 2)
        status, injection = request(alpha, "POST", run_path)
        require(
            status == 200
            and injection["result"]["rows"] == []
            and injection["evidence"]["query"]["values_bound"] is True,
            f"filter value was not bound: {status} {injection}",
        )
        status, body_rejected = request(
            alpha,
            "POST",
            run_path,
            {"sql": "DELETE FROM public.sales_facts"},
        )
        require(
            status == 422
            and body_rejected == {"detail": "workflow run does not accept input"},
            f"arbitrary run input exists: {status} {body_rejected}",
        )

        with psycopg.connect(
            host="app-db",
            dbname="twinbi_app",
            user="twinbi",
            password=PASSWORD,
        ) as database:
            database.execute(
                "UPDATE source_datasets SET relation_bytes = 104857601 "
                "WHERE dataset_id = %s",
                (dataset_id,),
            )
        status, oversized = request(alpha, "POST", run_path)
        require(
            status == 422 and oversized == {"detail": "relation_budget_exceeded"},
            f"relation budget bypassed: {status} {oversized}",
        )
        with psycopg.connect(
            host="app-db",
            dbname="twinbi_app",
            user="twinbi",
            password=PASSWORD,
        ) as database:
            database.execute(
                "UPDATE source_datasets SET relation_bytes = %s WHERE dataset_id = %s",
                (source["dataset"]["relation_bytes"], dataset_id),
            )

        with psycopg.connect(
            host="app-db",
            dbname="twinbi_app",
            user="twinbi",
            password=PASSWORD,
        ) as lock:
            lock.execute(
                "SELECT pg_advisory_lock(hashtextextended(%s, 0))",
                (source_id,),
            )
            status, busy = request(alpha, "POST", run_path)
            require(
                status == 409 and busy == {"detail": "workflow_busy"},
                f"workflow source lock failed: {status} {busy}",
            )
            lock.execute(
                "SELECT pg_advisory_unlock(hashtextextended(%s, 0))",
                (source_id,),
            )

        try:
            with psycopg.connect(
                host="fixture-db",
                dbname="mini_erp_v1",
                user="source_safe",
                password=PASSWORD,
            ) as read_only:
                read_only.execute("DELETE FROM public.sales_facts")
        except psycopg.errors.InsufficientPrivilege:
            pass
        else:
            raise RuntimeError("source role accepted DML")
        require(source_hash() == before_hash, "source content changed during workflow")
    finally:
        if source is not None:
            status, payload = request(
                alpha,
                "DELETE",
                f"/api/workspaces/ws_alpha/sources/{source['source_id']}",
            )
            require(status == 204, f"M3.2 cleanup failed: {status} {payload}")
    print("M3.2 activation, bounded workflow, oracle, and state evidence passed")


if __name__ == "__main__":
    main()
