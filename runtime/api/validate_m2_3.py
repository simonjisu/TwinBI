from uuid import uuid4

from validate_m2_2 import client, request, require, source_body


def main():
    alpha = client("user_alpha", "ws_alpha")
    beta = client("user_beta", "ws_beta")
    status, created = request(
        alpha,
        "POST",
        "/api/workspaces/ws_alpha/sources/postgresql",
        source_body("M2.3 scoped fixture"),
    )
    require(status == 201, f"M2.3 source create failed: {status} {created}")
    source_id = created["source_id"]
    dataset_id = created["dataset"]["dataset_id"]
    path = f"/api/workspaces/ws_alpha/datasets/{dataset_id}/probe"
    try:
        status, probe = request(alpha, "GET", path)
        require(status == 200, f"scoped probe failed: {status} {probe}")
        require(probe["row_count"] == 12, f"wrong row set: {probe}")
        require(probe["principal"] == "source_safe", "query principal drifted")
        require(
            probe["evidence"]["row_set_equivalent"] is True,
            "Superset/direct row set differs",
        )
        require(
            probe["evidence"]["superset_user"] == "user_alpha",
            "wrong Superset principal",
        )

        status, hidden = request(beta, "GET", path)
        require(status == 404, f"cross-workspace IDOR exposed: {status} {hidden}")
        status, missing = request(
            alpha,
            "GET",
            f"/api/workspaces/ws_alpha/datasets/{uuid4()}/probe",
        )
        require(
            status == 404 and missing == {"detail": "dataset_not_found"},
            f"unknown dataset contract drifted: {status} {missing}",
        )
        status, mutation = request(alpha, "POST", path, {"sql": "DELETE FROM x"})
        require(status == 405, f"arbitrary query surface exists: {status} {mutation}")
    finally:
        status, payload = request(
            alpha,
            "DELETE",
            f"/api/workspaces/ws_alpha/sources/{source_id}",
        )
        require(status == 204, f"M2.3 cleanup failed: {status} {payload}")
    print("M2.3 scoped query principal and IDOR validation passed")


if __name__ == "__main__":
    main()
