import hashlib
import json
from datetime import date, datetime
from decimal import Decimal
from uuid import uuid4

import psycopg
from psycopg import sql

from postgres_source import SourceRejected
from scoped_query import load_dataset, probe_loaded, source_connection


PROFILE_CONTRACT = "m2.4-v1"
MAX_COLUMNS = 20
EXACT_MAX_ROWS = 10_000
MAX_BYTES = 10 * 1024 * 1024
SAMPLE_MAX_ROWS = 1_000
SAMPLE_SEED = 2


def semantic_role(column):
    name = column["name"].lower()
    data_type = column["type"].lower()
    if "date" in data_type or "time" in data_type or "date" in name:
        return "time"
    if name == "id" or name.endswith("_id"):
        return "identifier"
    if any(
        marker in data_type
        for marker in (
            "smallint",
            "integer",
            "bigint",
            "numeric",
            "decimal",
            "real",
            "double",
        )
    ):
        return "measure"
    return "category"


def catalog_dataset(app_connect, workspace_id, dataset_id):
    dataset = load_dataset(app_connect, workspace_id, dataset_id)
    with app_connect() as connection:
        latest = connection.execute(
            "SELECT profile_json FROM dataset_profiles WHERE dataset_id = %s",
            (dataset["dataset_id"],),
        ).fetchone()
    return {
        "dataset_id": str(dataset["dataset_id"]),
        "schema": dataset["schema"],
        "table": dataset["table"],
        "estimated_rows": dataset["estimated_rows"],
        "relation_bytes": dataset["relation_bytes"],
        "schema_fingerprint": dataset["schema_fingerprint"],
        "columns": [
            {**column, "role": semantic_role(column)}
            for column in dataset["columns"]
        ],
        "latest_profile": latest[0] if latest else None,
    }


def json_value(value):
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (date, datetime, Decimal)):
        return str(value)
    return None


def column_profile(column, values):
    present = [value for value in values if value is not None]
    encoded = {json.dumps(value, default=str, sort_keys=True) for value in present}
    comparable = [
        value
        for value in present
        if isinstance(value, (str, int, float, bool, date, datetime, Decimal))
    ]
    minimum = maximum = None
    if len(comparable) == len(present) and comparable:
        minimum, maximum = json_value(min(comparable)), json_value(max(comparable))
    return {
        "name": column["name"],
        "type": column["type"],
        "role": semantic_role(column),
        "null_count": len(values) - len(present),
        "null_ratio": (len(values) - len(present)) / len(values) if values else None,
        "distinct_count": len(encoded),
        "min": minimum,
        "max": maximum,
    }


def sampled_rows(dataset, method):
    columns = dataset["columns"][:MAX_COLUMNS]
    selected = sql.SQL(", ").join(sql.Identifier(column["name"]) for column in columns)
    relation = sql.SQL("{}.{}").format(
        sql.Identifier(dataset["schema"]),
        sql.Identifier(dataset["table"]),
    )
    if method == "exact":
        ratio = 100.0
        limit = EXACT_MAX_ROWS + 1
        query = sql.SQL("SELECT {} FROM {} LIMIT {}").format(
            selected,
            relation,
            sql.Literal(limit),
        )
    else:
        estimated = max(dataset["estimated_rows"], 1)
        size = max(dataset["relation_bytes"], 1)
        ratio = min(1.0, SAMPLE_MAX_ROWS / estimated * 100, MAX_BYTES / size * 100)
        ratio = max(ratio, 0.0001)
        limit = SAMPLE_MAX_ROWS
        query = sql.SQL(
            "SELECT {} FROM {} TABLESAMPLE SYSTEM ({}) "
            "REPEATABLE ({}) LIMIT {}"
        ).format(
            selected,
            relation,
            sql.Literal(ratio),
            sql.Literal(SAMPLE_SEED),
            sql.Literal(limit),
        )

    connection = source_connection(dataset)
    try:
        with connection:
            connection.execute("SET TRANSACTION READ ONLY")
            connection.execute("SET LOCAL statement_timeout = '3s'")
            rows = connection.execute(query).fetchall()
    except psycopg.errors.QueryCanceled:
        raise SourceRejected("profile_budget_exceeded") from None
    finally:
        connection.close()
    if method == "exact" and len(rows) > EXACT_MAX_ROWS:
        raise SourceRejected("profile_exact_budget_exceeded")
    return columns, rows, ratio


def build_profile(dataset, verified_rows):
    exact = (
        dataset["estimated_rows"] <= EXACT_MAX_ROWS
        and dataset["relation_bytes"] <= MAX_BYTES
    )
    method = "exact" if exact else "approximate"
    columns, rows, ratio = sampled_rows(dataset, method)
    profile = {
        "dataset_id": str(dataset["dataset_id"]),
        "profile_contract_version": PROFILE_CONTRACT,
        "schema_fingerprint": dataset["schema_fingerprint"],
        "method": method,
        "verified_row_count": verified_rows,
        "estimate": {
            "rows": dataset["estimated_rows"],
            "relation_bytes": dataset["relation_bytes"],
        },
        "sample": {
            "rows": len(rows),
            "ratio_percent": ratio,
            "repeatable_seed": None if exact else SAMPLE_SEED,
        },
        "budget": {
            "max_columns": MAX_COLUMNS,
            "max_rows": EXACT_MAX_ROWS if exact else SAMPLE_MAX_ROWS,
            "max_relation_bytes_for_exact": MAX_BYTES,
            "query_timeout_ms": 3000,
        },
        "columns": [
            column_profile(column, [row[index] for row in rows])
            for index, column in enumerate(columns)
        ],
    }
    encoded = json.dumps(profile, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    profile["profile_fingerprint"] = f"sha256:{digest}"
    return profile


def profile_dataset(app_connect, workspace_id, dataset_id, user_id):
    dataset = load_dataset(app_connect, workspace_id, dataset_id)
    with app_connect() as guard:
        locked = guard.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))",
            (str(dataset["source_id"]),),
        ).fetchone()[0]
        if not locked:
            raise SourceRejected("profile_busy")
        try:
            probe = probe_loaded(dataset, workspace_id, user_id)
            profile = build_profile(dataset, probe["row_count"])
            guard.execute(
                """
                INSERT INTO dataset_profiles (
                    profile_id, dataset_id, workspace_id, profile_contract_version,
                    schema_fingerprint, profile_fingerprint, method, profile_json
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                ON CONFLICT (dataset_id) DO UPDATE SET
                    profile_id = EXCLUDED.profile_id,
                    workspace_id = EXCLUDED.workspace_id,
                    profile_contract_version = EXCLUDED.profile_contract_version,
                    schema_fingerprint = EXCLUDED.schema_fingerprint,
                    profile_fingerprint = EXCLUDED.profile_fingerprint,
                    method = EXCLUDED.method,
                    profile_json = EXCLUDED.profile_json,
                    created_at = now()
                """,
                (
                    uuid4(),
                    dataset["dataset_id"],
                    workspace_id,
                    PROFILE_CONTRACT,
                    dataset["schema_fingerprint"],
                    profile["profile_fingerprint"],
                    profile["method"],
                    json.dumps(profile),
                ),
            )
            return profile
        finally:
            guard.execute(
                "SELECT pg_advisory_unlock(hashtextextended(%s, 0))",
                (str(dataset["source_id"]),),
            )
