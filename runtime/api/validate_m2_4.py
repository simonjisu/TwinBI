from uuid import uuid4

import psycopg

from validate_m2_2 import PASSWORD, client, request, require, source_body


def create_source(opener, name, table):
    status, source = request(
        opener,
        "POST",
        "/api/workspaces/ws_alpha/sources/postgresql",
        source_body(name, table=table),
    )
    require(status == 201, f"{table} source create failed: {status} {source}")
    return source


def main():
    alpha = client("user_alpha", "ws_alpha")
    beta = client("user_beta", "ws_beta")
    suffix = uuid4().hex[:8]
    sources = []
    try:
        sales = create_source(alpha, f"M2.4 sales {suffix}", "sales_facts")
        sources.append(sales)
        large = create_source(alpha, f"M2.4 large {suffix}", "large_facts")
        sources.append(large)

        sales_id = sales["dataset"]["dataset_id"]
        large_id = large["dataset"]["dataset_id"]
        sales_base = f"/api/workspaces/ws_alpha/datasets/{sales_id}"
        large_base = f"/api/workspaces/ws_alpha/datasets/{large_id}"

        status, catalog = request(alpha, "GET", sales_base + "/catalog")
        require(status == 200, f"catalog failed: {status} {catalog}")
        roles = {column["name"]: column["role"] for column in catalog["columns"]}
        require(roles["sale_id"] == "identifier", f"ID role drifted: {roles}")
        require(roles["sale_date"] == "time", f"time role drifted: {roles}")
        require(roles["revenue"] == "measure", f"measure role drifted: {roles}")
        require(catalog["latest_profile"] is None, "profile exists before run")

        status, exact = request(alpha, "POST", sales_base + "/profile")
        require(status == 200, f"exact profile failed: {status} {exact}")
        require(exact["method"] == "exact", f"wrong exact gate: {exact}")
        require(exact["verified_row_count"] == 12, "exact row count drifted")
        require(exact["sample"]["rows"] == 12, "exact rows were not complete")
        require(len(exact["columns"]) <= 20, "column budget exceeded")
        require(exact["profile_contract_version"] == "m2.4-v1", "wrong contract")
        require(exact["profile_fingerprint"].startswith("sha256:"), "no profile hash")
        require(
            exact["profile_fingerprint"] != exact["schema_fingerprint"],
            "schema/profile fingerprints were conflated",
        )

        status, approximate = request(alpha, "POST", large_base + "/profile")
        require(status == 200, f"approx profile failed: {status} {approximate}")
        require(approximate["method"] == "approximate", "large table ran exact")
        require(approximate["verified_row_count"] == 20_000, "large count drifted")
        require(approximate["budget"]["max_columns"] == 20, "column budget drifted")
        require(approximate["budget"]["max_rows"] == 1_000, "row budget drifted")
        require(
            0 < approximate["sample"]["rows"] <= 1_000,
            "sample is empty or exceeds its row cap",
        )
        require(0 < approximate["sample"]["ratio_percent"] <= 1, "sample ratio drifted")
        require(approximate["sample"]["repeatable_seed"] == 2, "sample is unstable")

        status, catalog = request(alpha, "GET", sales_base + "/catalog")
        require(
            status == 200
            and catalog["latest_profile"]["profile_fingerprint"]
            == exact["profile_fingerprint"],
            "latest profile was not persisted",
        )
        status, hidden = request(beta, "GET", sales_base + "/catalog")
        require(status == 404, f"cross-workspace catalog exposed: {status} {hidden}")

        with psycopg.connect(
            host="app-db",
            dbname="twinbi_app",
            user="twinbi",
            password=PASSWORD,
        ) as lock:
            source_id = lock.execute(
                "SELECT source_id FROM source_datasets WHERE dataset_id = %s",
                (sales_id,),
            ).fetchone()[0]
            lock.execute(
                "SELECT pg_advisory_lock(hashtextextended(%s, 0))",
                (str(source_id),),
            )
            status, busy = request(alpha, "POST", sales_base + "/profile")
            require(
                status == 409 and busy == {"detail": "profile_busy"},
                f"source concurrency gate failed: {status} {busy}",
            )
            lock.execute(
                "SELECT pg_advisory_unlock(hashtextextended(%s, 0))",
                (str(source_id),),
            )
    finally:
        for source in reversed(sources):
            status, payload = request(
                alpha,
                "DELETE",
                f"/api/workspaces/ws_alpha/sources/{source['source_id']}",
            )
            require(status == 204, f"M2.4 cleanup failed: {status} {payload}")
    print("M2.4 catalog, exact/approximate profile, and budget validation passed")


if __name__ == "__main__":
    main()
