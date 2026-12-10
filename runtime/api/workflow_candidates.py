import hashlib
import json

import psycopg
from psycopg import sql

from catalog_profile import PROFILE_CONTRACT, semantic_role
from postgres_source import SourceRejected
from scoped_query import load_dataset, probe_loaded, source_connection


CANDIDATE_CONTRACT = "m3.1-v1"
MAX_CANDIDATES = 20
MAX_GROUPS = 500
MAX_RELATION_BYTES = 100 * 1024 * 1024
QUERY_TIMEOUT_MS = 5_000
RESULT_MAX_BYTES = 1024 * 1024

REASON_MESSAGES = {
    "eligible": "The catalog snapshot and bounded query shape are eligible.",
    "profile_required": "Run a profile before evaluating this candidate.",
    "profile_contract_unsupported": "The profile contract is no longer supported.",
    "schema_snapshot_changed": "The profile belongs to a different schema snapshot.",
    "dimension_column_required": "No dimension column is available.",
    "measure_column_required": "No numeric measure column is available.",
    "dimension_constant": "The dimension has fewer than two observed values.",
    "dimension_cardinality_exceeded": "The dimension exceeds the 500-group limit.",
    "measure_values_missing": "The measure has no observed non-null values.",
    "relation_budget_exceeded": "The base relation exceeds the 100 MiB workflow limit.",
    "candidate_limit_reached": "More candidates exist than the deterministic 20-candidate limit.",
    "model_egress_restricted": "Identifier and sensitive columns cannot leave the workspace.",
    "administrator_allowlist_required": (
        "An administrator has not allowed this column for model egress."
    ),
    "model_egress_allowed": "An administrator allowed this non-restricted column.",
}

SENSITIVE_NAMES = {
    "address",
    "birth_date",
    "date_of_birth",
    "email",
    "first_name",
    "full_name",
    "last_name",
    "password",
    "phone",
    "secret",
    "ssn",
    "token",
}


def candidate_role(column):
    role = semantic_role(column)
    return "dimension" if role == "category" else role


def egress_classification(column, role):
    name = column["name"].lower()
    if role == "identifier":
        return "identifier"
    if name in SENSITIVE_NAMES or any(
        name.endswith(f"_{marker}") for marker in SENSITIVE_NAMES
    ):
        return "sensitive"
    return role


def role_fingerprint(columns):
    mapping = [
        {"name": column["name"], "type": column["type"], "role": candidate_role(column)}
        for column in columns
    ]
    encoded = json.dumps(mapping, sort_keys=True, separators=(",", ":"))
    return f"sha256:{hashlib.sha256(encoded.encode()).hexdigest()}"


def model_egress_columns(columns, allowed_names):
    result = []
    for column in columns:
        role = candidate_role(column)
        classification = egress_classification(column, role)
        restricted = classification in {"identifier", "sensitive"}
        administrator_allowed = column["name"] in allowed_names
        allowed = administrator_allowed and not restricted
        if restricted:
            reason_code = "model_egress_restricted"
        elif allowed:
            reason_code = "model_egress_allowed"
        else:
            reason_code = "administrator_allowlist_required"
        result.append(
            {
                "name": column["name"],
                "type": column["type"],
                "role": role,
                "model_egress": {
                    "classification": classification,
                    "administrator_allowed": administrator_allowed,
                    "allowed": allowed,
                    "reason_code": reason_code,
                    "reason": REASON_MESSAGES[reason_code],
                },
            }
        )
    return result


def rejection(code, **details):
    return {"reason_code": code, "reason": REASON_MESSAGES[code], **details}


def candidate_id(dataset, dimension, measure):
    identity = ":".join(
        (
            str(dataset["dataset_id"]),
            dataset["schema_fingerprint"],
            "grouped_measure_ranking",
            dimension["name"],
            measure["name"],
        )
    )
    return "wf_" + hashlib.sha256(identity.encode()).hexdigest()[:16]


def profile_reasons(dataset, profile, dimension, measure):
    if profile is None:
        return ["profile_required"]
    reasons = []
    if profile.get("profile_contract_version") != PROFILE_CONTRACT:
        reasons.append("profile_contract_unsupported")
    if profile.get("schema_fingerprint") != dataset["schema_fingerprint"]:
        reasons.append("schema_snapshot_changed")
    stats = {column["name"]: column for column in profile.get("columns", [])}
    dimension_stats = stats.get(dimension["name"], {})
    measure_stats = stats.get(measure["name"], {})
    if dimension_stats.get("distinct_count", 0) < 2:
        reasons.append("dimension_constant")
    if dimension_stats.get("distinct_count", MAX_GROUPS + 1) > MAX_GROUPS:
        reasons.append("dimension_cardinality_exceeded")
    null_ratio = measure_stats.get("null_ratio")
    if null_ratio is None or null_ratio >= 1:
        reasons.append("measure_values_missing")
    return reasons


def plan_relations(node):
    relations = []
    if "Relation Name" in node:
        relations.append((node.get("Schema"), node["Relation Name"]))
    for child in node.get("Plans", []):
        relations.extend(plan_relations(child))
    return relations


def explain_candidate(connection, dataset, dimension, measure):
    relation = sql.SQL("{}.{}").format(
        sql.Identifier(dataset["schema"]),
        sql.Identifier(dataset["table"]),
    )
    query = sql.SQL(
        "EXPLAIN (FORMAT JSON, VERBOSE TRUE) "
        "SELECT {dimension}, SUM({measure}) AS total, COUNT(*) AS contributing_rows "
        "FROM {relation} GROUP BY {dimension} "
        "ORDER BY SUM({measure}) DESC NULLS LAST LIMIT {limit}"
    ).format(
        dimension=sql.Identifier(dimension["name"]),
        measure=sql.Identifier(measure["name"]),
        relation=relation,
        limit=sql.Literal(MAX_GROUPS),
    )
    plan = connection.execute(query).fetchone()[0][0]["Plan"]
    relations = set(plan_relations(plan))
    expected = {(dataset["schema"], dataset["table"])}
    if relations != expected:
        raise SourceRejected("candidate_query_scope_invalid")


