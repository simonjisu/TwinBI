import json
import time
from decimal import Decimal
from uuid import uuid4

import psycopg
from psycopg import sql

from postgres_source import SourceRejected
from scoped_query import load_dataset, probe_loaded, source_connection
from workflow_candidates import (
    MAX_GROUPS,
    MAX_RELATION_BYTES,
    QUERY_TIMEOUT_MS,
    RESULT_MAX_BYTES,
    build_candidates,
    discover_candidates,
    explain_candidate,
    role_fingerprint,
)


WORKFLOW_CONTRACT = "m3.2-v1"
OPERATION = "grouped_measure_ranking"
DIMENSION = "region"
MEASURE = "revenue"
WORKFLOW_NAME = "region_revenue_ranking"
TEMP_MAX_BYTES = 32 * 1024 * 1024


def activation_view(row):
    if row is None:
        return None
    keys = (
        "activation_id",
        "workspace_id",
        "dataset_id",
        "candidate_id",
        "operation",
        "dimension_column",
        "measure_column",
        "schema_fingerprint",
        "role_mapping_fingerprint",
        "profile_contract_version",
        "profile_fingerprint",
        "active",
        "created_at",
        "updated_at",
    )
    activation = dict(zip(keys, row, strict=True))
    for key in ("activation_id", "dataset_id"):
        activation[key] = str(activation[key])
    return activation


ACTIVATION_SELECT = """
    SELECT activation_id, workspace_id, dataset_id, candidate_id, operation,
           dimension_column, measure_column, schema_fingerprint,
           role_mapping_fingerprint, profile_contract_version,
           profile_fingerprint, active, created_at, updated_at
    FROM workflow_activations
"""


def get_activation(app_connect, workspace_id):
    with app_connect() as connection:
        row = connection.execute(
            ACTIVATION_SELECT + " WHERE workspace_id = %s AND active",
            (workspace_id,),
        ).fetchone()
    return activation_view(row)


def candidate_columns(candidate):
    return {item["slot"]: item["name"] for item in candidate["required_columns"]}


def activate_workflow(app_connect, workspace_id, dataset_id, candidate_id, user_id):
    discovery = discover_candidates(
        app_connect,
        workspace_id,
        dataset_id,
        user_id,
    )
    candidate = next(
        (
            item
            for item in discovery["candidates"]
            if item["candidate_id"] == candidate_id
        ),
        None,
    )
    if candidate is None:
        raise SourceRejected("workflow_candidate_not_found")
    if candidate["status"] != "eligible":
        raise SourceRejected("workflow_candidate_not_eligible")
    columns = candidate_columns(candidate)
    if (
        candidate["operation"] != OPERATION
        or columns != {"dimension": DIMENSION, "measure": MEASURE}
    ):
        raise SourceRejected("workflow_candidate_not_supported")

    with app_connect() as connection:
        profile = connection.execute(
            """
            SELECT profile_contract_version, profile_fingerprint
            FROM dataset_profiles
            WHERE dataset_id = %s AND schema_fingerprint = %s
            """,
            (dataset_id, discovery["schema_fingerprint"]),
        ).fetchone()
        if profile is None:
            raise SourceRejected("workflow_snapshot_changed")
        row = connection.execute(
            """
            INSERT INTO workflow_activations (
                activation_id, workspace_id, dataset_id, candidate_id,
                operation, dimension_column, measure_column,
                schema_fingerprint, role_mapping_fingerprint,
                profile_contract_version, profile_fingerprint
            )
            SELECT %s, %s, dataset_id, %s, %s, %s, %s, %s, %s, %s, %s
            FROM source_datasets
            WHERE dataset_id = %s AND workspace_id = %s
              AND schema_fingerprint = %s
            ON CONFLICT (workspace_id) DO UPDATE SET
                dataset_id = EXCLUDED.dataset_id,
                candidate_id = EXCLUDED.candidate_id,
                operation = EXCLUDED.operation,
                dimension_column = EXCLUDED.dimension_column,
                measure_column = EXCLUDED.measure_column,
                schema_fingerprint = EXCLUDED.schema_fingerprint,
                role_mapping_fingerprint = EXCLUDED.role_mapping_fingerprint,
                profile_contract_version = EXCLUDED.profile_contract_version,
                profile_fingerprint = EXCLUDED.profile_fingerprint,
                active = true,
                updated_at = now()
            RETURNING activation_id, workspace_id, dataset_id, candidate_id,
                      operation, dimension_column, measure_column,
                      schema_fingerprint, role_mapping_fingerprint,
                      profile_contract_version, profile_fingerprint,
                      active, created_at, updated_at
            """,
            (
                uuid4(),
                workspace_id,
                candidate_id,
                candidate["operation"],
                DIMENSION,
                MEASURE,
                discovery["schema_fingerprint"],
                discovery["role_mapping_fingerprint"],
                profile[0],
                profile[1],
                dataset_id,
                workspace_id,
                discovery["schema_fingerprint"],
            ),
        ).fetchone()
    if row is None:
        raise SourceRejected("workflow_snapshot_changed")
    return activation_view(row)


