import base64
import csv
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
from threading import Timer

import duckdb


EXCHANGE = Path("/exchange")
SOCKET_PATH = EXCHANGE / "importer.sock"
JOB_FILE = re.compile(r"^[0-9a-f]{32}\.(input|csv)$")
MAX_ROWS = 100_000
MAX_COLUMNS = 100
MAX_OUTPUT_BYTES = 20 * 1024 * 1024
MAX_REQUEST_BYTES = 4 * 1024
MAX_RESPONSE_BYTES = 64 * 1024
JOB_TIMEOUT_SECONDS = 12
DATABASE_CONFIG = {
    "allow_community_extensions": "false",
    "allow_persistent_secrets": "false",
    "allow_unredacted_secrets": "false",
    "autoload_known_extensions": "false",
    "autoinstall_known_extensions": "false",
    "memory_limit": "128MB",
    "threads": "1",
}


def fail(reason):
    raise ValueError(reason)


def safe_path(name, suffix):
    if not isinstance(name, str) or not JOB_FILE.fullmatch(name):
        fail("invalid_job_path")
    path = EXCHANGE / name
    if path.suffix != suffix or path.is_symlink():
        fail("invalid_job_path")
    return path


def column_name(value, position, used):
    name = re.sub(r"[^a-z0-9_]+", "_", value.strip().lower()).strip("_")
    name = (name or f"column_{position}")[:55]
    candidate, suffix = name, 2
    while candidate in used:
        candidate = f"{name[:50]}_{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


def postgres_type(value):
    kind = str(value).upper()
    if "INT" in kind:
        return "bigint"
    if any(marker in kind for marker in ("DECIMAL", "DOUBLE", "FLOAT", "REAL")):
        return "numeric"
    if kind == "BOOLEAN":
        return "boolean"
    if kind == "DATE":
        return "date"
    if "TIMESTAMP" in kind:
        return "timestamp"
    return "text"


def database_postgres_type(value):
    kind = str(value).upper()
    if kind in {"TINYINT", "SMALLINT", "INTEGER", "BIGINT"}:
        return "bigint"
    if kind.startswith("DECIMAL(") or kind in {"DOUBLE", "FLOAT", "REAL"}:
        return "numeric"
    if kind == "VARCHAR":
        return "text"
    if kind in {"BOOLEAN", "DATE"}:
        return kind.lower()
    if kind.startswith("TIMESTAMP"):
        return "timestamp"
    fail("unsupported_database_type")


def columns_for(names, types, strict=False):
    if not 1 <= len(names) <= MAX_COLUMNS:
        fail("column_limit")
    used = set()
    mapper = database_postgres_type if strict else postgres_type
    return [
        {"name": column_name(name, position, used), "type": mapper(data_type)}
        for position, (name, data_type) in enumerate(
            zip(names, types, strict=True), start=1
        )
    ]


def configure_tabular(connection, source, output):
    connection.execute("SET threads = 1")
    connection.execute("SET memory_limit = '128MB'")
    connection.execute("SET allow_community_extensions = false")
    connection.execute("SET allow_persistent_secrets = false")
    connection.execute("SET allow_unredacted_secrets = false")
    connection.execute("SET autoinstall_known_extensions = false")
    connection.execute("SET autoload_known_extensions = false")
    connection.execute(f"SET allowed_paths = ['{source}', '{output}']")
    connection.execute("SET enable_external_access = false")
    connection.execute("SET lock_configuration = true")


def parse_tabular(source, output, file_format):
    connection = duckdb.connect()
    timer = Timer(10, connection.interrupt)
    timer.start()
    try:
        configure_tabular(connection, source, output)
        relation = (
            connection.read_csv(str(source), header=True, sample_size=-1)
            if file_format == "csv"
            else connection.read_parquet(str(source))
        )
        columns = columns_for(relation.columns, relation.types)
        row_count = relation.aggregate("count(*)").fetchone()[0]
        if not 1 <= row_count <= MAX_ROWS:
            fail("row_limit")
        relation.write_csv(str(output), header=False)
        if output.stat().st_size > MAX_OUTPUT_BYTES:
            fail("expanded_file_limit")
        return {"ok": True, "columns": columns, "row_count": row_count}
    finally:
        timer.cancel()
        connection.close()


def quote_identifier(value):
    return '"' + value.replace('"', '""') + '"'


def quote_literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def open_database(source):
    wal_path = Path(str(source) + ".wal")
    if wal_path.exists():
        fail("database_wal_not_allowed")
    connection = duckdb.connect(config=DATABASE_CONFIG)
    paths = ", ".join((quote_literal(source), quote_literal(wal_path)))
    try:
        connection.execute(f"SET allowed_paths = [{paths}]")
        connection.execute("SET enable_external_access = false")
        connection.execute(
            f"ATTACH {quote_literal(source)} AS uploaded (READ_ONLY)"
        )
        connection.execute("SET lock_configuration = true")
        return connection
    except Exception:
        connection.close()
        raise


