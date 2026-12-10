import os
from pathlib import Path
from uuid import uuid4

import psycopg

from managed_upload import drop_managed_table, import_table, importer_request
from postgres_source import SourceRejected
from validate_m2_2 import require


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


def stage(name):
    job_id = uuid4().hex
    input_path = EXCHANGE / f"{job_id}.input"
    output_path = EXCHANGE / f"{job_id}.csv"
    input_path.write_bytes(FIXTURES[name].read_bytes())
    try:
        parsed = importer_request(input_path.name, output_path.name, "duckdb")
    except Exception:
        input_path.unlink(missing_ok=True)
        output_path.unlink(missing_ok=True)
        raise
    return parsed, input_path, output_path


def reject(name):
    try:
        parsed, input_path, output_path = stage(name)
    except SourceRejected as error:
        require(error.reason == "upload_rejected", f"{name} leaked failure detail")
        return
    input_path.unlink(missing_ok=True)
    output_path.unlink(missing_ok=True)
    raise RuntimeError(f"hostile database was accepted: {name} {parsed}")


def main():
    table_name = f"upload_{uuid4().hex[:16]}"
    table_created = False
    staged = []
    try:
        parsed, input_path, output_path = stage("safe")
        staged.extend((input_path, output_path))
        require(
            parsed == {
                "ok": True,
                "columns": [
                    {"name": "order_id", "type": "bigint"},
                    {"name": "region", "type": "text"},
                    {"name": "revenue", "type": "numeric"},
                    {"name": "ordered_on", "type": "date"},
                    {"name": "active", "type": "boolean"},
                ],
                "row_count": 3,
            },
            f"safe database contract drifted: {parsed}",
        )
        require(b"root:" not in output_path.read_bytes(), "external file leaked")
        import_table(table_name, parsed["columns"], output_path)
        table_created = True
        with psycopg.connect(
            host="managed-db",
            dbname="twinbi_managed",
            user="twinbi_reader",
            password=os.environ["MANAGED_READER_PASSWORD"],
        ) as reader:
            rows = reader.execute(
                f'SELECT order_id, region, revenue::text, ordered_on::text, active '
                f'FROM managed."{table_name}" ORDER BY order_id'
            ).fetchall()
            writable = reader.execute(
                "SELECT has_table_privilege(current_user, %s, 'INSERT')",
                (f"managed.{table_name}",),
            ).fetchone()[0]
        require(
            rows == [
                (1, "Seoul", "125.50", "2026-01-01", True),
                (2, "Busan", "75.25", "2026-01-02", False),
                (3, "Seoul", "25.00", "2026-01-03", True),
            ]
            and writable is False,
            f"managed database copy drifted: {rows}",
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
            reject(name)

        survived, retry_input, retry_output = stage("safe")
        staged.extend((retry_input, retry_output))
        require(survived["row_count"] == 3, "importer did not survive hostile files")

    finally:
        if table_created:
            drop_managed_table("managed", table_name)
        for path in staged:
            path.unlink(missing_ok=True)
        for path in FIXTURES.values():
            path.unlink(missing_ok=True)

    leftovers = [
        path.name
        for path in EXCHANGE.iterdir()
        if path.name.startswith("m2_6_")
        or path.suffix in {".input", ".csv", ".duckdb"}
    ]
    require(not leftovers, f"database quarantine artifacts remain: {leftovers}")
    with psycopg.connect(
        host="managed-db",
        dbname="twinbi_managed",
        user="twinbi",
        password=os.environ["DB_PASSWORD"],
    ) as connection:
        remaining = connection.execute(
            "SELECT count(*) FROM pg_tables "
            "WHERE schemaname = 'managed' AND tablename = %s",
            (table_name,),
        ).fetchone()[0]
    require(remaining == 0, "managed database table survived cleanup")
    print("M2.6 isolated DuckDB worker and hostile corpus passed")


if __name__ == "__main__":
    main()