def build_candidates(dataset, profile):
    dimensions = [
        column for column in dataset["columns"] if candidate_role(column) == "dimension"
    ]
    measures = [
        column for column in dataset["columns"] if candidate_role(column) == "measure"
    ]
    rejections = []
    if not dimensions:
        rejections.append(rejection("dimension_column_required", required_role="dimension"))
    if not measures:
        rejections.append(rejection("measure_column_required", required_role="measure"))

    pairs = [(dimension, measure) for dimension in dimensions for measure in measures]
    if len(pairs) > MAX_CANDIDATES:
        rejections.append(
            rejection(
                "candidate_limit_reached",
                available=len(pairs),
                returned=MAX_CANDIDATES,
            )
        )
    candidates = []
    for dimension, measure in pairs[:MAX_CANDIDATES]:
        reason_codes = profile_reasons(dataset, profile, dimension, measure)
        candidates.append(
            {
                "candidate_id": candidate_id(dataset, dimension, measure),
                "operation": "grouped_measure_ranking",
                "label": f"Rank {dimension['name']} by total {measure['name']}",
                "answers": (
                    f"Which {dimension['name']} values have the highest total "
                    f"{measure['name']}?"
                ),
                "status": "rejected" if reason_codes else "eligible",
                "reason_codes": reason_codes or ["eligible"],
                "reasons": [rejection(code) for code in reason_codes] or [rejection("eligible")],
                "required_columns": [
                    {"slot": "dimension", "name": dimension["name"], "role": "dimension"},
                    {"slot": "measure", "name": measure["name"], "role": "measure"},
                ],
            }
        )
    return candidates, rejections


def discover_candidates(app_connect, workspace_id, dataset_id, user_id):
    dataset = load_dataset(app_connect, workspace_id, dataset_id)
    with app_connect() as guard:
        locked = guard.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))",
            (str(dataset["source_id"]),),
        ).fetchone()[0]
        if not locked:
            raise SourceRejected("candidate_busy")
        try:
            probe = probe_loaded(dataset, workspace_id, user_id)
            row = guard.execute(
                "SELECT profile_json FROM dataset_profiles WHERE dataset_id = %s",
                (dataset["dataset_id"],),
            ).fetchone()
            policies = guard.execute(
                """
                SELECT column_name
                FROM dataset_model_egress_columns
                WHERE dataset_id = %s AND administrator_allowed
                """,
                (dataset["dataset_id"],),
            ).fetchall()
            profile = row[0] if row else None
            candidates, rejections = build_candidates(dataset, profile)

            if dataset["relation_bytes"] > MAX_RELATION_BYTES:
                for candidate in candidates:
                    if "relation_budget_exceeded" not in candidate["reason_codes"]:
                        candidate["reason_codes"].append("relation_budget_exceeded")
                        candidate["reasons"].append(rejection("relation_budget_exceeded"))
                    candidate["status"] = "rejected"
            else:
                connection = source_connection(dataset)
                try:
                    with connection:
                        connection.execute("SET TRANSACTION READ ONLY")
                        connection.execute("SET LOCAL statement_timeout = '5s'")
                        for candidate in candidates:
                            if candidate["status"] != "eligible":
                                continue
                            required = candidate["required_columns"]
                            dimension = next(
                                column for column in dataset["columns"]
                                if column["name"] == required[0]["name"]
                            )
                            measure = next(
                                column for column in dataset["columns"]
                                if column["name"] == required[1]["name"]
                            )
                            explain_candidate(connection, dataset, dimension, measure)
                except psycopg.errors.QueryCanceled:
                    raise SourceRejected("candidate_query_budget_exceeded") from None
                finally:
                    connection.close()

            allowed_names = {policy[0] for policy in policies}
            eligible = sum(item["status"] == "eligible" for item in candidates)
            return {
                "candidate_contract_version": CANDIDATE_CONTRACT,
                "dataset_id": str(dataset["dataset_id"]),
                "schema": dataset["schema"],
                "table": dataset["table"],
                "schema_fingerprint": dataset["schema_fingerprint"],
                "role_mapping_fingerprint": role_fingerprint(dataset["columns"]),
                "columns": model_egress_columns(dataset["columns"], allowed_names),
                "candidates": candidates,
                "rejections": rejections,
                "summary": {
                    "eligible": eligible,
                    "rejected": len(candidates) - eligible,
                },
                "data_plane_evidence": {
                    "principal": probe["principal"],
                    "row_count": probe["row_count"],
                    "same_registered_credential": probe["evidence"]["same_registered_credential"],
                    "row_set_equivalent": probe["evidence"]["row_set_equivalent"],
                    "query_shape": "read_only_explain_grouped_measure_ranking",
                    "budget": {
                        "max_relation_bytes": MAX_RELATION_BYTES,
                        "query_timeout_ms": QUERY_TIMEOUT_MS,
                        "max_result_rows": MAX_GROUPS,
                        "max_result_bytes": RESULT_MAX_BYTES,
                        "source_concurrency": 1,
                    },
                },
            }
        finally:
            guard.execute(
                "SELECT pg_advisory_unlock(hashtextextended(%s, 0))",
                (str(dataset["source_id"]),),
            )
