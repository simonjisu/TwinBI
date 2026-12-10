from uuid import uuid4

import psycopg

from validate_m2_2 import PASSWORD, client, request, require, source_body
from workflow_candidates import build_candidates, candidate_role


def find_candidate(discovery, dimension, measure):
    for candidate in discovery["candidates"]:
        required = {item["slot"]: item["name"] for item in candidate["required_columns"]}
        if required == {"dimension": dimension, "measure": measure}:
            return candidate
    raise RuntimeError(f"candidate missing: {dimension}/{measure}")


def find_column(discovery, name):
    return next(column for column in discovery["columns"] if column["name"] == name)


def pure_contract_checks():
    require(
        candidate_role({"name": "event_at", "type": "timestamp"}) == "time",
        "time role is not deterministic",
    )
    require(
        candidate_role({"name": "account_id", "type": "bigint"}) == "identifier",
        "identifier role is not deterministic",
    )
    require(
        candidate_role({"name": "amount", "type": "numeric"}) == "measure",
        "measure role is not deterministic",
    )
    require(
        candidate_role({"name": "segment", "type": "text"}) == "dimension",
        "dimension role is not deterministic",
    )
    dataset = {
        "dataset_id": uuid4(),
        "schema_fingerprint": "sha256:fixture",
        "columns": [{"name": "amount", "type": "numeric", "position": 1}],
    }
    candidates, rejections = build_candidates(dataset, None)
    require(candidates == [], "candidate exists without a dimension")
    require(
        [item["reason_code"] for item in rejections] == ["dimension_column_required"],
        f"missing-role reason drifted: {rejections}",
    )


def main():
    pure_contract_checks()
    alpha = client("user_alpha", "ws_alpha")
    beta = client("user_beta", "ws_beta")
    suffix = uuid4().hex[:8]
    status, source = request(
        alpha,
        "POST",
        "/api/workspaces/ws_alpha/sources/postgresql",
        source_body(f"M3.1 candidates {suffix}"),
    )
    require(status == 201, f"source create failed: {status} {source}")
    source_id = source["source_id"]
    dataset_id = source["dataset"]["dataset_id"]
    path = f"/api/workspaces/ws_alpha/datasets/{dataset_id}/candidates"
    profile_path = f"/api/workspaces/ws_alpha/datasets/{dataset_id}/profile"
    try:
        status, unprofiled = request(alpha, "GET", path)
        require(status == 200, f"unprofiled discovery failed: {status} {unprofiled}")
        require(
            unprofiled["candidates"]
            and all(
                candidate["reason_codes"] == ["profile_required"]
                for candidate in unprofiled["candidates"]
            ),
            "unprofiled candidates were not default-denied",
        )
        require(
            all(not column["model_egress"]["allowed"] for column in unprofiled["columns"]),
            "model egress was not default-denied",
        )
        sale_id = find_column(unprofiled, "sale_id")
        require(
            sale_id["model_egress"]["classification"] == "identifier"
            and sale_id["model_egress"]["reason_code"] == "model_egress_restricted",
            f"identifier egress classification drifted: {sale_id}",
        )

        status, profile = request(alpha, "POST", profile_path)
        require(status == 200 and profile["method"] == "exact", "profile failed")
        status, discovery = request(alpha, "GET", path)
        require(status == 200, f"discovery failed: {status} {discovery}")
        require(discovery["candidate_contract_version"] == "m3.1-v1", "contract drifted")
        require(discovery["summary"]["eligible"] > 0, "no workflow was discovered")
        ranking = find_candidate(discovery, "region", "revenue")
        require(
            ranking["status"] == "eligible" and ranking["reason_codes"] == ["eligible"],
            f"fixture ranking was rejected: {ranking}",
        )
        constant = find_candidate(discovery, "currency", "revenue")
        require(
            constant["status"] == "rejected"
            and "dimension_constant" in constant["reason_codes"],
            f"constant dimension was eligible: {constant}",
        )
        evidence = discovery["data_plane_evidence"]
        require(evidence["principal"] == "source_safe", "query principal drifted")
        require(evidence["row_count"] == 12, "scoped row set drifted")
        require(evidence["row_set_equivalent"] is True, "Superset scope was bypassed")
        require(
            evidence["query_shape"] == "read_only_explain_grouped_measure_ranking",
            "candidate query shape drifted",
        )
        require(
            evidence["budget"] == {
                "max_relation_bytes": 104857600,
                "query_timeout_ms": 5000,
                "max_result_rows": 500,
                "max_result_bytes": 1048576,
                "source_concurrency": 1,
            },
            f"candidate budget drifted: {evidence['budget']}",
        )

        status, repeated = request(alpha, "GET", path)
        require(
            [item["candidate_id"] for item in repeated["candidates"]]
            == [item["candidate_id"] for item in discovery["candidates"]],
            "candidate identities are not deterministic",
        )
        require(
            repeated["role_mapping_fingerprint"] == discovery["role_mapping_fingerprint"],
            "role mapping fingerprint drifted",
        )

        with psycopg.connect(
            host="app-db",
            dbname="twinbi_app",
            user="twinbi",
            password=PASSWORD,
        ) as database:
            database.execute(
                """
                UPDATE source_datasets
                SET relation_bytes = 104857601
                WHERE dataset_id = %s
                """,
                (dataset_id,),
            )
        status, oversized = request(alpha, "GET", path)
        require(
            status == 200
            and all(
                "relation_budget_exceeded" in item["reason_codes"]
                for item in oversized["candidates"]
            ),
            "100 MiB relation gate did not reject every candidate",
        )
        with psycopg.connect(
            host="app-db",
            dbname="twinbi_app",
            user="twinbi",
            password=PASSWORD,
        ) as database:
            database.execute(
                """
                UPDATE source_datasets
                SET relation_bytes = %s
                WHERE dataset_id = %s
                """,
                (source["dataset"]["relation_bytes"], dataset_id),
            )
            database.execute(
                """
                INSERT INTO dataset_model_egress_columns (
                    dataset_id, column_name, administrator_allowed
                ) VALUES (%s, 'revenue', true), (%s, 'sale_id', true)
                """,
                (dataset_id, dataset_id),
            )
        status, allowlisted = request(alpha, "GET", path)
        require(status == 200, "allowlisted discovery failed")
        require(
            find_column(allowlisted, "revenue")["model_egress"]["allowed"] is True,
            "administrator allowlist was ignored",
        )
        require(
            find_column(allowlisted, "sale_id")["model_egress"]["allowed"] is False,
            "administrator allowlist overrode identifier restriction",
        )

        status, hidden = request(beta, "GET", path)
        require(status == 404, f"cross-workspace candidates exposed: {status} {hidden}")
        status, mutation = request(alpha, "POST", path, {"sql": "SELECT * FROM secret"})
        require(status == 405, f"candidate SQL surface exists: {status} {mutation}")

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
            status, busy = request(alpha, "GET", path)
            require(
                status == 409 and busy == {"detail": "candidate_busy"},
                f"shared source lock failed: {status} {busy}",
            )
            lock.execute(
                "SELECT pg_advisory_unlock(hashtextextended(%s, 0))",
                (source_id,),
            )
    finally:
        status, payload = request(
            alpha,
            "DELETE",
            f"/api/workspaces/ws_alpha/sources/{source_id}",
        )
        require(status == 204, f"M3.1 cleanup failed: {status} {payload}")
    print("M3.1 deterministic roles, workflow candidates, and egress policy passed")


if __name__ == "__main__":
    main()
