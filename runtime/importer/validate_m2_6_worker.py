from pathlib import Path
import sys

import duckdb

from importer import open_database, run_process


EXCHANGE = Path("/exchange")
FIXTURES = {
    "safe": EXCHANGE / "m2_6_safe.duckdb",
    "view": EXCHANGE / "m2_6_view.duckdb",
    "macro": EXCHANGE / "m2_6_macro.duckdb",
    "shadow": EXCHANGE / "m2_6_shadow.duckdb",
    "multi": EXCHANGE / "m2_6_multi.duckdb",
    "default": EXCHANGE / "m2_6_default.duckdb",
    "oversized": EXCHANGE / "m2_6_oversized.duckdb",
    "unsupported": EXCHANGE / "m2_6_unsupported.duckdb",
    "corrupt": EXCHANGE / "m2_6_corrupt.duckdb",
}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def database(name, statements):
    path = FIXTURES[name]
    path.unlink(missing_ok=True)
    connection = duckdb.connect(str(path))
    try:
        for statement in statements:
            connection.execute(statement)
    finally:
        connection.close()


def expect_process_failure(command, timeout, reason):
    try:
        run_process(command, timeout=timeout)
    except ValueError:
        return
    raise RuntimeError(reason)


def main():
    for path in FIXTURES.values():
        path.unlink(missing_ok=True)
    database("safe", [
        """
        CREATE TABLE orders (
            order_id INTEGER,
            region VARCHAR,
            revenue DECIMAL(10, 2),
            ordered_on DATE,
            active BOOLEAN
        )
        """,
        """
        INSERT INTO orders VALUES
          (1, 'Seoul', 125.50, DATE '2026-01-01', true),
          (2, 'Busan', 75.25, DATE '2026-01-02', false),
          (3, 'Seoul', 25.00, DATE '2026-01-03', true)
        """,
    ])
    database("view", [
        "CREATE TABLE orders AS SELECT 1 AS order_id",
        "CREATE VIEW leaked AS SELECT * FROM read_text('/etc/passwd')",
    ])
    database("macro", [
        "CREATE TABLE orders AS SELECT 1 AS order_id",
        "CREATE MACRO leaked() AS TABLE "
        "(SELECT * FROM read_text('/etc/passwd'))",
    ])
    database("shadow", [
        "CREATE TABLE orders AS SELECT 1 AS order_id",
        "CREATE MACRO duckdb_tables() AS TABLE "
        "(SELECT 'fake' AS table_name)",
        "CREATE MACRO duckdb_functions() AS TABLE "
        "(SELECT 'fake' AS function_name)",
        "CREATE MACRO duckdb_views() AS TABLE "
        "(SELECT 'fake' AS view_name)",
    ])
    database("multi", [
        "CREATE TABLE orders AS SELECT 1 AS order_id",
        "CREATE TABLE customers AS SELECT 1 AS customer_id",
    ])
    database("default", [
        "CREATE TABLE orders (order_id INTEGER DEFAULT 1)",
        "INSERT INTO orders DEFAULT VALUES",
    ])
    database("oversized", [
        "CREATE TABLE orders AS SELECT range AS order_id FROM range(100001)",
    ])
    database("unsupported", [
        "CREATE TABLE orders (payload BLOB)",
        "INSERT INTO orders VALUES ('unsafe'::BLOB)",
    ])
    FIXTURES["corrupt"].write_bytes(b"\x00" * 8 + b"DUCKcorrupt")

    connection = open_database(FIXTURES["safe"])
    try:
        settings = dict(connection.execute(
            """
            SELECT name, value FROM duckdb_settings()
            WHERE name IN (
              'allow_community_extensions', 'allow_persistent_secrets',
              'allow_unredacted_secrets', 'autoload_known_extensions',
              'autoinstall_known_extensions', 'enable_external_access',
              'lock_configuration', 'threads'
            )
            """
        ).fetchall())
        require(
            settings == {
                "allow_community_extensions": "false",
                "allow_persistent_secrets": "false",
                "allow_unredacted_secrets": "false",
                "autoload_known_extensions": "false",
                "autoinstall_known_extensions": "false",
                "enable_external_access": "false",
                "lock_configuration": "true",
                "threads": "1",
            },
            f"database security settings drifted: {settings}",
        )
        probes = (
            "SELECT * FROM read_text('/etc/passwd')",
            f"ATTACH '{FIXTURES['multi']}' AS attached",
            "INSTALL httpfs",
            "LOAD httpfs",
            "COPY uploaded.main.orders TO '/exchange/m2_6_leak.csv'",
            "SET enable_external_access = true",
        )
        for statement in probes:
            try:
                connection.execute(statement)
            except duckdb.Error:
                continue
            raise RuntimeError(f"database sandbox allowed: {statement}")
    finally:
        connection.close()
    require(
        not (EXCHANGE / "m2_6_leak.csv").exists(),
        "database sandbox wrote an external file",
    )

    expect_process_failure(
        [sys.executable, "-c", "import os; os.abort()"],
        2,
        "crashed parser child was accepted",
    )
    expect_process_failure(
        [sys.executable, "-c", "import time; time.sleep(2)"],
        0.05,
        "timed-out parser child was accepted",
    )
    print("M2.6 worker sandbox, external-access, crash, and timeout probes passed")


if __name__ == "__main__":
    main()