def database_relation(connection):
    executable_objects = connection.execute(
        """
        SELECT
          (SELECT count(*) FROM duckdb_views()
           WHERE database_name = ? AND NOT internal),
          (SELECT count(*) FROM duckdb_functions()
           WHERE database_name = ? AND NOT internal
             AND function_type IN ('macro', 'table_macro'))
        """,
        ("uploaded", "uploaded"),
    ).fetchone()
    if executable_objects != (0, 0):
        fail("executable_catalog_object")

    tables = connection.execute(
        """
        SELECT schema_name, table_name
        FROM duckdb_tables()
        WHERE database_name = ? AND NOT internal AND NOT temporary
        ORDER BY schema_name, table_name
        """,
        ("uploaded",),
    ).fetchall()
    if len(tables) != 1:
        fail("base_table_count")
    schema_name, table_name = tables[0]
    defaults = connection.execute(
        """
        SELECT count(*)
        FROM duckdb_columns()
        WHERE database_name = ? AND schema_name = ? AND table_name = ?
          AND column_default IS NOT NULL
        """,
        ("uploaded", schema_name, table_name),
    ).fetchone()[0]
    if defaults:
        fail("computed_or_default_column")
    qualified = ".".join((
        quote_identifier("uploaded"),
        quote_identifier(schema_name),
        quote_identifier(table_name),
    ))
    return connection.sql(f"SELECT * FROM {qualified}")


def write_database_csv(relation, output):
    columns = columns_for(relation.columns, relation.types, strict=True)
    row_count = 0
    with output.open("w", encoding="utf-8", newline="") as target:
        writer = csv.writer(target, lineterminator="\n")
        cursor = relation.execute()
        while rows := cursor.fetchmany(1_000):
            row_count += len(rows)
            if row_count > MAX_ROWS:
                fail("row_limit")
            writer.writerows(rows)
            target.flush()
            if output.stat().st_size > MAX_OUTPUT_BYTES:
                fail("expanded_file_limit")
    if row_count < 1:
        fail("row_limit")
    return {"ok": True, "columns": columns, "row_count": row_count}


def parse_database(source, output):
    connection = open_database(source)
    timer = Timer(10, connection.interrupt)
    timer.start()
    try:
        return write_database_csv(database_relation(connection), output)
    finally:
        timer.cancel()
        connection.close()


def parse_job(message):
    if set(message) != {"input", "output", "format"}:
        fail("invalid_request")
    source = safe_path(message["input"], ".input")
    output = safe_path(message["output"], ".csv")
    file_format = message["format"]
    if file_format not in {"csv", "parquet", "duckdb"} or not source.is_file():
        fail("invalid_request")

    try:
        if file_format == "duckdb":
            return parse_database(source, output)
        return parse_tabular(source, output, file_format)
    except (duckdb.Error, UnicodeError, OSError, ValueError):
        output.unlink(missing_ok=True)
        fail("parse_failed")


def run_process(command, timeout=JOB_TIMEOUT_SECONDS):
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        env={"PATH": os.environ.get("PATH", ""), "PYTHONUNBUFFERED": "1"},
    )
    try:
        stdout, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        fail("job_timeout")
    if process.returncode or len(stdout) > MAX_RESPONSE_BYTES:
        fail("job_failed")
    try:
        response = json.loads(stdout)
    except (UnicodeDecodeError, ValueError):
        fail("job_failed")
    if not isinstance(response, dict) or set(response) - {
        "ok", "columns", "row_count", "reason"
    }:
        fail("job_failed")
    return response


def isolated_job(message):
    encoded = base64.urlsafe_b64encode(
        json.dumps(message, separators=(",", ":")).encode()
    ).decode()
    return run_process([sys.executable, str(Path(__file__).resolve()), "job", encoded])


def handle(connection):
    raw = bytearray()
    while b"\n" not in raw:
        chunk = connection.recv(1024)
        if not chunk:
            return
        raw.extend(chunk)
        if len(raw) > MAX_REQUEST_BYTES:
            fail("request_too_large")
    message = json.loads(bytes(raw).split(b"\n", 1)[0])
    if not isinstance(message, dict):
        fail("invalid_request")
    response = isolated_job(message)
    connection.sendall(json.dumps(response, separators=(",", ":")).encode() + b"\n")


def serve():
    SOCKET_PATH.unlink(missing_ok=True)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(SOCKET_PATH))
    os.chmod(SOCKET_PATH, 0o660)
    server.listen(8)
    while True:
        connection, _ = server.accept()
        with connection:
            try:
                handle(connection)
            except (ValueError, json.JSONDecodeError, OSError):
                try:
                    connection.sendall(b'{"ok":false,"reason":"upload_rejected"}\n')
                except OSError:
                    pass


def child(encoded):
    try:
        raw = base64.b64decode(encoded.encode(), altchars=b"-_", validate=True)
        message = json.loads(raw)
        if not isinstance(message, dict):
            fail("invalid_request")
        response = parse_job(message)
    except (ValueError, json.JSONDecodeError, UnicodeError, OSError):
        response = {"ok": False, "reason": "upload_rejected"}
    print(json.dumps(response, separators=(",", ":")))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "job":
        child(sys.argv[2])
    elif len(sys.argv) == 1:
        serve()
    else:
        raise SystemExit(2)
