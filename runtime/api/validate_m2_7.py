import json
import os
from pathlib import Path

import psycopg

from validate_m2_2 import PASSWORD, client, request, require
from validate_m2_5 import delete, upload


EXCHANGE = Path("/exchange")
FIXTURES = {
    name: EXCHANGE / f"m2_6_{name}.duckdb"
    for name in (
        "safe",
        "view",
        "macro",
        "shadow",
        "multi",
        "default",
        "oversized",
        "unsupported",
        "corrupt",
    )
}


def main():
    alpha = client("user_alpha", "ws_alpha")
    sources = []
    table_names = []
    try:
        status, source = upload(
            alpha,
            "orders.duckdb",
            "application/octet-stream",
            FIXTURES["safe"].read_bytes(),
        )
        require(status == 201, f"DuckDB upload failed: {status} {source}")
        sources.append(source)
        table_names.append(source["dataset"]["table"])
        require(source["kind"] == "managed", "DuckDB source is not managed")
        require(source["username"] == "twinbi_reader", "reader role drifted")
        require(PASSWORD not in json.dumps(source), "database secret leaked")

        dataset_id = source["dataset"]["dataset_id"]
        base = f"/api/workspaces/ws_alpha/datasets/{dataset_id}"
        status, catalog = request(alpha, "GET", base + "/catalog")
        require(status == 200, f"DuckDB catalog failed: {status} {catalog}")
        require(
            [column["name"] for column in catalog["columns"]]
            == ["order_id", "region", "revenue", "ordered_on", "active"],
            f"DuckDB schema drifted: {catalog}",
        )
        status, profile = request(alpha, "POST", base + "/profile")
        require(status == 200, f"DuckDB profile failed: {status} {profile}")
        require(
            profile["method"] == "exact" and profile["verified_row_count"] == 3,
            f"DuckDB data drifted: {profile}",
        )

        with psycopg.connect(
            host="managed-db",
            dbname="twinbi_managed",
            user="twinbi_reader",
            password=os.environ["MANAGED_READER_PASSWORD"],
        ) as reader:
            values = reader.execute(
                f'SELECT order_id, region, revenue::text, ordered_on::text, active '
                f'FROM managed."{table_names[0]}" ORDER BY order_id'
            ).fetchall()
            writable = reader.execute(
                "SELECT has_table_privilege(current_user, %s, 'INSERT')",
                (f"managed.{table_names[0]}",),
            ).fetchone()[0]
        require(
            values == [
                (1, "Seoul", "125.50", "2026-01-01", True),
                (2, "Busan", "75.25", "2026-01-02", False),
                (3, "Seoul", "25.00", "2026-01-03", True),
            ]
            and writable is False,
            f"DuckDB managed copy drifted: {values}",
        )

        for name in (
            "view",
            "macro",
            "shadow",
            "multi",
            "default",
            "oversized",
            "unsupported",
            "corrupt",
        ):
            status, rejected = upload(
                alpha,
                f"{name}.duckdb",
                "application/octet-stream",
                FIXTURES[name].read_bytes(),
            )
            if status == 201:
                sources.append(rejected)
                table_names.append(rejected["dataset"]["table"])
            require(
                status == 422 and rejected == {"detail": "upload_rejected"},
                f"hostile DuckDB was accepted: {name} {status} {rejected}",
            )

        status, rejected = upload(
            alpha, "wrong-type.duckdb", "text/csv", FIXTURES["safe"].read_bytes()
        )
        require(
            status == 422 and rejected == {"detail": "unsupported_content_type"},
            f"DuckDB content type was accepted: {status} {rejected}",
        )
        status, rejected = upload(
            alpha,
            "too-large.duckdb",
            "application/octet-stream",
            b"\x00" * 8 + b"DUCK" + b"x" * (10 * 1024 * 1024),
        )
        require(status == 413, f"oversized DuckDB accepted: {status} {rejected}")
    finally:
        for source in reversed(sources):
            delete(alpha, source)
        for path in FIXTURES.values():
            path.unlink(missing_ok=True)

    leftovers = [
        path.name
        for path in EXCHANGE.iterdir()
        if path.name.startswith("m2_6_")
        or path.suffix in {".input", ".csv", ".duckdb"}
    ]
    require(not leftovers, f"DuckDB upload artifacts remain: {leftovers}")
    with psycopg.connect(
        host="managed-db",
        dbname="twinbi_managed",
        user="twinbi",
        password=PASSWORD,
    ) as connection:
        remaining = sum(
            connection.execute(
                "SELECT count(*) FROM pg_tables "
                "WHERE schemaname = 'managed' AND tablename = %s",
                (table_name,),
            ).fetchone()[0]
            for table_name in table_names
        )
    require(remaining == 0, "managed DuckDB table survived source deletion")
    print("M2.7 single-table DuckDB public managed upload passed")


if __name__ == "__main__":
    main()
