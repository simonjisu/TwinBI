import json
import os
import re
import socket
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import sql

from postgres_source import SourceRejected


EXCHANGE = Path("/exchange")
IMPORTER_SOCKET = EXCHANGE / "importer.sock"
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_IMPORT_RESPONSE = 64 * 1024
ALLOWED_CONTENT_TYPES = {
    "application/octet-stream",
    "application/vnd.apache.parquet",
    "text/csv",
}


def validate_upload(filename, content_type, raw):
    if not filename or Path(filename).name != filename or len(filename) > 120:
        raise SourceRejected("invalid_filename")
    suffix = Path(filename).suffix.lower()
    if suffix not in {".csv", ".parquet", ".duckdb"}:
        raise SourceRejected("unsupported_file_type")
    if content_type not in ALLOWED_CONTENT_TYPES:
        raise SourceRejected("unsupported_content_type")
    if not raw:
        raise SourceRejected("empty_upload")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise SourceRejected("upload_too_large")
    if suffix == ".duckdb":
        if content_type != "application/octet-stream":
            raise SourceRejected("unsupported_content_type")
        if len(raw) < 12 or raw[8:12] != b"DUCK":
            raise SourceRejected("upload_rejected")
    elif suffix == ".parquet":
        if len(raw) < 8 or raw[:4] != b"PAR1" or raw[-4:] != b"PAR1":
            raise SourceRejected("invalid_parquet_signature")
    else:
        if b"\x00" in raw:
            raise SourceRejected("invalid_csv_signature")
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError:
            raise SourceRejected("invalid_csv_encoding") from None
    return suffix[1:]


def importer_request(input_name, output_name, file_format):
    message = json.dumps(
        {"input": input_name, "output": output_name, "format": file_format},
        separators=(",", ":"),
    ).encode() + b"\n"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(15)
            connection.connect(str(IMPORTER_SOCKET))
            connection.sendall(message)
            raw = bytearray()
            while b"\n" not in raw:
                chunk = connection.recv(4096)
                if not chunk:
                    break
                raw.extend(chunk)
                if len(raw) > MAX_IMPORT_RESPONSE:
                    raise SourceRejected("importer_response_too_large")
    except (OSError, TimeoutError):
        raise SourceRejected("importer_unavailable") from None
    try:
        response = json.loads(bytes(raw).split(b"\n", 1)[0])
    except (UnicodeDecodeError, ValueError):
        raise SourceRejected("importer_response_invalid") from None
    if not isinstance(response, dict) or response.get("ok") is not True:
        raise SourceRejected("upload_rejected")
    columns = response.get("columns")
    if not isinstance(columns, list) or not 1 <= len(columns) <= 100:
        raise SourceRejected("importer_response_invalid")
    allowed_types = {"bigint", "numeric", "boolean", "date", "timestamp", "text"}
    if any(
        not isinstance(column, dict)
        or set(column) != {"name", "type"}
        or not re.fullmatch(r"[a-z0-9_]{1,63}", column["name"])
        or column["type"] not in allowed_types
        for column in columns
    ):
        raise SourceRejected("importer_response_invalid")
    return response


def managed_connection():
    return psycopg.connect(
        host=os.environ["MANAGED_DB_HOST"],
        dbname=os.environ["MANAGED_DB_NAME"],
        user=os.environ["MANAGED_INGEST_USER"],
        password=os.environ["MANAGED_INGEST_PASSWORD"],
        connect_timeout=5,
    )


def import_table(table_name, columns, csv_path):
    definitions = sql.SQL(", ").join(
        sql.SQL("{} {}").format(
            sql.Identifier(column["name"]),
            sql.SQL(column["type"]),
        )
        for column in columns
    )
    qualified = sql.SQL("{}.{}").format(
        sql.Identifier("managed"),
        sql.Identifier(table_name),
    )
    with managed_connection() as connection:
        connection.execute(
            sql.SQL("CREATE TABLE {} ({})").format(qualified, definitions)
        )
        with connection.cursor().copy(
            sql.SQL("COPY {} FROM STDIN WITH (FORMAT CSV)").format(qualified)
        ) as copy:
            with csv_path.open("rb") as source:
                while chunk := source.read(64 * 1024):
                    copy.write(chunk)
        connection.execute(
            sql.SQL("GRANT SELECT ON {} TO twinbi_reader").format(qualified)
        )
        connection.execute(sql.SQL("ANALYZE {}").format(qualified))


def drop_managed_table(schema_name, table_name):
    if schema_name != "managed" or not re.fullmatch(r"upload_[0-9a-f]{16}", table_name):
        raise SourceRejected("managed_table_invalid")
    with managed_connection() as connection:
        connection.execute(
            sql.SQL("DROP TABLE IF EXISTS {}.{}").format(
                sql.Identifier(schema_name),
                sql.Identifier(table_name),
            )
        )


def create_managed_source(
    workspace_id,
    filename,
    content_type,
    raw,
    request_model,
    provision,
):
    file_format = validate_upload(filename, content_type, raw)
    job_id = uuid4().hex
    input_path = EXCHANGE / f"{job_id}.input"
    output_path = EXCHANGE / f"{job_id}.csv"
    table_name = f"upload_{job_id[:16]}"
    table_created = False
    try:
        with input_path.open("xb") as target:
            target.write(raw)
        parsed = importer_request(input_path.name, output_path.name, file_format)
        import_table(table_name, parsed["columns"], output_path)
        table_created = True
        config = request_model(
            name=filename[:80],
            host=os.environ["MANAGED_DB_HOST"],
            port=5432,
            database=os.environ["MANAGED_DB_NAME"],
            username=os.environ["MANAGED_READER_USER"],
            password=os.environ["MANAGED_READER_PASSWORD"],
            schema_name="managed",
            table_name=table_name,
            sslmode="disable",
        )
        return provision(workspace_id, config, source_kind="managed")
    except Exception:
        if table_created:
            drop_managed_table("managed", table_name)
        raise
    finally:
        input_path.unlink(missing_ok=True)
        output_path.unlink(missing_ok=True)