def state_regions(state):
    selection = state.get("chart_selection")
    if selection is not None:
        if (
            selection.get("kind") != "cross_filter"
            or selection.get("chart_name") != "Revenue by region"
            or selection.get("column") != DIMENSION
            or selection.get("operator") != "IN"
            or not isinstance(selection.get("values"), list)
            or any(not isinstance(value, str) for value in selection["values"])
        ):
            raise SourceRejected("workflow_state_unsupported")
        return sorted(set(selection["values"]))

    regions = []
    for item in state["filters"]:
        if (
            item.get("scope") != "native"
            or item.get("column") != DIMENSION
            or item.get("operator") != "IN"
            or not isinstance(item.get("values"), list)
            or any(not isinstance(value, str) for value in item["values"])
        ):
            raise SourceRejected("workflow_state_unsupported")
        regions.extend(item["values"])
    return sorted(set(regions))


def ranking_query(dataset, regions):
    relation = sql.SQL("{}.{}").format(
        sql.Identifier(dataset["schema"]),
        sql.Identifier(dataset["table"]),
    )
    where = sql.SQL("")
    parameters = ()
    if regions:
        where = sql.SQL(" WHERE {} = ANY(%s::text[])").format(
            sql.Identifier(DIMENSION)
        )
        parameters = (regions,)
    query = sql.SQL(
        "SELECT {dimension}, SUM({measure}) AS total, "
        "COUNT(*) AS contributing_rows FROM {relation}{where} "
        "GROUP BY {dimension} "
        "ORDER BY SUM({measure}) DESC NULLS LAST, "
        "{dimension} ASC NULLS LAST LIMIT {limit}"
    ).format(
        dimension=sql.Identifier(DIMENSION),
        measure=sql.Identifier(MEASURE),
        relation=relation,
        where=where,
        limit=sql.Literal(MAX_GROUPS + 1),
    )
    return query, parameters


def decimal_string(value):
    return format(Decimal(value).quantize(Decimal("0.01")), "f")


def execute_ranking(dataset, regions):
    connection = source_connection(dataset)
    started = time.monotonic()
    try:
        with connection:
            connection.execute("SET TRANSACTION READ ONLY")
            connection.execute("SET LOCAL statement_timeout = '5s'")
            principal, read_only, temp_bytes = connection.execute(
                """
                SELECT current_user,
                       current_setting('transaction_read_only')::boolean,
                       pg_size_bytes(current_setting('temp_file_limit'))
                """
            ).fetchone()
            if principal != dataset["principal"] or not read_only:
                raise SourceRejected("workflow_query_scope_invalid")
            if temp_bytes < 0 or temp_bytes > TEMP_MAX_BYTES:
                raise SourceRejected("workflow_temporary_budget_missing")
            dimension = next(
                column for column in dataset["columns"]
                if column["name"] == DIMENSION
            )
            measure = next(
                column for column in dataset["columns"]
                if column["name"] == MEASURE
            )
            explain_candidate(connection, dataset, dimension, measure)
            query, parameters = ranking_query(dataset, regions)
            rows = connection.execute(query, parameters).fetchall()
    except psycopg.errors.QueryCanceled:
        raise SourceRejected("workflow_query_budget_exceeded") from None
    finally:
        connection.close()
    if len(rows) > MAX_GROUPS:
        raise SourceRejected("workflow_result_budget_exceeded")
    result = {
        "workflow": WORKFLOW_NAME,
        "rows": [
            {
                "rank": index,
                "region": row[0],
                "revenue": decimal_string(row[1]),
                "contributing_rows": row[2],
            }
            for index, row in enumerate(rows, start=1)
        ],
    }
    if len(json.dumps(result, separators=(",", ":")).encode()) > RESULT_MAX_BYTES:
        raise SourceRejected("workflow_result_budget_exceeded")
    return result, principal, round((time.monotonic() - started) * 1000)


def load_active(app_connect, workspace_id):
    with app_connect() as connection:
        row = connection.execute(
            ACTIVATION_SELECT + " WHERE workspace_id = %s AND active",
            (workspace_id,),
        ).fetchone()
    if row is None:
        raise SourceRejected("workflow_not_activated")
    return activation_view(row)


def activation_pin(activation):
    return {key: value for key, value in activation.items() if key not in {"created_at", "updated_at"}}


def run_workflow(app_connect, workspace_id, user_id, session_id, dashboard_id, state, expected_activation=None, expected_source_id=None):
    activation = load_active(app_connect, workspace_id)
    if expected_activation is not None and activation_pin(activation) != expected_activation:
        raise SourceRejected("workflow_snapshot_changed")
    dataset = load_dataset(app_connect, workspace_id, activation["dataset_id"])
    if expected_source_id is not None and str(dataset["source_id"]) != expected_source_id:
        raise SourceRejected("workflow_source_changed")
    with app_connect() as guard:
        locked = guard.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))",
            (str(dataset["source_id"]),),
        ).fetchone()[0]
        if not locked:
            raise SourceRejected("workflow_busy")
        try:
            probe = probe_loaded(dataset, workspace_id, user_id)
            profile_row = guard.execute(
                "SELECT profile_json FROM dataset_profiles WHERE dataset_id = %s",
                (dataset["dataset_id"],),
            ).fetchone()
            candidates, _ = build_candidates(
                dataset,
                profile_row[0] if profile_row else None,
            )
            candidate = next(
                (
                    item for item in candidates
                    if item["candidate_id"] == activation["candidate_id"]
                ),
                None,
            )
            snapshot_changed = (
                activation["schema_fingerprint"] != dataset["schema_fingerprint"]
                or activation["role_mapping_fingerprint"]
                != role_fingerprint(dataset["columns"])
                or candidate is None
                or candidate["status"] != "eligible"
            )
            if snapshot_changed:
                guard.execute(
                    "UPDATE workflow_activations SET active = false, updated_at = now() "
                    "WHERE activation_id = %s",
                    (activation["activation_id"],),
                )
                guard.commit()
                raise SourceRejected("workflow_snapshot_changed")
            if dataset["relation_bytes"] > MAX_RELATION_BYTES:
                raise SourceRejected("relation_budget_exceeded")
            regions = state_regions(state)
            result, principal, duration_ms = execute_ranking(dataset, regions)
            evidence = {
                "workflow_contract_version": WORKFLOW_CONTRACT,
                "activation_id": activation["activation_id"],
                "dataset_id": activation["dataset_id"],
                "schema_fingerprint": activation["schema_fingerprint"],
                "role_mapping_fingerprint": activation["role_mapping_fingerprint"],
                "profile_contract_version": activation["profile_contract_version"],
                "profile_fingerprint": activation["profile_fingerprint"],
                "principal": principal,
                "row_set_equivalent": probe["evidence"]["row_set_equivalent"],
                "query": {
                    "shape": "region_revenue_ranking",
                    "identifiers_allowlisted": True,
                    "values_bound": bool(regions),
                    "read_only": True,
                    "explained": True,
                    "duration_ms": duration_ms,
                    "budget": {
                        "max_relation_bytes": MAX_RELATION_BYTES,
                        "query_timeout_ms": QUERY_TIMEOUT_MS,
                        "temporary_max_bytes": TEMP_MAX_BYTES,
                        "max_result_rows": MAX_GROUPS,
                        "max_result_bytes": RESULT_MAX_BYTES,
                        "source_concurrency": 1,
                    },
                },
                "analysis_state": state,
            }
            run_id = uuid4()
            guard.execute(
                """
                INSERT INTO workflow_runs (
                    run_id, activation_id, session_id, superset_dashboard_id,
                    input_json, result_json, evidence_json, state_revision
                ) VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s)
                """,
                (
                    run_id,
                    activation["activation_id"],
                    session_id,
                    dashboard_id,
                    json.dumps({"regions": regions}),
                    json.dumps(result),
                    json.dumps(evidence),
                    state["revision"],
                ),
            )
            return {
                "run_id": str(run_id),
                "activation": activation,
                "input": {"regions": regions},
                "result": result,
                "evidence": evidence,
            }
        finally:
            guard.execute(
                "SELECT pg_advisory_unlock(hashtextextended(%s, 0))",
                (str(dataset["source_id"]),),
            )


def list_runs(app_connect, workspace_id, session_id, dashboard_id):
    with app_connect() as connection:
        rows = connection.execute(
            """
            SELECT run.run_id, run.input_json, run.result_json, run.evidence_json,
                   run.created_at
            FROM workflow_runs AS run
            JOIN workflow_activations AS activation
              ON activation.activation_id = run.activation_id
            WHERE activation.workspace_id = %s
              AND run.session_id = %s
              AND run.superset_dashboard_id = %s
            ORDER BY run.created_at DESC, run.run_id DESC
            LIMIT 20
            """,
            (workspace_id, session_id, dashboard_id),
        ).fetchall()
    return [
        {
            "run_id": str(row[0]),
            "input": row[1],
            "result": row[2],
            "evidence": row[3],
            "created_at": row[4],
        }
        for row in rows
    ]
