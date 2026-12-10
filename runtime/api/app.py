from base64 import urlsafe_b64encode
import asyncio
from contextlib import asynccontextmanager
from email.parser import BytesParser
from email.policy import default as email_policy
import hashlib
import hmac
import http.client
import json
import os
import secrets
import subprocess
import sys
from typing import Annotated, Literal
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import psycopg
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
)
from starlette.concurrency import run_in_threadpool
from starlette.background import BackgroundTask
from analysis_scope import connect, OwnedDashboard, parse_resource_ids, find_owned_dashboard
from mcp_functions import MIGRATIONS as MCP_MIGRATIONS, bounded_connect, catalog as function_catalog, refresh_catalog, test_call, read_run, capture_comparison_tools
from workflow_store import MIGRATIONS as GRAPH_MIGRATIONS
import workflow_runner as graph_runner
import workflow_chat
import analysis_evidence
import evidence_retrieval
import context_resolver

from agent_router import (
    AGENT_CONTRACT,
    AgentUnavailable,
    agent_status,
    result_answer,
    route_question,
)
from catalog_profile import catalog_dataset, profile_dataset
from managed_upload import (
    MAX_UPLOAD_BYTES,
    create_managed_source,
    drop_managed_table,
)
from odoo_mapping import inspect_odoo_mapping, SCHEMA as ODOO_SCHEMA, VIEW as ODOO_VIEW
from odoo_cost_mapping import inspect_cost_mapping, cost_preview
from odoo_registration import recovery_receipt, verify_registration
from odoo_cost_guard import MAPPING as COST_MAPPING, VIEW as COST_VIEW
from cost_context import COST_TABS, normalize_cost_mask, verify_binding, run_cost, list_cost_runs
from postgres_source import (
    SourceRejected,
    inspect_postgresql,
    superset_database_payload,
)
from scoped_query import probe_dataset, superset_query_client
from source_policy import unique_object
from superset_client import SupersetClient, SupersetError
from workflow_candidates import discover_candidates
from workflow_runtime import (
    activate_workflow,
    get_activation,
    list_runs,
    run_workflow,
)


COOKIE_NAME = "twinbi_session"
CSRF_COOKIE_NAME = "twinbi_csrf"
MAX_STATE_BODY = 64 * 1024
MAX_CHART_BODY = 1024 * 1024
MAX_BIGINT = 2**63 - 1
REGION_FILTER_ID = "NATIVE_FILTER-region"
REGION_CHART_NAME = "Revenue by region"
TAB_IDS = {"TAB-region", "TAB-category"}
DEFAULT_TAB_ID = "TAB-region"
FIXTURE_IDENTITIES = (
    ("user_alpha", "ws_alpha", "Alpha Analyst"),
    ("user_beta", "ws_beta", "Beta Analyst"),
)


def migrate():
    statements = (
        "CREATE TABLE IF NOT EXISTS schema_migrations "
        "(version integer PRIMARY KEY)",
        """
        CREATE TABLE IF NOT EXISTS local_identities (
            user_id text NOT NULL UNIQUE,
            workspace_id text NOT NULL UNIQUE,
            display_name text NOT NULL,
            PRIMARY KEY (user_id, workspace_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS browser_sessions (
            session_id uuid PRIMARY KEY,
            user_id text NOT NULL,
            workspace_id text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (user_id, workspace_id)
                REFERENCES local_identities (user_id, workspace_id)
        )
        """,
        "ALTER TABLE browser_sessions ADD COLUMN IF NOT EXISTS issuer text",
        "ALTER TABLE browser_sessions ADD COLUMN IF NOT EXISTS subject text",
        "ALTER TABLE browser_sessions ADD COLUMN IF NOT EXISTS csrf_digest text",
        "ALTER TABLE browser_sessions ADD COLUMN IF NOT EXISTS expires_at timestamptz",
        "ALTER TABLE browser_sessions ADD COLUMN IF NOT EXISTS revoked_at timestamptz",
        "UPDATE browser_sessions SET expires_at = now() + interval '8 hours' "
        "WHERE expires_at IS NULL",
        "ALTER TABLE browser_sessions ALTER COLUMN expires_at SET DEFAULT "
        "(now() + interval '8 hours')",
        "ALTER TABLE browser_sessions ALTER COLUMN expires_at SET NOT NULL",
        """
        CREATE TABLE IF NOT EXISTS oidc_identities (
            issuer text NOT NULL,
            subject text NOT NULL,
            user_id text NOT NULL,
            workspace_id text NOT NULL,
            role_key text NOT NULL,
            PRIMARY KEY (issuer, subject),
            UNIQUE (user_id, workspace_id),
            FOREIGN KEY (user_id, workspace_id)
                REFERENCES local_identities (user_id, workspace_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS workspace_dashboards (
            workspace_id text PRIMARY KEY
                REFERENCES local_identities (workspace_id),
            superset_dashboard_id bigint NOT NULL UNIQUE
                CHECK (superset_dashboard_id > 0),
            region_chart_id bigint CHECK (region_chart_id > 0),
            category_chart_id bigint CHECK (category_chart_id > 0)
        )
        """,
        "ALTER TABLE workspace_dashboards ADD COLUMN IF NOT EXISTS "
        "region_chart_id bigint CHECK (region_chart_id > 0)",
        "ALTER TABLE workspace_dashboards ADD COLUMN IF NOT EXISTS "
        "category_chart_id bigint CHECK (category_chart_id > 0)",
        "ALTER TABLE workspace_dashboards ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'mini_erp'",
        "ALTER TABLE workspace_dashboards ADD COLUMN IF NOT EXISTS name text NOT NULL DEFAULT 'Mini ERP v1'",
        "ALTER TABLE workspace_dashboards ADD COLUMN IF NOT EXISTS dataset_id uuid",
        "ALTER TABLE workspace_dashboards ADD COLUMN IF NOT EXISTS binding_json jsonb",
        # ponytail: one approved dashboard per kind/workspace, not a dashboard registry.
        """
        DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM schema_migrations WHERE version = 16) THEN
                ALTER TABLE workspace_dashboards DROP CONSTRAINT workspace_dashboards_pkey;
                ALTER TABLE workspace_dashboards ADD PRIMARY KEY (workspace_id, kind);
            END IF;
        END $$
        """,
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = 'workspace_dashboards'
                  AND column_name = 'embedded_uuid'
            ) THEN
                ALTER TABLE workspace_dashboards
                ALTER COLUMN embedded_uuid DROP NOT NULL;
            END IF;
        END $$
        """,
        """
        CREATE TABLE IF NOT EXISTS analysis_states (
            session_id uuid NOT NULL REFERENCES browser_sessions (session_id),
            superset_dashboard_id bigint NOT NULL
                REFERENCES workspace_dashboards (superset_dashboard_id),
            superset_filter_state_key text,
            active_tabs jsonb NOT NULL DEFAULT '[]'::jsonb,
            filters jsonb NOT NULL DEFAULT '[]'::jsonb,
            chart_selection jsonb,
            revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
            observed_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (session_id, superset_dashboard_id)
        )
        """,
        "ALTER TABLE analysis_states ADD COLUMN IF NOT EXISTS "
        "superset_filter_state_key text",
        "ALTER TABLE analysis_states ADD COLUMN IF NOT EXISTS chart_selection jsonb",
        """
        CREATE TABLE IF NOT EXISTS superset_state_events (
            event_id uuid PRIMARY KEY,
            session_id uuid NOT NULL,
            superset_dashboard_id bigint NOT NULL,
            method text NOT NULL CHECK (method IN ('POST', 'PUT')),
            filter_state_key text NOT NULL,
            request_hash text NOT NULL,
            result_revision bigint NOT NULL CHECK (result_revision >= 0),
            created_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (session_id, superset_dashboard_id)
                REFERENCES analysis_states (
                    session_id, superset_dashboard_id
                )
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS superset_tab_events (
            event_id uuid PRIMARY KEY,
            session_id uuid NOT NULL,
            superset_dashboard_id bigint NOT NULL,
            target_id text NOT NULL,
            request_hash text NOT NULL,
            result_revision bigint NOT NULL CHECK (result_revision >= 0),
            created_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (session_id, superset_dashboard_id)
                REFERENCES analysis_states (
                    session_id, superset_dashboard_id
                )
        )
        """,
        "ALTER TABLE superset_tab_events ADD COLUMN IF NOT EXISTS browser_event_ms bigint",
        """
        CREATE TABLE IF NOT EXISTS chat_turns (
            turn_id uuid PRIMARY KEY,
            session_id uuid NOT NULL,
            superset_dashboard_id bigint NOT NULL,
            user_message text NOT NULL
                CHECK (char_length(user_message) BETWEEN 1 AND 2000),
            assistant_message text NOT NULL,
            analysis_state jsonb NOT NULL,
            state_revision bigint NOT NULL CHECK (state_revision >= 0),
            created_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (session_id, superset_dashboard_id)
                REFERENCES analysis_states (
                    session_id, superset_dashboard_id
                )
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS analysis_state_changes (
            change_id uuid PRIMARY KEY,
            session_id uuid NOT NULL,
            superset_dashboard_id bigint NOT NULL,
            source text NOT NULL
                CONSTRAINT analysis_state_changes_source_check
                CHECK (source IN ('filter', 'tab', 'selection')),
            state_revision bigint NOT NULL CHECK (state_revision >= 1),
            analysis_state jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (session_id, superset_dashboard_id, state_revision),
            FOREIGN KEY (session_id, superset_dashboard_id)
                REFERENCES analysis_states (
                    session_id, superset_dashboard_id
                )
        )
        """,
        "ALTER TABLE analysis_state_changes DROP CONSTRAINT IF EXISTS "
        "analysis_state_changes_source_check",
        "ALTER TABLE analysis_state_changes ADD CONSTRAINT "
        "analysis_state_changes_source_check "
        "CHECK (source IN ('filter', 'tab', 'selection'))",
        "CREATE EXTENSION IF NOT EXISTS pgcrypto",
        """
        CREATE TABLE IF NOT EXISTS data_sources (
            source_id uuid PRIMARY KEY,
            workspace_id text NOT NULL
                REFERENCES local_identities (workspace_id),
            source_kind text NOT NULL CHECK (source_kind IN ('postgresql', 'managed')),
            name text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 80),
            host text NOT NULL,
            hostaddr inet NOT NULL,
            port integer NOT NULL CHECK (port BETWEEN 1 AND 65535),
            database_name text NOT NULL,
            username text NOT NULL,
            encrypted_password bytea NOT NULL,
            sslmode text NOT NULL,
            superset_database_id bigint NOT NULL UNIQUE,
            query_principal text NOT NULL,
            status text NOT NULL DEFAULT 'ready' CHECK (status IN ('ready', 'error')),
            created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (workspace_id, name)
        )
        """,
        "ALTER TABLE data_sources DROP CONSTRAINT IF EXISTS data_sources_source_kind_check",
        "ALTER TABLE data_sources ADD CONSTRAINT data_sources_source_kind_check "
        "CHECK (source_kind IN ('postgresql', 'managed', 'odoo19'))",
        "ALTER TABLE data_sources DROP CONSTRAINT IF EXISTS data_sources_status_check",
        "ALTER TABLE data_sources ADD CONSTRAINT data_sources_status_check "
        "CHECK (status IN ('ready', 'catalog_only', 'error'))",
        """
        CREATE TABLE IF NOT EXISTS source_datasets (
            dataset_id uuid PRIMARY KEY,
            source_id uuid NOT NULL UNIQUE
                REFERENCES data_sources (source_id) ON DELETE CASCADE,
            workspace_id text NOT NULL
                REFERENCES local_identities (workspace_id),
            schema_name text NOT NULL,
            table_name text NOT NULL,
            superset_dataset_id bigint NOT NULL UNIQUE,
            relation_estimated_rows bigint NOT NULL CHECK (relation_estimated_rows >= 0),
            relation_bytes bigint NOT NULL CHECK (relation_bytes >= 0),
            schema_fingerprint text NOT NULL,
            columns_json jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS dataset_profiles (
            profile_id uuid PRIMARY KEY,
            dataset_id uuid NOT NULL UNIQUE
                REFERENCES source_datasets (dataset_id) ON DELETE CASCADE,
            workspace_id text NOT NULL
                REFERENCES local_identities (workspace_id),
            profile_contract_version text NOT NULL,
            schema_fingerprint text NOT NULL,
            profile_fingerprint text NOT NULL,
            method text NOT NULL CHECK (method IN ('exact', 'approximate')),
            profile_json jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS dataset_model_egress_columns (
            dataset_id uuid NOT NULL
                REFERENCES source_datasets (dataset_id) ON DELETE CASCADE,
            column_name text NOT NULL,
            administrator_allowed boolean NOT NULL DEFAULT false,
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (dataset_id, column_name)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS odoo_mappings (
            source_id uuid PRIMARY KEY
                REFERENCES data_sources (source_id) ON DELETE CASCADE,
            dataset_id uuid UNIQUE
                REFERENCES source_datasets (dataset_id) ON DELETE SET NULL,
            workspace_id text NOT NULL
                REFERENCES local_identities (workspace_id),
            mapping_id text NOT NULL,
            mapping_status text NOT NULL
                CHECK (mapping_status IN ('validated', 'catalog_only')),
            reasons_json jsonb NOT NULL,
            company_id bigint NOT NULL CHECK (company_id > 0),
            company_name text NOT NULL,
            scope_proof text NOT NULL CHECK (scope_proof = 'database_rls'),
            schema_hash text NOT NULL,
            module_hash text,
            view_equivalent boolean NOT NULL,
            visible_scope_json jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS workflow_activations (
            activation_id uuid PRIMARY KEY,
            workspace_id text NOT NULL UNIQUE
                REFERENCES local_identities (workspace_id),
            dataset_id uuid NOT NULL
                REFERENCES source_datasets (dataset_id) ON DELETE CASCADE,
            candidate_id text NOT NULL,
            operation text NOT NULL CHECK (operation = 'grouped_measure_ranking'),
            dimension_column text NOT NULL,
            measure_column text NOT NULL,
            schema_fingerprint text NOT NULL,
            role_mapping_fingerprint text NOT NULL,
            profile_contract_version text NOT NULL,
            profile_fingerprint text NOT NULL,
            active boolean NOT NULL DEFAULT true,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS workflow_runs (
            run_id uuid PRIMARY KEY,
            activation_id uuid NOT NULL
                REFERENCES workflow_activations (activation_id) ON DELETE CASCADE,
            session_id uuid NOT NULL,
            superset_dashboard_id bigint NOT NULL,
            input_json jsonb NOT NULL,
            result_json jsonb NOT NULL,
            evidence_json jsonb NOT NULL,
            state_revision bigint NOT NULL CHECK (state_revision >= 0),
            created_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (session_id, superset_dashboard_id)
                REFERENCES analysis_states (session_id, superset_dashboard_id)
        )
        """,
        "ALTER TABLE chat_turns ADD COLUMN IF NOT EXISTS workflow_run_id uuid",
        "ALTER TABLE chat_turns ADD COLUMN IF NOT EXISTS agent_json jsonb",
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'chat_turns_workflow_run_id_fkey'
            ) THEN
                ALTER TABLE chat_turns
                ADD CONSTRAINT chat_turns_workflow_run_id_fkey
                FOREIGN KEY (workflow_run_id)
                REFERENCES workflow_runs (run_id) ON DELETE SET NULL;
            END IF;
        END $$
        """,
    )
    statements += ("""
        CREATE TABLE IF NOT EXISTS cost_runs (
            run_id uuid PRIMARY KEY,
            session_id uuid NOT NULL,
            superset_dashboard_id bigint NOT NULL,
            input_json jsonb NOT NULL,
            result_json jsonb NOT NULL,
            evidence_json jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (session_id, superset_dashboard_id)
                REFERENCES analysis_states (session_id, superset_dashboard_id)
        )
    """,)
    with connect() as connection:
        connection.execute("SET LOCAL statement_timeout = '5s'")
        connection.execute("SET LOCAL lock_timeout = '500ms'")
        for statement in statements + MCP_MIGRATIONS + GRAPH_MIGRATIONS + workflow_chat.MIGRATIONS + analysis_evidence.MIGRATIONS + evidence_retrieval.MIGRATIONS:
            connection.execute(statement)
        for identity in FIXTURE_IDENTITIES:
            connection.execute(
                """
                INSERT INTO local_identities (user_id, workspace_id, display_name)
                VALUES (%s, %s, %s) ON CONFLICT (user_id, workspace_id) DO NOTHING
                """,
                identity,
            )
        connection.execute(
            "INSERT INTO schema_migrations (version) "
            "VALUES (1), (2), (3), (4), (5), (6), (7), (8), (9), (10), (11), (12), (13), (14), (15), (16), (17), (18), (19), (20), (21) "
            "ON CONFLICT DO NOTHING"
        )


def session_secret():
    secret = os.environ["TWINBI_SESSION_SECRET"]
    if len(secret) < 32:
        raise RuntimeError("TWINBI_SESSION_SECRET must contain at least 32 characters")
    return secret.encode()


def sign_session(session_id):
    signature = hmac.new(
        session_secret(), str(session_id).encode(), hashlib.sha256
    ).digest()
    encoded = urlsafe_b64encode(signature).rstrip(b"=").decode()
    return f"{session_id}.{encoded}"


def cookie_session_id(request):
    value = request.cookies.get(COOKIE_NAME, "")
    try:
        session_id, signature = value.rsplit(".", 1)
        session_id = str(UUID(session_id))
    except (ValueError, AttributeError):
        raise HTTPException(401, "authentication required") from None
    expected = sign_session(session_id).rsplit(".", 1)[1]
    if not hmac.compare_digest(signature, expected):
        raise HTTPException(401, "authentication required")
    return session_id


def csrf_digest(token):
    return hmac.new(session_secret(), token.encode(), hashlib.sha256).hexdigest()


def secure_cookie():
    return os.environ["TWINBI_PUBLIC_ORIGIN"].startswith("https://")


def session_row(session_id):
    with connect() as connection:
        return connection.execute(
            """
            SELECT
                session.session_id::text,
                session.user_id,
                session.workspace_id,
                identity.display_name,
                session.csrf_digest,
                dashboard.superset_dashboard_id
            FROM browser_sessions AS session
            JOIN local_identities AS identity
              ON identity.user_id = session.user_id
             AND identity.workspace_id = session.workspace_id
            LEFT JOIN workspace_dashboards AS dashboard
              ON dashboard.workspace_id = session.workspace_id AND dashboard.kind = 'mini_erp'
            WHERE session.session_id = %s
              AND session.issuer = 'twinbi-local'
              AND session.subject = session.user_id
              AND session.revoked_at IS NULL
              AND session.expires_at > now()
            """,
            (session_id,),
        ).fetchone()


def current_session(request):
    row = session_row(cookie_session_id(request))
    if row is None:
        raise HTTPException(401, "authentication required")
    return row


def session_content(row, csrf_token):
    dashboard = (
        {"superset_dashboard_id": row[5]} if row[5] is not None else None
    )
    with connect() as connection:
        choices = connection.execute(
            "SELECT superset_dashboard_id, kind, name FROM workspace_dashboards "
            "WHERE workspace_id = %s AND kind IN ('mini_erp','cost') ORDER BY kind", (row[2],)
        ).fetchall()
    return {
        "user_id": row[1],
        "display_name": row[3],
        "workspace_id": row[2],
        "session_id": row[0],
        "csrf_token": csrf_token,
        "dashboard": dashboard,
        "dashboards": [{"superset_dashboard_id": item[0], "kind": item[1], "name": item[2]} for item in choices],
    }


def set_session_cookies(response, session_id, csrf_token):
    options = {
        "samesite": "lax",
        "secure": secure_cookie(),
        "path": "/",
        "max_age": 8 * 60 * 60,
    }
    response.set_cookie(
        COOKIE_NAME,
        sign_session(session_id),
        httponly=True,
        **options,
    )
    response.set_cookie(CSRF_COOKIE_NAME, csrf_token, httponly=False, **options)


def require_csrf(request):
    row = current_session(request)
    header = request.headers.get("x-twinbi-csrf", "")
    cookie = request.cookies.get(CSRF_COOKIE_NAME, "")
    expected = row[4] or ""
    if (
        not header
        or not cookie
        or not hmac.compare_digest(header, cookie)
        or not hmac.compare_digest(csrf_digest(header), expected)
    ):
        raise HTTPException(403, "csrf validation failed")
    return row


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PostgresSourceRequest(StrictModel):
    name: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=80)]
    host: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=253)]
    port: int = Field(strict=True, ge=1, le=65535)
    database: Annotated[
        str,
        StringConstraints(strict=True, min_length=1, max_length=63),
    ]
    username: Annotated[
        str,
        StringConstraints(strict=True, min_length=1, max_length=63),
    ]
    password: Annotated[
        str,
        StringConstraints(strict=True, min_length=1, max_length=1024),
    ]
    schema_name: Annotated[
        str,
        StringConstraints(strict=True, min_length=1, max_length=63),
    ]
    table_name: Annotated[
        str,
        StringConstraints(strict=True, min_length=1, max_length=63),
    ]
    sslmode: Literal["disable", "require", "verify-full"] = "verify-full"

    @field_validator(
        "name",
        "host",
        "database",
        "username",
        "schema_name",
        "table_name",
    )
    @classmethod
    def clean_text(cls, value):
        value = value.strip()
        if not value or "\x00" in value:
            raise ValueError("invalid value")
        return value


class OdooSourceRequest(PostgresSourceRequest):
    source_id: UUID | None = None  # Optional assertion when retrying a known registration.
    schema_name: Literal["public"] = "public"
    table_name: Literal["twinbi_monthly_net_invoiced_revenue_v1", "twinbi_invoiced_product_cost_v1"] = ODOO_VIEW
    mapping_id: Literal["monthly_net_invoiced_revenue_v1", "invoiced_product_cost_v1"] = "monthly_net_invoiced_revenue_v1"
    company_id: int = Field(strict=True, gt=0)
    company_name: Annotated[
        str,
        StringConstraints(strict=True, min_length=1, max_length=128),
    ]
    scope_proof: Literal["database_rls"]

    @field_validator("company_name")
    @classmethod
    def clean_company_name(cls, value):
        value = value.strip()
        if not value or "\x00" in value:
            raise ValueError("invalid company name")
        return value


class SupersetFilterState(StrictModel):
    value: Annotated[str, StringConstraints(strict=True, max_length=MAX_STATE_BODY)]


class ChatMessageRequest(StrictModel):
    message: Annotated[
        str,
        StringConstraints(strict=True, min_length=1, max_length=2000),
    ]

    @field_validator("message")
    @classmethod
    def non_blank_message(cls, message):
        message = message.strip()
        if not message:
            raise ValueError("message must not be blank")
        return message


class WorkflowActivationRequest(StrictModel):
    candidate_id: Annotated[
        str,
        StringConstraints(strict=True, pattern=r"^wf_[0-9a-f]{16}$"),
    ]


class WorkflowChatRequest(ChatMessageRequest):
    idempotency_key: UUID
    parent_turn_id: UUID | None = None
    activation_id: UUID | None = None
    inputs: dict = Field(default_factory=dict)
    evidence_turn_id: UUID | None = None


class EvidenceChatRequest(ChatMessageRequest):
    idempotency_key: UUID
    parent_turn_id: UUID | None = None
    intent: evidence_retrieval.Intent


class ResolverChatRequest(ChatMessageRequest):
    idempotency_key: UUID


class WorkflowChatStep(StrictModel):
    expected_revision: Annotated[int, Field(strict=True, ge=1)]
    graph_revision: Annotated[int, Field(strict=True, ge=1)] | None = None
    values: dict | None = None
    approve: bool = False


class CostRunRequest(StrictModel):
    parent_run_id: UUID | None = None


class FunctionRunRequest(StrictModel):
    server_id: Annotated[str, StringConstraints(strict=True, max_length=100)]
    tool_name: Annotated[str, StringConstraints(strict=True, max_length=100)]
    revision: Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")]
    arguments: dict = Field(default_factory=dict)


class GraphDraftRequest(StrictModel):
    graph: dict


class GraphRevisionRequest(StrictModel):
    expected_revision: Annotated[int, Field(strict=True, ge=1)]


class GraphEditRequest(GraphRevisionRequest):
    graph: dict


class GraphPublishRequest(GraphRevisionRequest):
    test_run_id: UUID
    dashboard_id: Annotated[int, Field(strict=True, ge=1)]


class GraphActivateRequest(StrictModel):
    version_id: UUID
    dashboard_id: Annotated[int, Field(strict=True, ge=1)]


class GraphDraftStart(StrictModel):
    mode: Literal["draft"]
    definition_id: UUID
    draft_revision: Annotated[int, Field(strict=True, ge=1)]
    dataset_id: UUID
    inputs: dict = Field(default_factory=dict)
    idempotency_key: UUID


class ComparisonDraftStart(StrictModel):
    dataset_id: UUID
    expected_state_revision: Annotated[int, Field(strict=True, ge=1)]
    idempotency_key: UUID


class GraphPublishedStart(StrictModel):
    mode: Literal["published"]
    activation_id: UUID
    inputs: dict = Field(default_factory=dict)
    idempotency_key: UUID


class GraphResumeRequest(GraphRevisionRequest):
    values: dict


class GraphRetryRequest(StrictModel):
    idempotency_key: UUID


def authorize_dashboard(request, workspace_id, session_id, dashboard_id):
    cookie_id = current_session(request)[0]
    with connect() as connection:
        dashboard = find_owned_dashboard(
            connection, cookie_id, workspace_id, session_id, dashboard_id
        )
    if dashboard is None:
        raise HTTPException(404, "resource not found")
    return dashboard


def ensure_state(connection, dashboard):
    connection.execute(
        """
        INSERT INTO analysis_states (session_id, superset_dashboard_id)
        VALUES (%s, %s)
        ON CONFLICT DO NOTHING
        """,
        (dashboard.session_id, dashboard.dashboard_id),
    )


def state_row(connection, dashboard, lock=False):
    query = """
        SELECT active_tabs, filters, revision, observed_at,
               superset_filter_state_key, chart_selection
        FROM analysis_states
        WHERE session_id = %s AND superset_dashboard_id = %s
    """
    if lock:
        query += " FOR UPDATE"
    return connection.execute(
        query, (dashboard.session_id, dashboard.dashboard_id)
    ).fetchone()


def canonical_state(dashboard, row):
    active_tabs, filters, revision, observed_at, filter_state_key, selection = row
    return {
        "normalization_version": 3 if dashboard.kind == "cost" else 2,
        "workspace_id": dashboard.workspace_id,
        "session_id": dashboard.session_id,
        "superset_dashboard_id": dashboard.dashboard_id,
        "superset_filter_state_key": filter_state_key,
        "active_tabs": active_tabs,
        "filters": filters,
        "chart_selection": selection,
        "revision": revision,
        "observed_at": observed_at.isoformat(),
    }


def record_state_change(connection, dashboard, row, source):
    state = canonical_state(dashboard, row)
    connection.execute(
        """
        INSERT INTO analysis_state_changes (
            change_id,
            session_id,
            superset_dashboard_id,
            source,
            state_revision,
            analysis_state
        ) VALUES (%s, %s, %s, %s, %s, %s::jsonb)
        ON CONFLICT (session_id, superset_dashboard_id, state_revision)
        DO NOTHING
        """,
        (
            uuid4(),
            dashboard.session_id,
            dashboard.dashboard_id,
            source,
            state["revision"],
            json.dumps(state),
        ),
    )


def stream_state(dashboard):
    with connect() as connection:
        if find_owned_dashboard(
            connection, dashboard.session_id, dashboard.workspace_id,
            dashboard.session_id, dashboard.dashboard_id,
        ) is None:
            return None, None
        ensure_state(connection, dashboard)
        row = state_row(connection, dashboard)
        source = connection.execute(
            """
            SELECT source
            FROM analysis_state_changes
            WHERE session_id = %s
              AND superset_dashboard_id = %s
              AND state_revision = %s
            """,
            (dashboard.session_id, dashboard.dashboard_id, row[2]),
        ).fetchone()
    return canonical_state(dashboard, row), source[0] if source else "snapshot"


def state_event(state, source):
    payload = json.dumps(
        {"source": source, "state": state}, separators=(",", ":")
    )
    return f"id: {state['revision']}\nevent: state\ndata: {payload}\n\n"


def chat_turn(row):
    (
        turn_id,
        user_message,
        assistant_message,
        state,
        revision,
        workflow_run_id,
        agent,
        created_at,
    ) = row
    return {
        "turn_id": str(turn_id),
        "user_message": user_message,
        "assistant_message": assistant_message,
        "analysis_state": state,
        "state_revision": revision,
        "workflow_run_id": str(workflow_run_id) if workflow_run_id else None,
        "agent": agent,
        "created_at": created_at,
    }


def invalid_body(model, body):
    try:
        return model.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, "invalid request") from None


def find_relay_dashboard(connection, cookie_id, dashboard_id, user_id):
    try:
        dashboard_id = int(dashboard_id)
    except (TypeError, ValueError):
        return None
    if not 1 <= dashboard_id <= MAX_BIGINT:
        return None
    row = connection.execute(
        """
        SELECT
            session.session_id::text,
            session.user_id,
            session.workspace_id,
            dashboard.superset_dashboard_id,
            dashboard.region_chart_id,
            dashboard.category_chart_id, dashboard.kind, dashboard.dataset_id, dashboard.binding_json
        FROM browser_sessions AS session
        JOIN workspace_dashboards AS dashboard
          ON dashboard.workspace_id = session.workspace_id
        WHERE session.session_id = %s
          AND session.user_id = %s
          AND dashboard.superset_dashboard_id = %s
          AND dashboard.kind IN ('mini_erp','cost')
          AND session.revoked_at IS NULL
          AND session.expires_at > now()
        """,
        (cookie_id, user_id, dashboard_id),
    ).fetchone()
    return OwnedDashboard(*row) if row else None


def has_values(value):
    if value is None or value is False or value == "":
        return False
    if isinstance(value, list):
        return bool(value)
    if isinstance(value, dict):
        return any(has_values(item) for item in value.values())
    return True


def mask_has_query_state(value):
    if value is None:
        return False
    if not isinstance(value, dict):
        return True
    if has_values(value.get("extraFormData")):
        return True
    filter_state = value.get("filterState")
    if filter_state is None:
        return False
    if not isinstance(filter_state, dict):
        return True
    return has_values(filter_state.get("value"))


def normalize_region_filter(native):
    if native is None:
        return []
    if not isinstance(native, dict) or native.get("id", REGION_FILTER_ID) != REGION_FILTER_ID:
        raise HTTPException(422, "invalid region filter state")

    extra = native.get("extraFormData")
    normalized_values = []
    if extra is not None:
        if not isinstance(extra, dict) or set(extra) - {"filters"}:
            raise HTTPException(422, "unsupported region filter state")
        raw_filters = extra.get("filters", [])
        if not isinstance(raw_filters, list) or len(raw_filters) > 1:
            raise HTTPException(422, "invalid region filter state")
        if raw_filters:
            item = raw_filters[0]
            if (
                not isinstance(item, dict)
                or set(item) - {"col", "op", "val"}
                or item.get("col") != "region"
                or item.get("op") != "IN"
                or not isinstance(item.get("val"), list)
            ):
                raise HTTPException(422, "unsupported region filter state")
            values = item["val"]
            if (
                len(values) > 100
                or any(not isinstance(value, str) or len(value) > 256 for value in values)
            ):
                raise HTTPException(422, "unsupported region filter state")
            normalized_values = sorted(set(values))

    filter_state = native.get("filterState")
    if filter_state is not None and not isinstance(filter_state, dict):
        raise HTTPException(422, "invalid region filter state")
    if isinstance(filter_state, dict) and "value" in filter_state:
        filter_values = filter_state.get("value") or []
        if (
            not isinstance(filter_values, list)
            or any(not isinstance(value, str) for value in filter_values)
            or sorted(set(filter_values)) != normalized_values
        ):
            raise HTTPException(422, "inconsistent region filter state")

    if not normalized_values:
        return []
    return [{
        "scope": "native",
        "native_filter_id": REGION_FILTER_ID,
        "column": "region",
        "operator": "IN",
        "values": normalized_values,
    }]


def normalize_chart_selection(mask, chart_id):
    if mask is None:
        return None
    if not isinstance(mask, dict):
        raise HTTPException(422, "invalid chart selection")
    if "id" in mask and str(mask["id"]) != str(chart_id):
        raise HTTPException(422, "invalid chart selection")

    extra = mask.get("extraFormData")
    if extra is None:
        raw_filters = []
    elif not isinstance(extra, dict) or set(extra) - {"filters"}:
        raise HTTPException(422, "unsupported chart selection")
    else:
        raw_filters = extra.get("filters", [])
    if not isinstance(raw_filters, list) or len(raw_filters) > 1:
        raise HTTPException(422, "invalid chart selection")

    values = []
    if raw_filters:
        item = raw_filters[0]
        if (
            not isinstance(item, dict)
            or set(item) != {"col", "op", "val"}
            or item.get("col") != "region"
            or item.get("op") != "IN"
            or not isinstance(item.get("val"), list)
        ):
            raise HTTPException(422, "unsupported chart selection")
        raw_values = item["val"]
        if (
            not raw_values
            or len(raw_values) > 100
            or any(
                not isinstance(value, str) or len(value) > 256
                for value in raw_values
            )
        ):
            raise HTTPException(422, "unsupported chart selection")
        values = sorted(set(raw_values))

    filter_state = mask.get("filterState")
    if filter_state is not None and not isinstance(filter_state, dict):
        raise HTTPException(422, "invalid chart selection")
    if isinstance(filter_state, dict):
        selected = filter_state.get("selectedValues")
        if selected is not None and (
            not isinstance(selected, list)
            or any(not isinstance(value, str) for value in selected)
            or sorted(set(selected)) != values
        ):
            raise HTTPException(422, "inconsistent chart selection")
        grouped = filter_state.get("value")
        if grouped is not None:
            if (
                not isinstance(grouped, list)
                or any(
                    not isinstance(item, list)
                    or len(item) != 1
                    or not isinstance(item[0], str)
                    for item in grouped
                )
                or sorted(set(item[0] for item in grouped)) != values
            ):
                raise HTTPException(422, "inconsistent chart selection")

    if not values:
        return None
    return selection_view(chart_id, values)


def selection_view(chart_id, values):
    return {
        "kind": "cross_filter",
        "chart_id": chart_id,
        "chart_name": REGION_CHART_NAME,
        "column": "region",
        "operator": "IN",
        "values": values,
        "source": "superset_cross_filter",
    }


def normalize_superset_state(body, browser_tab_id, region_chart_id):
    if (
        not isinstance(browser_tab_id, str)
        or not browser_tab_id
        or len(browser_tab_id) > 128
    ):
        raise HTTPException(422, "invalid Superset browser tab")
    try:
        data_mask = json.loads(body.value)
    except (TypeError, ValueError, RecursionError):
        raise HTTPException(422, "invalid filter state") from None
    if not isinstance(data_mask, dict):
        raise HTTPException(422, "invalid filter state")

    chart_key = str(region_chart_id) if region_chart_id else None
    for filter_id, value in data_mask.items():
        if filter_id not in {REGION_FILTER_ID, chart_key} and mask_has_query_state(value):
            raise HTTPException(422, "unsupported dashboard filter state")
    filters = normalize_region_filter(data_mask.get(REGION_FILTER_ID))
    selection = normalize_chart_selection(data_mask.get(chart_key), region_chart_id)
    return filters, selection


def chart_query_filter_groups(raw_body, dashboard):
    try:
        payload = json.loads(raw_body, object_pairs_hook=unique_object)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(payload, dict):
        return None
    form_data = payload.get("form_data")
    queries = payload.get("queries")
    if (
        dashboard.category_chart_id is None
        or not isinstance(form_data, dict)
        or form_data.get("slice_id") != dashboard.category_chart_id
        or form_data.get("dashboardId") != dashboard.dashboard_id
        or form_data.get("viz_type") != "table"
        or form_data.get("groupby") != ["category"]
        or not isinstance(queries, list)
        or len(queries) != 1
        or not isinstance(queries[0], dict)
        or queries[0].get("columns") != ["category"]
    ):
        return None

    def groups(items):
        if not isinstance(items, list):
            return None
        normalized = []
        for item in items:
            if (
                not isinstance(item, dict)
                or set(item) != {"col", "op", "val"}
                or item.get("col") != "region"
                or item.get("op") != "IN"
                or not isinstance(item.get("val"), list)
                or not item["val"]
                or len(item["val"]) > 100
                or any(
                    not isinstance(value, str) or len(value) > 256
                    for value in item["val"]
                )
            ):
                return None
            normalized.append(sorted(set(item["val"])))
        return normalized

    query_groups = groups(queries[0].get("filters", []))
    extra = form_data.get("extra_form_data", {})
    if not isinstance(extra, dict) or set(extra) - {"filters"}:
        return None
    extra_groups = groups(extra.get("filters", []))
    return query_groups if query_groups == extra_groups else None


def selection_from_query(filters, groups):
    native_values = []
    for item in filters:
        if item.get("native_filter_id") == REGION_FILTER_ID:
            native_values = item.get("values", [])
    remaining = list(groups)
    if native_values:
        for index, values in enumerate(remaining):
            if values == native_values:
                remaining.pop(index)
                break
    if not remaining:
        return None
    selected = set(remaining[0])
    for values in remaining[1:]:
        selected.intersection_update(values)
    if not selected:
        raise ValueError("empty chart filter intersection")
    return sorted(selected)


def event_field(raw_body, content_type):
    media_type = content_type.split(";", 1)[0]
    if media_type == "application/x-www-form-urlencoded":
        form = parse_qs(
            raw_body.decode("utf-8"),
            keep_blank_values=True,
            strict_parsing=True,
            max_num_fields=8,
        )
        values = form.get("events")
        return values[0] if values and len(values) == 1 else None
    if media_type != "multipart/form-data" or len(content_type) > 512:
        return None

    message = BytesParser(policy=email_policy).parsebytes(
        b"Content-Type: "
        + content_type.encode("ascii")
        + b"\r\nMIME-Version: 1.0\r\n\r\n"
        + raw_body
    )
    if not message.is_multipart():
        return None
    parts = list(message.iter_parts())
    if len(parts) > 8:
        return None
    values = []
    for part in parts:
        if part.get_param("name", header="content-disposition") != "events":
            continue
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes):
            return None
        values.append(payload.decode("utf-8"))
    return values[0] if len(values) == 1 else None


def selected_dashboard_tab(raw_body, content_type):
    try:
        value = event_field(raw_body, content_type)
        events = json.loads(value) if value is not None else []
    except (UnicodeDecodeError, UnicodeEncodeError, ValueError, RecursionError):
        return None
    if not isinstance(events, list) or len(events) > 100:
        return None

    selected = None
    for event in events:
        if not isinstance(event, dict):
            continue
        dashboard_id = event.get("dashboard_id")
        if type(dashboard_id) is not int or not 1 <= dashboard_id <= MAX_BIGINT:
            continue
        event_name = event.get("event_name")
        target_id = event.get("target_id")
        browser_event_ms = event.get("ts")
        if browser_event_ms is not None and (
            type(browser_event_ms) is not int
            or not 946684800000 <= browser_event_ms < 4102444800000
        ):
            continue
        if (
            event_name == "select_dashboard_tab"
            and target_id in TAB_IDS | set(COST_TABS)
        ):
            selected = (dashboard_id, target_id, browser_event_ms)
        elif event_name == "mount_dashboard" and selected is None:
            selected = (dashboard_id, None, browser_event_ms)
    return selected


def forward_superset_request(method, path, raw_body, headers, evidence_limit=None):
    upstream = urlsplit(os.environ["SUPERSET_INTERNAL_URL"])
    if upstream.scheme != "http" or not upstream.hostname:
        raise HTTPException(500, "invalid Superset upstream")
    connection = http.client.HTTPConnection(
        upstream.hostname,
        upstream.port or 80,
        timeout=10,
    )
    forwarded = {
        name: value
        for name in (
            "accept",
            "content-type",
            "cookie",
            "origin",
            "referer",
            "x-csrftoken",
        )
        if (value := headers.get(name)) is not None
    }
    streaming = False
    try:
        connection.request(method, path, body=raw_body, headers=forwarded)
        response = connection.getresponse()
        if evidence_limit is not None:
            prefix = response.read(evidence_limit + 1)
            if len(prefix) > evidence_limit:
                streaming = True
                def remaining():
                    try:
                        yield prefix
                        while chunk := response.read(65536):
                            yield chunk
                    finally:
                        connection.close()
                return response.status, response.getheaders(), StreamingResponse(
                    remaining(), status_code=response.status,
                    background=BackgroundTask(connection.close))
            return response.status, response.getheaders(), prefix
        return response.status, response.getheaders(), response.read()
    except (OSError, TimeoutError, http.client.HTTPException):
        raise HTTPException(502, "Superset unavailable") from None
    finally:
        if not streaming:
            connection.close()


def filter_state_key(method, path_key, response_body):
    if method == "PUT":
        key = path_key
    else:
        try:
            payload = json.loads(response_body)
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise HTTPException(502, "invalid Superset filter-state response") from None
        key = payload.get("key") if isinstance(payload, dict) else None
        if key is None and isinstance(payload, dict):
            result = payload.get("result")
            key = result.get("key") if isinstance(result, dict) else result
    if (
        not isinstance(key, str)
        or not key
        or len(key) > 512
        or any(ord(character) < 33 for character in key)
    ):
        raise HTTPException(502, "invalid Superset filter-state response")
    return key


def require_owned_filter_key(connection, dashboard, state_key):
    issued = connection.execute(
        """SELECT 1 FROM superset_state_events
        WHERE session_id=%s AND superset_dashboard_id=%s
          AND filter_state_key=%s AND method='POST' LIMIT 1""",
        (dashboard.session_id, dashboard.dashboard_id, state_key),
    ).fetchone()
    if issued is None:
        raise HTTPException(404, "resource not found")


def apply_filter_state(
    cookie_id,
    user_id,
    dashboard_id,
    method,
    state_key,
    filters,
    chart_selection,
    request_hash,
):
    with bounded_connect(connect)() as connection:
        dashboard = find_relay_dashboard(
            connection, cookie_id, dashboard_id, user_id
        )
        if dashboard is None:
            raise HTTPException(404, "resource not found")
        ensure_state(connection, dashboard)
        row = state_row(connection, dashboard, lock=True)
        active_tabs = row[0] if dashboard.kind == "cost" else row[0] or [DEFAULT_TAB_ID]
        selection_changed = row[5] != chart_selection
        changed = row[0] != active_tabs or row[1] != filters or selection_changed
        if changed:
            row = connection.execute(
                """
                UPDATE analysis_states
                SET active_tabs = %s::jsonb,
                    filters = %s::jsonb,
                    chart_selection = %s::jsonb,
                    superset_filter_state_key = %s,
                    revision = revision + 1,
                    observed_at = now()
                WHERE session_id = %s AND superset_dashboard_id = %s
                RETURNING active_tabs, filters, revision, observed_at,
                          superset_filter_state_key, chart_selection
                """,
                (
                    json.dumps(active_tabs),
                    json.dumps(filters),
                    json.dumps(chart_selection),
                    state_key,
                    dashboard.session_id,
                    dashboard.dashboard_id,
                ),
            ).fetchone()
        elif row[4] != state_key:
            row = connection.execute(
                """
                UPDATE analysis_states
                SET superset_filter_state_key = %s
                WHERE session_id = %s AND superset_dashboard_id = %s
                RETURNING active_tabs, filters, revision, observed_at,
                          superset_filter_state_key, chart_selection
                """,
                (state_key, dashboard.session_id, dashboard.dashboard_id),
            ).fetchone()
        if changed:
            source = "selection" if selection_changed else "filter"
            record_state_change(connection, dashboard, row, source)
            analysis_evidence.invalidate_requests(connection, dashboard)
        connection.execute(
            """
            INSERT INTO superset_state_events (
                event_id,
                session_id,
                superset_dashboard_id,
                method,
                filter_state_key,
                request_hash,
                result_revision
            ) VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (
                uuid4(),
                dashboard.session_id,
                dashboard.dashboard_id,
                method,
                state_key,
                request_hash,
                row[2],
            ),
        )


def apply_chart_query(cookie_id, user_id, dashboard_id, groups, request_sequence=None):
    with bounded_connect(connect)() as connection:
        dashboard = find_relay_dashboard(
            connection, cookie_id, dashboard_id, user_id
        )
        if dashboard is None or dashboard.region_chart_id is None:
            return
        ensure_state(connection, dashboard)
        row = state_row(connection, dashboard, lock=True)
        if request_sequence is not None and not analysis_evidence.latest_request(
            connection, dashboard, dashboard.category_chart_id, request_sequence
        ):
            return
        try:
            values = selection_from_query(row[1], groups)
        except ValueError:
            return
        selection = (
            selection_view(dashboard.region_chart_id, values)
            if values else None
        )
        if row[5] == selection:
            return
        row = connection.execute(
            """
            UPDATE analysis_states
            SET chart_selection = %s::jsonb,
                revision = revision + 1,
                observed_at = now()
            WHERE session_id = %s AND superset_dashboard_id = %s
            RETURNING active_tabs, filters, revision, observed_at,
                      superset_filter_state_key, chart_selection
            """,
            (
                json.dumps(selection),
                dashboard.session_id,
                dashboard.dashboard_id,
            ),
        ).fetchone()
        record_state_change(connection, dashboard, row, "selection")


def apply_tab_state(
    cookie_id, user_id, dashboard_id, target_id, request_hash, browser_event_ms
):
    with connect() as connection:
        dashboard = find_relay_dashboard(
            connection, cookie_id, dashboard_id, user_id
        )
        if dashboard is None:
            raise HTTPException(404, "resource not found")
        mounting = dashboard.kind == "cost" and target_id is None
        allowed_tabs = COST_TABS if dashboard.kind == "cost" else TAB_IDS
        if not mounting and target_id not in allowed_tabs:
            raise HTTPException(422, "tab does not belong to dashboard")
        ensure_state(connection, dashboard)
        row = state_row(connection, dashboard, lock=True)
        if dashboard.kind == "cost":
            # Compare browser event clocks only, never the server observed_at clock.
            latest_ms = connection.execute(
                """SELECT max(browser_event_ms) FROM superset_tab_events
                WHERE session_id=%s AND superset_dashboard_id=%s""",
                (dashboard.session_id, dashboard.dashboard_id),
            ).fetchone()[0]
            if latest_ms is not None and browser_event_ms <= latest_ms:
                return
        active_tabs = [] if mounting else [target_id]
        changed = row[0] != active_tabs
        if changed:
            row = connection.execute(
                """
                UPDATE analysis_states
                SET active_tabs = %s::jsonb,
                    revision = revision + 1,
                    observed_at = now()
                WHERE session_id = %s AND superset_dashboard_id = %s
                RETURNING active_tabs, filters, revision, observed_at,
                          superset_filter_state_key, chart_selection
                """,
                (
                    json.dumps(active_tabs),
                    dashboard.session_id,
                    dashboard.dashboard_id,
                ),
            ).fetchone()
        if changed:
            record_state_change(connection, dashboard, row, "tab")
        connection.execute(
            """
            INSERT INTO superset_tab_events (
                event_id,
                session_id,
                superset_dashboard_id,
                target_id,
                request_hash,
                result_revision,
                browser_event_ms
            ) VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (
                uuid4(),
                dashboard.session_id,
                dashboard.dashboard_id,
                target_id or "",
                request_hash,
                row[2],
                browser_event_ms,
            ),
        )

def upstream_response(status, headers, body):
    response = body if isinstance(body, Response) else Response(content=body, status_code=status)
    for name, value in headers:
        if name.lower() in {"content-type", "location", "set-cookie"}:
            response.headers.append(name, value)
    return response


def control_client():
    return SupersetClient(
        os.environ["SUPERSET_INTERNAL_URL"],
        os.environ["SUPERSET_CONTROL_USERNAME"],
        os.environ["SUPERSET_CONTROL_PASSWORD"],
    ).authenticate()


def workspace_identity(request, workspace_id):
    row = current_session(request)
    if row[2] != workspace_id:
        raise HTTPException(404, "resource not found")
    return row[0], row[1]


def workspace_role(workspace_id):
    roles = {
        "ws_alpha": "TwinBIAlphaAnalyst",
        "ws_beta": "TwinBIUnassigned",
    }
    role = roles.get(workspace_id)
    if role is None:
        raise SourceRejected("workspace_role_missing")
    return role


def source_view(row):
    dataset = None
    if row[9] is not None:
        dataset = {
            "dataset_id": str(row[9]),
            "schema": row[10],
            "table": row[11],
            "superset_dataset_id": row[12],
            "estimated_rows": row[13],
            "relation_bytes": row[14],
            "schema_fingerprint": row[15],
            "column_count": len(row[16]),
        }
    mapping = None
    if row[17] is not None:
        mapping = {
            "mapping_id": row[17],
            "status": row[18],
            "reasons": row[19],
            "company_id": row[20],
            "company_name": row[21],
            "scope_proof": row[22],
            "schema_hash": row[23],
            "module_hash": row[24],
            "view_equivalent": row[25],
            "visible_scope": row[26],
        }
    return {
        "source_id": str(row[0]),
        "kind": row[1],
        "name": row[2],
        "host": row[3],
        "port": row[4],
        "database": row[5],
        "username": row[6],
        "status": row[7],
        "created_at": row[8],
        "dataset": dataset,
        "mapping": mapping,
    }


SOURCE_SELECT = """
    SELECT source.source_id, source.source_kind, source.name, source.host,
           source.port, source.database_name, source.username, source.status,
           source.created_at, dataset.dataset_id, dataset.schema_name,
           dataset.table_name, dataset.superset_dataset_id,
           dataset.relation_estimated_rows, dataset.relation_bytes,
           dataset.schema_fingerprint, dataset.columns_json,
           mapping.mapping_id, mapping.mapping_status, mapping.reasons_json,
           mapping.company_id, mapping.company_name, mapping.scope_proof,
           mapping.schema_hash, mapping.module_hash, mapping.view_equivalent,
           mapping.visible_scope_json
    FROM data_sources AS source
    LEFT JOIN source_datasets AS dataset ON dataset.source_id = source.source_id
    LEFT JOIN odoo_mappings AS mapping ON mapping.source_id = source.source_id
"""


def provision_postgresql(workspace_id, body, source_kind="postgresql"):
    with connect() as connection:
        duplicate = connection.execute(
            "SELECT 1 FROM data_sources WHERE workspace_id = %s AND name = %s",
            (workspace_id, body.name),
        ).fetchone()
    if duplicate:
        raise HTTPException(409, "source name already exists")

    inspection = inspect_postgresql(body)
    source_id, dataset_id = uuid4(), uuid4()
    superset_name = f"twinbi_{workspace_id}_{source_id.hex[:12]}"
    payload = superset_database_payload(
        body,
        inspection["hostaddr"],
        superset_name,
    )
    client = control_client()
    superset_database_id = None
    superset_dataset_id = None
    try:
        client.test_database(payload)
        superset_database_id = client.create_database(payload)["id"]
        client.grant_database(
            "TwinBIControl",
            superset_name,
            superset_database_id,
        )
        if body.schema_name not in client.schemas(superset_database_id):
            raise SourceRejected("schema_not_visible_in_superset")
        table_items = client.tables(superset_database_id, body.schema_name)
        table_names = {
            item.get("value") if isinstance(item, dict) else item
            for item in table_items
        }
        if body.table_name not in table_names:
            raise SourceRejected("table_not_visible_in_superset")
        superset_dataset_id = client.create_dataset(
            superset_database_id,
            body.schema_name,
            body.table_name,
        )["id"]
        client.grant_dataset(
            workspace_role(workspace_id),
            superset_name,
            body.table_name,
            superset_dataset_id,
        )

        with connect() as connection:
            connection.execute(
                """
                INSERT INTO data_sources (
                    source_id, workspace_id, source_kind, name, host, hostaddr,
                    port, database_name, username, encrypted_password, sslmode,
                    superset_database_id, query_principal
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    pgp_sym_encrypt(%s, %s, 'cipher-algo=aes256'), %s, %s, %s
                )
                """,
                (
                    source_id,
                    workspace_id,
                    source_kind,
                    body.name,
                    body.host,
                    inspection["hostaddr"],
                    body.port,
                    body.database,
                    body.username,
                    body.password,
                    os.environ["TWINBI_SOURCE_SECRET"],
                    body.sslmode,
                    superset_database_id,
                    inspection["principal"],
                ),
            )
            connection.execute(
                """
                INSERT INTO source_datasets (
                    dataset_id, source_id, workspace_id, schema_name, table_name,
                    superset_dataset_id, relation_estimated_rows,
                    relation_bytes, schema_fingerprint, columns_json
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                """,
                (
                    dataset_id,
                    source_id,
                    workspace_id,
                    body.schema_name,
                    body.table_name,
                    superset_dataset_id,
                    inspection["estimated_rows"],
                    inspection["relation_bytes"],
                    inspection["schema_fingerprint"],
                    json.dumps(inspection["columns"]),
                ),
            )
            row = connection.execute(
                SOURCE_SELECT + " WHERE source.source_id = %s",
                (source_id,),
            ).fetchone()
        return source_view(row)
    except Exception:
        if superset_dataset_id is not None:
            try:
                client.delete_dataset(superset_dataset_id)
            except SupersetError:
                pass
        if superset_database_id is not None:
            try:
                client.delete_database(superset_database_id)
            except SupersetError:
                pass
        raise


def provision_odoo(workspace_id, body, *, expected_hostaddr=None):
    # Serialize ownership decisions through cleanup across concurrent API workers.
    with connect() as connection:
        locked = connection.execute(
            "SELECT pg_try_advisory_xact_lock(hashtextextended('twinbi:odoo-registration', 0))"
        ).fetchone()[0]
        if not locked:
            raise HTTPException(409, "source registration busy")
        return _provision_odoo(workspace_id, body, expected_hostaddr=expected_hostaddr)


def _provision_odoo(workspace_id, body, *, expected_hostaddr=None):
    attested = recovery_receipt(workspace_id, body.name)
    with connect() as connection:
        duplicate = connection.execute(
            SOURCE_SELECT + " WHERE source.workspace_id = %s AND source.name = %s",
            (workspace_id, body.name),
        ).fetchone()
        if duplicate:
            registered = source_view(duplicate)
            endpoint = connection.execute(
                "SELECT hostaddr, sslmode, query_principal, superset_database_id "
                "FROM data_sources WHERE source_id = %s AND workspace_id = %s",
                (duplicate[0], workspace_id),
            ).fetchone()
            registered.update(workspace_id=workspace_id, hostaddr=str(endpoint[0]), sslmode=endpoint[1],
                              query_principal=endpoint[2], superset_database_id=endpoint[3])
        else:
            registered = attested

    if body.source_id is not None and (not registered or str(body.source_id) != registered.get("source_id")):
        raise SourceRejected("odoo_registration_conflict")
    if registered and (registered.get("kind") != "odoo19" or not registered.get("dataset")):
        raise SourceRejected("odoo_registration_conflict")
    view = COST_VIEW if body.mapping_id == COST_MAPPING else ODOO_VIEW
    if body.table_name != view:
        raise SourceRejected("odoo_registration_conflict")
    if expected_hostaddr is not None and body.mapping_id != COST_MAPPING:
        raise SourceRejected("odoo_cost_dataset_required")
    inspection = inspect_cost_mapping(body, expected_hostaddr=expected_hostaddr) if body.mapping_id == COST_MAPPING else inspect_odoo_mapping(body)
    try:
        source_id = UUID(registered["source_id"]) if registered else uuid4()
    except (KeyError, TypeError, ValueError, AttributeError):
        raise SourceRejected("odoo_registration_conflict") from None
    dataset_id = uuid4() if inspection["status"] == "validated" else None
    superset_name = f"twinbi_{workspace_id}_{source_id.hex[:12]}"
    payload_body = body if dataset_id is not None else body.model_copy(update={"mapping_id": "monthly_net_invoiced_revenue_v1"})
    payload = superset_database_payload(payload_body, inspection["hostaddr"], superset_name)
    client = control_client()
    superset_database_id = None
    superset_dataset_id = None
    reused = registered is not None
    if reused:
        try:
            database = client.get_database(registered["superset_database_id"])
            query_user = {"ws_alpha": "user_alpha", "ws_beta": "user_beta"}.get(workspace_id)
            if not query_user:
                raise SourceRejected("workspace_role_missing")
            dataset = superset_query_client(query_user).get_dataset(registered["dataset"]["superset_dataset_id"])
            source_id, dataset_id = verify_registration(
                registered, workspace_id, body, inspection, database, dataset, payload,
                require_uuids=not duplicate,
            )
            if duplicate and attested:
                attested_ids = verify_registration(
                    attested, workspace_id, body, inspection, database, dataset, payload, require_uuids=True,
                )
                if attested_ids != (source_id, dataset_id):
                    raise SourceRejected("odoo_registration_conflict")
        except (KeyError, TypeError, ValueError, AttributeError):
            raise SourceRejected("odoo_registration_conflict") from None
        client.test_database(payload)
        if duplicate:
            return source_view(duplicate)
        superset_database_id = database["id"]
        superset_dataset_id = dataset["id"]
    elif dataset_id is not None and client.datasets_for_table(view):
        raise HTTPException(409, "dataset already exists without a matching registration")
    try:
        if not reused:
            client.test_database(payload)
            superset_database_id = client.create_database(payload)["id"]
            client.grant_database(
                "TwinBIControl",
                superset_name,
                superset_database_id,
            )
        if dataset_id is not None and not reused:
            if ODOO_SCHEMA not in client.schemas(superset_database_id):
                raise SourceRejected("schema_not_visible_in_superset")
            table_items = client.tables(superset_database_id, ODOO_SCHEMA)
            table_names = {
                item.get("value") if isinstance(item, dict) else item
                for item in table_items
            }
            if view not in table_names:
                raise SourceRejected("table_not_visible_in_superset")
            superset_dataset_id = client.create_dataset(
                superset_database_id,
                ODOO_SCHEMA,
                view,
            )["id"]
            client.grant_dataset(
                workspace_role(workspace_id),
                superset_name,
                view,
                superset_dataset_id,
            )

        with connect() as connection:
            connection.execute(
                """
                INSERT INTO data_sources (
                    source_id, workspace_id, source_kind, name, host, hostaddr,
                    port, database_name, username, encrypted_password, sslmode,
                    superset_database_id, query_principal, status
                ) VALUES (
                    %s, %s, 'odoo19', %s, %s, %s, %s, %s, %s,
                    pgp_sym_encrypt(%s, %s, 'cipher-algo=aes256'), %s, %s, %s, %s
                )
                """,
                (
                    source_id,
                    workspace_id,
                    body.name,
                    body.host,
                    inspection["hostaddr"],
                    body.port,
                    body.database,
                    body.username,
                    body.password,
                    os.environ["TWINBI_SOURCE_SECRET"],
                    body.sslmode,
                    superset_database_id,
                    inspection["principal"],
                    "ready" if dataset_id is not None else "catalog_only",
                ),
            )
            if dataset_id is not None:
                connection.execute(
                    """
                    INSERT INTO source_datasets (
                        dataset_id, source_id, workspace_id, schema_name,
                        table_name, superset_dataset_id, relation_estimated_rows,
                        relation_bytes, schema_fingerprint, columns_json
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                    """,
                    (
                        dataset_id,
                        source_id,
                        workspace_id,
                        ODOO_SCHEMA,
                        view,
                        superset_dataset_id,
                        inspection["estimated_rows"],
                        inspection["relation_bytes"],
                        inspection["dataset_schema_fingerprint"],
                        json.dumps(inspection["columns"]),
                    ),
                )
            connection.execute(
                """
                INSERT INTO odoo_mappings (
                    source_id, dataset_id, workspace_id, mapping_id,
                    mapping_status, reasons_json, company_id, company_name,
                    scope_proof, schema_hash, module_hash, view_equivalent,
                    visible_scope_json
                ) VALUES (
                    %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s,
                    %s, %s::jsonb
                )
                """,
                (
                    source_id,
                    dataset_id,
                    workspace_id,
                    inspection["mapping_id"],
                    inspection["status"],
                    json.dumps(inspection["reasons"]),
                    inspection["company_id"],
                    inspection["company_name"],
                    inspection["scope_proof"],
                    inspection["schema_hash"],
                    inspection["module_hash"],
                    inspection["view_equivalent"],
                    json.dumps(inspection["visible_scope"]),
                ),
            )
            row = connection.execute(
                SOURCE_SELECT + " WHERE source.source_id = %s",
                (source_id,),
            ).fetchone()
        return source_view(row)
    except Exception:
        if superset_dataset_id is not None and not reused:
            try:
                client.delete_dataset(superset_dataset_id)
            except SupersetError:
                pass
        if superset_database_id is not None and not reused:
            try:
                client.delete_database(superset_database_id)
            except SupersetError:
                pass
        raise


def rotate_postgresql(workspace_id, source_id, body):
    try:
        source_id = str(UUID(source_id))
    except ValueError:
        raise HTTPException(404, "resource not found") from None
    with connect() as connection:
        current = connection.execute(
            """
            SELECT source.superset_database_id, dataset.schema_name,
                   dataset.table_name, source.source_kind
            FROM data_sources AS source
            JOIN source_datasets AS dataset ON dataset.source_id = source.source_id
            WHERE source.source_id = %s AND source.workspace_id = %s
            """,
            (source_id, workspace_id),
        ).fetchone()
    if current is None or current[3] != "postgresql":
        raise HTTPException(404, "resource not found")
    if (body.schema_name, body.table_name) != (current[1], current[2]):
        raise HTTPException(422, "dataset selection cannot change during rotation")

    inspection = inspect_postgresql(body)
    superset_name = f"twinbi_{workspace_id}_{UUID(source_id).hex[:12]}"
    payload = superset_database_payload(body, inspection["hostaddr"], superset_name)
    client = control_client()
    client.test_database(payload)
    client.update_database(current[0], payload)
    with connect() as connection:
        connection.execute(
            """
            UPDATE data_sources
            SET name = %s, host = %s, hostaddr = %s, port = %s,
                database_name = %s, username = %s,
                encrypted_password = pgp_sym_encrypt(
                    %s, %s, 'cipher-algo=aes256'
                ), sslmode = %s, query_principal = %s, status = 'ready'
            WHERE source_id = %s AND workspace_id = %s
            """,
            (
                body.name,
                body.host,
                inspection["hostaddr"],
                body.port,
                body.database,
                body.username,
                body.password,
                os.environ["TWINBI_SOURCE_SECRET"],
                body.sslmode,
                inspection["principal"],
                source_id,
                workspace_id,
            ),
        )
        connection.execute(
            """
            UPDATE source_datasets
            SET relation_estimated_rows = %s, relation_bytes = %s,
                schema_fingerprint = %s, columns_json = %s::jsonb
            WHERE source_id = %s
            """,
            (
                inspection["estimated_rows"],
                inspection["relation_bytes"],
                inspection["schema_fingerprint"],
                json.dumps(inspection["columns"]),
                source_id,
            ),
        )
        connection.execute(
            """
            UPDATE workflow_activations AS activation
            SET active = false, updated_at = now()
            FROM source_datasets AS dataset
            WHERE dataset.source_id = %s
              AND activation.dataset_id = dataset.dataset_id
              AND activation.schema_fingerprint <> dataset.schema_fingerprint
            """,
            (source_id,),
        )
        row = connection.execute(
            SOURCE_SELECT + " WHERE source.source_id = %s",
            (source_id,),
        ).fetchone()
    return source_view(row)


def remove_source(workspace_id, source_id):
    try:
        source_id = str(UUID(source_id))
    except ValueError:
        raise HTTPException(404, "resource not found") from None
    with connect() as connection:
        row = connection.execute(
            """
            SELECT source.superset_database_id, dataset.superset_dataset_id,
                   source.source_kind, dataset.schema_name, dataset.table_name
            FROM data_sources AS source
            LEFT JOIN source_datasets AS dataset ON dataset.source_id = source.source_id
            WHERE source.source_id = %s AND source.workspace_id = %s
            """,
            (source_id, workspace_id),
        ).fetchone()
        bound = connection.execute(
            "SELECT 1 FROM workspace_dashboards dashboard "
            "JOIN source_datasets dataset ON dataset.dataset_id = dashboard.dataset_id "
            "WHERE dashboard.workspace_id = %s AND (dashboard.kind = 'cost' "
            "OR dashboard.kind ~ '^cost_archived_[1-9][0-9]*$') "
            "AND dataset.source_id = %s",
            (workspace_id, source_id),
        ).fetchone()
    if row is None:
        raise HTTPException(404, "resource not found")
    if bound:
        raise HTTPException(409, "source_in_use_by_cost_dashboard")
    client = control_client()
    if row[1] is not None:
        client.delete_dataset(row[1])
    client.delete_database(row[0])
    if row[2] == "managed" and row[3] is not None:
        drop_managed_table(row[3], row[4])
    with connect() as connection:
        connection.execute(
            "DELETE FROM data_sources WHERE source_id = %s AND workspace_id = %s",
            (source_id, workspace_id),
        )


def source_http_error(error):
    if isinstance(error, SourceRejected):
        if error.reason == "dataset_not_found":
            status = 404
        elif error.reason in {
            "odoo_registration_conflict",
            "profile_busy",
            "candidate_busy",
            "workflow_busy",
            "workflow_not_activated",
            "workflow_snapshot_changed",
        }:
            status = 409
        elif error.reason == "upload_too_large":
            status = 413
        else:
            status = 422
        return HTTPException(status, error.reason)
    if isinstance(error, SupersetError):
        status = 503 if error.status >= 500 else 422
        return HTTPException(status, f"superset_{error.operation.replace(' ', '_')}")
    return error


@asynccontextmanager
async def lifespan(_: FastAPI):
    origin = urlsplit(os.environ["TWINBI_PUBLIC_ORIGIN"])
    if (
        origin.scheme != "http"
        or origin.hostname not in {"localhost", "127.0.0.1"}
        or origin.path or origin.query or origin.fragment or origin.username
    ):
        raise RuntimeError("local runtime requires an HTTP loopback origin")
    session_secret()
    try:
        subprocess.run([sys.executable, "-c", "from app import migrate; migrate()"],
            cwd=os.path.dirname(__file__), check=True, timeout=60,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        # Worker termination cannot establish whether PostgreSQL committed; never retry automatically.
        raise RuntimeError("startup migration failed; database outcome requires verification") from None
    yield


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def csrf_boundary(request: Request, call_next):
    origin = request.headers.get("origin")
    if origin and origin != os.environ["TWINBI_PUBLIC_ORIGIN"].rstrip("/"):
        return JSONResponse({"detail": "invalid request origin"}, status_code=403)
    if (
        request.url.path.startswith("/api/workspaces/")
        and request.method not in {"GET", "HEAD", "OPTIONS"}
    ):
        try:
            await run_in_threadpool(require_csrf, request)
        except HTTPException as error:
            return JSONResponse({"detail": error.detail}, status_code=error.status_code)
    return await call_next(request)


@app.get("/health")
@app.get("/api/health")
def health():
    with connect() as connection:
        database, migration = connection.execute(
            "SELECT current_database(), max(version) FROM schema_migrations"
        ).fetchone()
    return {
        "status": "ok",
        "version": "0.1.0",
        "database": database,
        "migration": migration,
    }


@app.get("/api/agent/status")
def get_agent_status(request: Request):
    current_session(request)
    return agent_status()


def create_local_session():
    # One operator workspace; only the internal fixture harness can issue others.
    user_id, workspace_id = "user_alpha", "ws_alpha"
    with connect() as connection:
        session_id = uuid4()
        csrf_token = secrets.token_urlsafe(32)
        connection.execute(
            """
            INSERT INTO browser_sessions (
                session_id, user_id, workspace_id, issuer, subject,
                csrf_digest, expires_at
            ) VALUES (%s, %s, %s, %s, %s, %s, now() + interval '8 hours')
            """,
            (
                session_id,
                user_id,
                workspace_id,
                "twinbi-local",
                user_id,
                csrf_digest(csrf_token),
            ),
        )
    return session_row(session_id), csrf_token


@app.get("/api/session")
def get_session(request: Request):
    created = False
    try:
        row = current_session(request)
        csrf_token = request.cookies.get(CSRF_COOKIE_NAME, "")
        if not csrf_token or not hmac.compare_digest(csrf_digest(csrf_token), row[4] or ""):
            raise HTTPException(401, "session expired")
    except HTTPException:
        row, csrf_token = create_local_session()
        created = True
    response = JSONResponse(
        session_content(row, csrf_token),
        headers={"Cache-Control": "no-store"},
    )
    if created:
        set_session_cookies(response, row[0], csrf_token)
        response.delete_cookie("session", path="/")
    return response


@app.get("/session/start")
def start_session(request: Request, next: str = "/chat/"):
    if not next.startswith("/superset/dashboard/") or any(char in next for char in "\\\r\n"):
        next = "/chat/"
    bootstrap = get_session(request)
    response = RedirectResponse(
        next, status_code=303, headers={"Cache-Control": "no-store"}
    )
    for name, value in bootstrap.raw_headers:
        if name == b"set-cookie":
            response.raw_headers.append((name, value))
    return response


@app.post("/api/logout")
def logout(request: Request):
    row = require_csrf(request)
    with connect() as connection:
        connection.execute(
            "UPDATE browser_sessions SET revoked_at = now() WHERE session_id = %s",
            (row[0],),
        )
    response = JSONResponse(
        {"logout_url": "/chat/"},
        headers={"Cache-Control": "no-store"},
    )
    for name in (COOKIE_NAME, CSRF_COOKIE_NAME, "session"):
        response.delete_cookie(name, path="/")
    return response


@app.get("/internal/gateway-auth")
def gateway_auth(request: Request):
    current_session(request)
    return Response(
        status_code=204,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/internal/bi-session")
def bi_session(request: Request):
    row = current_session(request)
    usernames = {"user_alpha": "twinbi_local_alpha", "user_beta": "twinbi_local_beta"}
    if row[1] not in usernames:
        raise HTTPException(403, "identity is not assigned")
    return {"username": usernames[row[1]], "session_id": row[0]}


@app.get("/api/workspaces/{workspace_id}/sources")
def list_sources(request: Request, workspace_id: str):
    workspace_identity(request, workspace_id)
    with connect() as connection:
        rows = connection.execute(
            SOURCE_SELECT
            + " WHERE source.workspace_id = %s ORDER BY source.created_at, source.name",
            (workspace_id,),
        ).fetchall()
    return {"sources": [source_view(row) for row in rows]}


@app.post("/api/workspaces/{workspace_id}/sources/postgresql", status_code=201)
async def create_postgresql_source(
    request: Request,
    workspace_id: str,
    body: PostgresSourceRequest,
):
    workspace_identity(request, workspace_id)
    try:
        return await run_in_threadpool(provision_postgresql, workspace_id, body)
    except (SourceRejected, SupersetError) as error:
        raise source_http_error(error) from None


@app.post("/api/workspaces/{workspace_id}/sources/odoo19", status_code=201)
async def create_odoo_source(
    request: Request,
    workspace_id: str,
    body: OdooSourceRequest,
):
    workspace_identity(request, workspace_id)
    try:
        return await run_in_threadpool(provision_odoo, workspace_id, body)
    except (SourceRejected, SupersetError) as error:
        raise source_http_error(error) from None


@app.post("/api/workspaces/{workspace_id}/uploads", status_code=201)
async def upload_managed_source(request: Request, workspace_id: str):
    workspace_identity(request, workspace_id)
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_UPLOAD_BYTES:
                raise HTTPException(413, "upload_too_large")
        except ValueError:
            raise HTTPException(400, "invalid content length") from None
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "upload_too_large")
    filename = request.query_params.get("filename", "")
    content_type = request.headers.get("content-type", "").split(";", 1)[0]
    try:
        return await run_in_threadpool(
            create_managed_source,
            workspace_id,
            filename,
            content_type,
            bytes(raw),
            PostgresSourceRequest,
            provision_postgresql,
        )
    except (SourceRejected, SupersetError) as error:
        raise source_http_error(error) from None


@app.put("/api/workspaces/{workspace_id}/sources/{source_id}")
async def update_postgresql_source(
    request: Request,
    workspace_id: str,
    source_id: str,
    body: PostgresSourceRequest,
):
    workspace_identity(request, workspace_id)
    try:
        return await run_in_threadpool(
            rotate_postgresql,
            workspace_id,
            source_id,
            body,
        )
    except (SourceRejected, SupersetError) as error:
        raise source_http_error(error) from None


@app.delete(
    "/api/workspaces/{workspace_id}/sources/{source_id}",
    status_code=204,
)
async def delete_source(
    request: Request,
    workspace_id: str,
    source_id: str,
):
    workspace_identity(request, workspace_id)
    try:
        await run_in_threadpool(remove_source, workspace_id, source_id)
    except (SourceRejected, SupersetError) as error:
        raise source_http_error(error) from None
    return Response(status_code=204)


@app.get("/api/workspaces/{workspace_id}/datasets/{dataset_id}/probe")
async def probe_scoped_dataset(
    request: Request,
    workspace_id: str,
    dataset_id: str,
):
    _, user_id = workspace_identity(request, workspace_id)
    try:
        return await run_in_threadpool(
            probe_dataset,
            connect,
            workspace_id,
            dataset_id,
            user_id,
        )
    except (SourceRejected, SupersetError) as error:
        raise source_http_error(error) from None


@app.get("/api/workspaces/{workspace_id}/datasets/{dataset_id}/cost-preview")
async def get_cost_preview(request: Request, workspace_id: str, dataset_id: str):
    _, user_id = workspace_identity(request, workspace_id)
    try:
        return await run_in_threadpool(cost_preview, connect, workspace_id, dataset_id, user_id)
    except (SourceRejected, SupersetError) as error:
        raise source_http_error(error) from None


@app.get("/api/workspaces/{workspace_id}/datasets/{dataset_id}/catalog")
async def get_dataset_catalog(
    request: Request,
    workspace_id: str,
    dataset_id: str,
):
    workspace_identity(request, workspace_id)
    try:
        return await run_in_threadpool(
            catalog_dataset,
            connect,
            workspace_id,
            dataset_id,
        )
    except SourceRejected as error:
        raise source_http_error(error) from None


@app.post("/api/workspaces/{workspace_id}/datasets/{dataset_id}/profile")
async def create_dataset_profile(
    request: Request,
    workspace_id: str,
    dataset_id: str,
):
    _, user_id = workspace_identity(request, workspace_id)
    try:
        return await run_in_threadpool(
            profile_dataset,
            connect,
            workspace_id,
            dataset_id,
            user_id,
        )
    except (SourceRejected, SupersetError) as error:
        raise source_http_error(error) from None


@app.get("/api/workspaces/{workspace_id}/datasets/{dataset_id}/candidates")
async def get_workflow_candidates(
    request: Request,
    workspace_id: str,
    dataset_id: str,
):
    _, user_id = workspace_identity(request, workspace_id)
    try:
        return await run_in_threadpool(
            discover_candidates,
            connect,
            workspace_id,
            dataset_id,
            user_id,
        )
    except (SourceRejected, SupersetError) as error:
        raise source_http_error(error) from None


@app.get("/api/workspaces/{workspace_id}/workflow-activation")
def get_workspace_workflow_activation(request: Request, workspace_id: str):
    workspace_identity(request, workspace_id)
    return {"activation": get_activation(connect, workspace_id)}


@app.post(
    "/api/workspaces/{workspace_id}/datasets/{dataset_id}/workflow-activation"
)
async def create_workflow_activation(
    request: Request,
    workspace_id: str,
    dataset_id: str,
    body: WorkflowActivationRequest,
):
    _, user_id = workspace_identity(request, workspace_id)
    try:
        return await run_in_threadpool(
            activate_workflow,
            connect,
            workspace_id,
            dataset_id,
            body.candidate_id,
            user_id,
        )
    except (SourceRejected, SupersetError) as error:
        raise source_http_error(error) from None


@app.get(
    "/api/workspaces/{workspace_id}/sessions/{session_id}"
    "/dashboards/{dashboard_id}/workflow-runs"
)
def get_workflow_runs(
    request: Request,
    workspace_id: str,
    session_id: str,
    dashboard_id: str,
):
    dashboard = authorize_dashboard(
        request,
        workspace_id,
        session_id,
        dashboard_id,
    )
    return {
        "runs": list_runs(
            connect,
            workspace_id,
            dashboard.session_id,
            dashboard.dashboard_id,
        )
    }


@app.get("/api/workspaces/{workspace_id}/functions")
def get_functions(request: Request, workspace_id: str, dataset_id: UUID | None = None, q: str = "", category: str = ""):
    workspace_identity(request, workspace_id)
    if len(q) > 200 or len(category) > 100:
        raise HTTPException(422, "search too long")
    try:
        return function_catalog(connect, workspace_id, str(dataset_id) if dataset_id else None, q, category)
    except (SourceRejected, SupersetError) as error:
        raise source_http_error(error) from None


@app.get("/api/workspaces/{workspace_id}/workflow-definitions")
def graph_definitions(request: Request, workspace_id: str):
    workspace_identity(request, workspace_id)
    try:
        return graph_runner.definitions(connect, workspace_id)
    except SourceRejected as error:
        raise source_http_error(error) from None


@app.get("/api/workspaces/{workspace_id}/workflow-definitions/{definition_id}")
def graph_definition(request: Request, workspace_id: str, definition_id: UUID):
    workspace_identity(request, workspace_id)
    try:
        return graph_runner.definitions(connect, workspace_id, str(definition_id))
    except SourceRejected as error:
        raise source_http_error(error) from None


@app.post("/api/workspaces/{workspace_id}/workflow-definitions")
def graph_create(request: Request, workspace_id: str, body: GraphDraftRequest):
    workspace_identity(request, workspace_id)
    try:
        return graph_runner.save_draft(connect, workspace_id, body.graph)
    except SourceRejected as error:
        raise source_http_error(error) from None


@app.put("/api/workspaces/{workspace_id}/workflow-definitions/{definition_id}")
def graph_edit(request: Request, workspace_id: str, definition_id: UUID, body: GraphEditRequest):
    workspace_identity(request, workspace_id)
    try:
        return graph_runner.save_draft(connect, workspace_id, body.graph, str(definition_id), body.expected_revision)
    except SourceRejected as error:
        raise source_http_error(error) from None


@app.post("/api/workspaces/{workspace_id}/workflow-definitions/{definition_id}/validate")
async def graph_validate(request: Request, workspace_id: str, definition_id: UUID):
    workspace_identity(request, workspace_id)
    if await request.body() not in (b"", b"{}"):
        raise HTTPException(422, "no configuration accepted")
    try:
        return await run_in_threadpool(graph_runner.inspect_draft, connect, workspace_id, str(definition_id))
    except SourceRejected as error:
        raise source_http_error(error) from None


@app.post("/api/workspaces/{workspace_id}/workflow-definitions/{definition_id}/publish")
def graph_publish(request: Request, workspace_id: str, definition_id: UUID, body: GraphPublishRequest):
    dashboard = authorize_dashboard(request, workspace_id, current_session(request)[0], body.dashboard_id)
    try:
        return graph_runner.publish(connect, dashboard, str(definition_id), body.expected_revision, str(body.test_run_id))
    except SourceRejected as error:
        raise source_http_error(error) from None


@app.get("/api/workspaces/{workspace_id}/datasets/{dataset_id}/workflow-version-activations")
def graph_activations(request: Request, workspace_id: str, dataset_id: UUID):
    workspace_identity(request, workspace_id)
    try:
        return graph_runner.activations(connect, workspace_id, str(dataset_id))
    except SourceRejected as error:
        raise source_http_error(error) from None


@app.post("/api/workspaces/{workspace_id}/datasets/{dataset_id}/workflow-version-activations")
def graph_activate(request: Request, workspace_id: str, dataset_id: UUID, body: GraphActivateRequest):
    dashboard = authorize_dashboard(request, workspace_id, current_session(request)[0], body.dashboard_id)
    try:
        return graph_runner.activate(connect, dashboard, str(dataset_id), str(body.version_id))
    except SourceRejected as error:
        raise source_http_error(error) from None


@app.post("/api/workspaces/{workspace_id}/workflow-version-activations/{activation_id}/deactivate")
def graph_deactivate(request: Request, workspace_id: str, activation_id: UUID, body: GraphRevisionRequest):
    workspace_identity(request, workspace_id)
    try:
        return graph_runner.deactivate(connect, workspace_id, str(activation_id), body.expected_revision)
    except SourceRejected as error:
        raise source_http_error(error) from None


@app.post("/api/workspaces/{workspace_id}/sessions/{session_id}/dashboards/{dashboard_id}/graph-runs")
def graph_start(request: Request, workspace_id: str, session_id: str, dashboard_id: str,
                body: Annotated[GraphDraftStart | GraphPublishedStart, Field(discriminator="mode")]):
    dashboard = authorize_dashboard(request, workspace_id, session_id, dashboard_id)
    try:
        with bounded_connect(connect)() as connection:
            ensure_state(connection, dashboard)
            state = canonical_state(dashboard, state_row(connection, dashboard, lock=True))
        return graph_runner.start(connect, dashboard, state, body.model_dump(mode="json"))
    except (SourceRejected, SupersetError) as error:
        raise source_http_error(error) from None


@app.post("/api/workspaces/{workspace_id}/sessions/{session_id}/dashboards/{dashboard_id}/comparison-draft-runs")
async def comparison_draft_start(request: Request, workspace_id: str, session_id: str, dashboard_id: str,
                                 body: ComparisonDraftStart):
    dashboard = authorize_dashboard(request, workspace_id, session_id, dashboard_id)
    payload = body.model_dump(mode="json")
    try:
        if dashboard.kind != "cost" or str(dashboard.dataset_id) != payload["dataset_id"]:
            raise SourceRejected("graph_dataset_mismatch")
        existing = await run_in_threadpool(graph_runner.comparison_existing, connect, dashboard, payload)
        if existing is not None:
            return existing
        snapshot = await capture_comparison_tools()

        def state_at_admission(connection):
            ensure_state(connection, dashboard)
            return canonical_state(dashboard, state_row(connection, dashboard, lock=True))

        return await run_in_threadpool(
            graph_runner.start, connect, dashboard, None, payload,
            comparison_snapshot=snapshot, state_loader=state_at_admission)
    except (SourceRejected, SupersetError) as error:
        raise source_http_error(error) from None


@app.get("/api/workspaces/{workspace_id}/sessions/{session_id}/dashboards/{dashboard_id}/graph-runs")
def graph_history(request: Request, workspace_id: str, session_id: str, dashboard_id: str):
    dashboard = authorize_dashboard(request, workspace_id, session_id, dashboard_id)
    try:
        return graph_runner.history(connect, dashboard)
    except SourceRejected as error:
        raise source_http_error(error) from None


@app.get("/api/workspaces/{workspace_id}/sessions/{session_id}/dashboards/{dashboard_id}/graph-runs/{run_id}")
def graph_run(request: Request, workspace_id: str, session_id: str, dashboard_id: str, run_id: UUID):
    dashboard = authorize_dashboard(request, workspace_id, session_id, dashboard_id)
    try:
        return graph_runner.history(connect, dashboard, str(run_id))
    except SourceRejected as error:
        raise source_http_error(error) from None


@app.post("/api/workspaces/{workspace_id}/sessions/{session_id}/dashboards/{dashboard_id}/graph-runs/{run_id}/advance")
async def graph_advance(request: Request, workspace_id: str, session_id: str, dashboard_id: str, run_id: UUID, body: GraphRevisionRequest):
    dashboard = authorize_dashboard(request, workspace_id, session_id, dashboard_id)
    try:
        return await graph_runner.advance(connect, dashboard, str(run_id), body.expected_revision)
    except (SourceRejected, SupersetError) as error:
        raise source_http_error(error) from None


@app.post("/api/workspaces/{workspace_id}/sessions/{session_id}/dashboards/{dashboard_id}/graph-runs/{run_id}/resume")
async def graph_resume(request: Request, workspace_id: str, session_id: str, dashboard_id: str, run_id: UUID, body: GraphResumeRequest):
    dashboard = authorize_dashboard(request, workspace_id, session_id, dashboard_id)
    try:
        return await graph_runner.advance(connect, dashboard, str(run_id), body.expected_revision, body.values)
    except (SourceRejected, SupersetError) as error:
        raise source_http_error(error) from None


@app.post("/api/workspaces/{workspace_id}/sessions/{session_id}/dashboards/{dashboard_id}/graph-runs/{run_id}/cancel")
def graph_cancel(request: Request, workspace_id: str, session_id: str, dashboard_id: str, run_id: UUID, body: GraphRevisionRequest):
    dashboard = authorize_dashboard(request, workspace_id, session_id, dashboard_id)
    try:
        return graph_runner.cancel(connect, dashboard, str(run_id), body.expected_revision)
    except SourceRejected as error:
        raise source_http_error(error) from None


@app.post("/api/workspaces/{workspace_id}/sessions/{session_id}/dashboards/{dashboard_id}/graph-runs/{run_id}/retry")
def graph_retry(request: Request, workspace_id: str, session_id: str, dashboard_id: str, run_id: UUID, body: GraphRetryRequest):
    dashboard = authorize_dashboard(request, workspace_id, session_id, dashboard_id)
    try:
        return graph_runner.start(connect, dashboard, None, body.model_dump(mode="json"), retry_of=str(run_id))
    except (SourceRejected, SupersetError) as error:
        raise source_http_error(error) from None


@app.post("/api/workspaces/{workspace_id}/functions/refresh")
async def refresh_functions(request: Request, workspace_id: str):
    workspace_identity(request, workspace_id)
    if await request.body():
        raise HTTPException(422, "refresh does not accept server configuration")
    try:
        return await refresh_catalog(connect)
    except SourceRejected as error:
        raise source_http_error(error) from None


@app.post("/api/workspaces/{workspace_id}/sessions/{session_id}/dashboards/{dashboard_id}/function-runs")
async def create_function_run(request: Request, workspace_id: str, session_id: str, dashboard_id: str, body: FunctionRunRequest):
    dashboard = authorize_dashboard(request, workspace_id, session_id, dashboard_id)
    try:
        with bounded_connect(connect)() as connection:
            ensure_state(connection, dashboard)
            state = canonical_state(dashboard, state_row(connection, dashboard, lock=True))
        return await test_call(connect, dashboard, state, body.server_id, body.tool_name, body.revision, body.arguments)
    except (SourceRejected, SupersetError) as error:
        raise source_http_error(error) from None


@app.get("/api/workspaces/{workspace_id}/sessions/{session_id}/dashboards/{dashboard_id}/function-runs")
def get_function_runs(request: Request, workspace_id: str, session_id: str, dashboard_id: str):
    dashboard = authorize_dashboard(request, workspace_id, session_id, dashboard_id)
    try:
        return read_run(connect, dashboard)
    except SourceRejected as error:
        raise source_http_error(error) from None


@app.get("/api/workspaces/{workspace_id}/sessions/{session_id}/dashboards/{dashboard_id}/cost-runs")
def get_cost_runs(request: Request, workspace_id: str, session_id: str, dashboard_id: str):
    dashboard = authorize_dashboard(request, workspace_id, session_id, dashboard_id)
    if dashboard.kind != "cost":
        raise HTTPException(404, "resource not found")
    return {"runs": list_cost_runs(connect, dashboard)}


@app.get("/api/workspaces/{workspace_id}/sessions/{session_id}/dashboards/{dashboard_id}/evidence")
@app.get("/api/workspaces/{workspace_id}/sessions/{session_id}/dashboards/{dashboard_id}/evidence/{evidence_id}")
def get_analysis_evidence(request: Request, workspace_id: str, session_id: str,
                          dashboard_id: str, evidence_id: UUID | None = None):
    dashboard = authorize_dashboard(request, workspace_id, session_id, dashboard_id)
    try:
        with bounded_connect(connect)() as connection:
            ensure_state(connection, dashboard)
            state = canonical_state(dashboard, state_row(connection, dashboard))
        return analysis_evidence.read(connect, dashboard, state, str(evidence_id) if evidence_id else None)
    except (SourceRejected, SupersetError) as error:
        if isinstance(error, SourceRejected) and error.reason in analysis_evidence.METADATA_ERRORS:
            raise HTTPException(503, "analysis evidence storage degraded") from None
        raise source_http_error(error) from None
    except psycopg.Error:
        raise HTTPException(503, "analysis evidence storage degraded") from None


@app.post("/api/workspaces/{workspace_id}/sessions/{session_id}/dashboards/{dashboard_id}/chat/evidence-turns")
@app.get("/api/workspaces/{workspace_id}/sessions/{session_id}/dashboards/{dashboard_id}/chat/evidence-turns/{turn_id}")
def evidence_chat_turn(request: Request, workspace_id: str, session_id: str, dashboard_id: str,
                       turn_id: UUID | None = None, body: EvidenceChatRequest | None = None):
    dashboard = authorize_dashboard(request, workspace_id, session_id, dashboard_id)
    try:
        with bounded_connect(connect)() as connection:
            ensure_state(connection, dashboard)
            state = canonical_state(dashboard, state_row(connection, dashboard, lock=True))
        if request.method == "POST":
            if body is None:
                raise HTTPException(422, "typed_intent_required")
            return evidence_retrieval.create(connect, dashboard, state, body.model_dump(mode="json"))
        return evidence_retrieval.get(connect, dashboard, state, str(turn_id))
    except (SourceRejected, SupersetError) as error:
        if isinstance(error, SourceRejected) and error.reason in analysis_evidence.METADATA_ERRORS:
            raise HTTPException(503, "analysis evidence storage degraded") from None
        raise source_http_error(error) from None
    except psycopg.Error:
        raise HTTPException(503, "analysis evidence storage degraded") from None


@app.post("/api/workspaces/{workspace_id}/sessions/{session_id}/dashboards/{dashboard_id}/chat/context-turns")
async def context_chat_turn(request: Request, workspace_id: str, session_id: str, dashboard_id: str,
                            body: ResolverChatRequest):
    dashboard = authorize_dashboard(request, workspace_id, session_id, dashboard_id)
    try:
        with bounded_connect(connect)() as connection:
            ensure_state(connection, dashboard)
            state = canonical_state(dashboard, state_row(connection, dashboard, lock=True))
            turn_id, claimed, request_hash = context_resolver.reserve(connection, dashboard, state, body.model_dump(mode="json"))
        if not claimed:
            return await run_in_threadpool(evidence_retrieval.get, connect, dashboard, state, turn_id)
        return await context_resolver.resolve(connect, dashboard, state, body.model_dump(mode="json"), turn_id, request_hash)
    except (SourceRejected, SupersetError) as error:
        if isinstance(error, SourceRejected) and error.reason in analysis_evidence.METADATA_ERRORS:
            raise HTTPException(503, "analysis evidence storage degraded") from None
        raise source_http_error(error) from None
    except psycopg.Error:
        raise HTTPException(503, "analysis evidence storage degraded") from None


@app.post("/api/workspaces/{workspace_id}/sessions/{session_id}/dashboards/{dashboard_id}/cost-runs")
def create_cost_run(request: Request, workspace_id: str, session_id: str, dashboard_id: str, body: CostRunRequest):
    dashboard = authorize_dashboard(request, workspace_id, session_id, dashboard_id)
    with connect() as connection:
        ensure_state(connection, dashboard)
        state = canonical_state(dashboard, state_row(connection, dashboard, lock=True))
    try:
        return run_cost(connect, dashboard, state, body.parent_run_id)
    except (SourceRejected, SupersetError) as error:
        raise source_http_error(error) from None


@app.post(
    "/api/workspaces/{workspace_id}/sessions/{session_id}"
    "/dashboards/{dashboard_id}/workflow-runs"
)
async def create_workflow_run(
    request: Request,
    workspace_id: str,
    session_id: str,
    dashboard_id: str,
):
    if await request.body():
        raise HTTPException(422, "workflow run does not accept input")
    dashboard = authorize_dashboard(
        request,
        workspace_id,
        session_id,
        dashboard_id,
    )
    if dashboard.kind != "mini_erp":
        raise HTTPException(422, "use explicit cost test-run")
    with connect() as connection:
        ensure_state(connection, dashboard)
        state = canonical_state(dashboard, state_row(connection, dashboard))
    try:
        return await run_in_threadpool(
            run_workflow,
            connect,
            workspace_id,
            dashboard.user_id,
            dashboard.session_id,
            dashboard.dashboard_id,
            state,
        )
    except (SourceRejected, SupersetError) as error:
        raise source_http_error(error) from None


@app.get(
    "/api/workspaces/{workspace_id}/sessions/{session_id}"
    "/dashboards/{dashboard_id}/state"
)
def get_state(
    request: Request,
    workspace_id: str,
    session_id: str,
    dashboard_id: str,
):
    dashboard = authorize_dashboard(request, workspace_id, session_id, dashboard_id)
    with connect() as connection:
        ensure_state(connection, dashboard)
        row = state_row(connection, dashboard)
    return canonical_state(dashboard, row)


@app.get(
    "/api/workspaces/{workspace_id}/sessions/{session_id}"
    "/dashboards/{dashboard_id}/state/events"
)
async def stream_state_events(
    request: Request,
    workspace_id: str,
    session_id: str,
    dashboard_id: str,
):
    dashboard = authorize_dashboard(
        request, workspace_id, session_id, dashboard_id
    )

    async def events():
        state, _ = await run_in_threadpool(stream_state, dashboard)
        if state is None:
            return
        revision = state["revision"]
        yield state_event(state, "snapshot")
        heartbeat_at = asyncio.get_running_loop().time()
        while True:
            await asyncio.sleep(0.25)
            state, source = await run_in_threadpool(stream_state, dashboard)
            if state is None:
                return
            if state["revision"] != revision:
                revision = state["revision"]
                yield state_event(state, source)
                heartbeat_at = asyncio.get_running_loop().time()
            elif asyncio.get_running_loop().time() - heartbeat_at >= 15:
                yield ": keepalive\n\n"
                heartbeat_at = asyncio.get_running_loop().time()

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.get(
    "/api/workspaces/{workspace_id}/sessions/{session_id}"
    "/dashboards/{dashboard_id}/chat/turns"
)
def list_chat_turns(
    request: Request,
    workspace_id: str,
    session_id: str,
    dashboard_id: str,
):
    dashboard = authorize_dashboard(
        request, workspace_id, session_id, dashboard_id
    )
    with connect() as connection:
        ensure_state(connection, dashboard)
        rows = connection.execute(
            """
            SELECT * FROM (
                SELECT turn_id, user_message, assistant_message,
                       analysis_state, state_revision, workflow_run_id,
                       agent_json, created_at
                FROM chat_turns
                WHERE session_id = %s AND superset_dashboard_id = %s
                ORDER BY created_at DESC, turn_id DESC
                LIMIT 100
            ) AS recent
            ORDER BY created_at, turn_id
            """,
            (dashboard.session_id, dashboard.dashboard_id),
        ).fetchall()
    turns = [chat_turn(row) for row in rows]
    with bounded_connect(connect)() as connection:
        metadata = workflow_chat.history_metadata(connection, dashboard, [t["turn_id"] for t in turns])
    for turn in turns:
        turn["workflow"] = metadata.get(turn["turn_id"])
    try:
        with bounded_connect(connect)() as connection:
            state = canonical_state(dashboard, state_row(connection, dashboard))
        evidence = evidence_retrieval.history(connect, dashboard, state, [t["turn_id"] for t in turns])
        for turn in turns:
            turn["evidence"] = evidence.get(turn["turn_id"])
    except (SourceRejected, SupersetError) as error:
        if isinstance(error, SourceRejected) and error.reason in analysis_evidence.METADATA_ERRORS:
            raise HTTPException(503, "analysis evidence storage degraded") from None
        raise source_http_error(error) from None
    except psycopg.Error:
        raise HTTPException(503, "analysis evidence storage degraded") from None
    return {"turns": turns}


@app.post(
    "/api/workspaces/{workspace_id}/sessions/{session_id}/dashboards/{dashboard_id}/chat/workflow-turns"
)
def create_workflow_chat(
    request: Request,
    workspace_id: str,
    session_id: str,
    dashboard_id: str,
    body: WorkflowChatRequest,
):
    dashboard = authorize_dashboard(request, workspace_id, session_id, dashboard_id)
    try:
        if body.evidence_turn_id is not None:
            with bounded_connect(connect)() as connection:
                workflow_chat.period_anchor(connection, dashboard, str(body.evidence_turn_id))
            analysis_evidence.live_binding(connect, dashboard)
        with bounded_connect(connect)() as connection:
            connection.execute("SELECT 1 FROM browser_sessions WHERE session_id=%s FOR UPDATE", (dashboard.session_id,))
            ensure_state(connection, dashboard)
            state = canonical_state(
                dashboard, state_row(connection, dashboard, lock=True)
            )
            return workflow_chat.create(
                connection, dashboard, state, body.model_dump(mode="json")
            )
    except (SourceRejected, SupersetError) as error:
        raise source_http_error(error) from None


@app.get(
    "/api/workspaces/{workspace_id}/sessions/{session_id}/dashboards/{dashboard_id}/chat/workflow-options"
)
def workflow_chat_options(
    request: Request, workspace_id: str, session_id: str, dashboard_id: str,
    evidence_turn_id: UUID | None = None,
):
    dashboard = authorize_dashboard(request, workspace_id, session_id, dashboard_id)
    try:
        if evidence_turn_id is not None:
            with bounded_connect(connect)() as connection:
                workflow_chat.period_anchor(connection, dashboard, str(evidence_turn_id))
            analysis_evidence.live_binding(connect, dashboard)
        with bounded_connect(connect)() as connection:
            return {"choices": workflow_chat.choices(connection, dashboard,
                str(evidence_turn_id) if evidence_turn_id else None)}
    except (SourceRejected, SupersetError) as error:
        raise source_http_error(error) from None


@app.get(
    "/api/workspaces/{workspace_id}/sessions/{session_id}/dashboards/{dashboard_id}/chat/workflow-turns/{turn_id}"
)
def get_workflow_chat(
    request: Request,
    workspace_id: str,
    session_id: str,
    dashboard_id: str,
    turn_id: UUID,
):
    dashboard = authorize_dashboard(request, workspace_id, session_id, dashboard_id)
    try:
        return workflow_chat.get(connect, dashboard, str(turn_id))
    except SourceRejected as error:
        raise source_http_error(error) from None


@app.post(
    "/api/workspaces/{workspace_id}/sessions/{session_id}/dashboards/{dashboard_id}/chat/workflow-turns/{turn_id}/step"
)
async def step_workflow_chat(
    request: Request,
    workspace_id: str,
    session_id: str,
    dashboard_id: str,
    turn_id: UUID,
    body: WorkflowChatStep,
):
    dashboard = authorize_dashboard(request, workspace_id, session_id, dashboard_id)
    try:
        return await workflow_chat.step(
            connect,
            dashboard,
            str(turn_id),
            body.expected_revision,
            body.values,
            body.graph_revision,
            body.approve,
        )
    except (SourceRejected, SupersetError) as error:
        raise source_http_error(error) from None


@app.post(
    "/api/workspaces/{workspace_id}/sessions/{session_id}/dashboards/{dashboard_id}/chat/workflow-turns/{turn_id}/cancel"
)
def cancel_workflow_chat(
    request: Request,
    workspace_id: str,
    session_id: str,
    dashboard_id: str,
    turn_id: UUID,
    body: GraphRevisionRequest,
):
    dashboard = authorize_dashboard(request, workspace_id, session_id, dashboard_id)
    try:
        return workflow_chat.cancel(
            connect, dashboard, str(turn_id), body.expected_revision
        )
    except SourceRejected as error:
        raise source_http_error(error) from None


@app.post(
    "/api/workspaces/{workspace_id}/sessions/{session_id}"
    "/dashboards/{dashboard_id}/chat/turns"
)
def create_chat_turn(
    request: Request,
    workspace_id: str,
    session_id: str,
    dashboard_id: str,
    body: ChatMessageRequest,
):
    dashboard = authorize_dashboard(
        request, workspace_id, session_id, dashboard_id
    )
    with connect() as connection:
        current = find_owned_dashboard(
            connection,
            dashboard.session_id,
            workspace_id,
            session_id,
            dashboard_id,
        )
        if current is None:
            raise HTTPException(404, "resource not found")
        ensure_state(connection, current)
        row = state_row(connection, current, lock=True)
        state = canonical_state(current, row)
    activation = get_activation(connect, workspace_id)
    run = None
    if dashboard.kind == "cost":
        assistant_message = "현재 원가 BI 범위에 질문을 저장했습니다. 아래 현재 BI 범위 원가 요약을 사용해 주세요. 자연어 원가 분석은 아직 지원하지 않습니다."
        agent = {"model_called": False, "decision": "cost_test_run_required"}
    elif activation is None:
        assistant_message = (
            f"질문을 BI revision {state['revision']} 상태에 고정했습니다. "
            "먼저 Data sources에서 region별 revenue workflow를 활성화해 주세요."
        )
        agent = {
            "agent_contract_version": AGENT_CONTRACT,
            "provider": "llama.cpp",
            "protocol": "openai-compatible-chat-completions",
            "model": "twinbi-local",
            "local": True,
            "model_called": False,
            "decision": "workflow_not_activated",
        }
    else:
        try:
            action, agent = route_question(body.message)
        except AgentUnavailable as error:
            agent = error.evidence or {
                "agent_contract_version": AGENT_CONTRACT,
                "provider": "llama.cpp",
                "protocol": "openai-compatible-chat-completions",
                "model": "twinbi-local",
                "local": True,
                "model_called": False,
                "decision": "model_error",
                "error": error.reason,
            }
            assistant_message = (
                "로컬 llama.cpp Agent에 연결할 수 없어 질문을 실행하지 않았습니다. "
                f"오류 코드는 {error.reason}입니다."
            )
        else:
            if action == "run_workflow":
                try:
                    run = run_workflow(
                        connect,
                        workspace_id,
                        current.user_id,
                        current.session_id,
                        current.dashboard_id,
                        state,
                    )
                    assistant_message = result_answer(run)
                    agent["workflow_run_id"] = run["run_id"]
                except (SourceRejected, SupersetError) as error:
                    code = (
                        error.reason
                        if isinstance(error, SourceRejected)
                        else "superset_query_failed"
                    )
                    agent["decision"] = "workflow_error"
                    agent["error"] = code
                    assistant_message = (
                        "활성 workflow 실행에 실패했으며 결과를 만들지 않았습니다. "
                        f"오류 코드는 {code}입니다."
                    )
            elif action == "clarify":
                assistant_message = (
                    "지역별 매출 순위를 묻는 질문인지 확인해 주세요. "
                    "현재 Agent가 실행할 수 있는 것은 활성화된 workflow 하나입니다."
                )
            else:
                assistant_message = (
                    "현재 활성 workflow는 region별 revenue 순위뿐이라 "
                    "이 질문에는 데이터 답변을 만들 수 없습니다."
                )

    with connect() as connection:
        created = connection.execute(
            """
            INSERT INTO chat_turns (
                turn_id,
                session_id,
                superset_dashboard_id,
                user_message,
                assistant_message,
                analysis_state,
                state_revision,
                workflow_run_id,
                agent_json
            ) VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s::jsonb)
            RETURNING turn_id, user_message, assistant_message,
                      analysis_state, state_revision, workflow_run_id,
                      agent_json, created_at
            """,
            (
                uuid4(),
                current.session_id,
                current.dashboard_id,
                body.message,
                assistant_message,
                json.dumps(state),
                state["revision"],
                run["run_id"] if run else None,
                json.dumps(agent),
            ),
        ).fetchone()
    return chat_turn(created)


def filter_state_upstream_query(query, dashboard):
    tabs = parse_qs(query, keep_blank_values=True).get("tab_id", [])
    if not tabs:
        return query
    if len(tabs) != 1 or not 1 <= len(tabs[0]) <= 128:
        raise HTTPException(422, "invalid Superset browser tab")
    context = json.dumps([
        "twinbi-filter-context-v1", dashboard.workspace_id, dashboard.user_id,
        dashboard.session_id, dashboard.dashboard_id, tabs[0],
    ], separators=(",", ":"), ensure_ascii=True)
    # Superset uses this query string as a cache key, without bounded-int conversion.
    tab = str((1 << 256) | int.from_bytes(hashlib.sha256(context.encode()).digest(), "big"))
    return "&".join(
        part.partition("=")[0] + "=" + tab
        if "tab_id" in parse_qs(part, keep_blank_values=True) else part
        for part in query.split("&")
    )


async def relay_filter_state(
    request: Request,
    dashboard_id: str,
    method: Literal["POST", "PUT"],
    path_key: str | None = None,
):
    expected_origin = os.environ["TWINBI_PUBLIC_ORIGIN"].rstrip("/")
    if request.headers.get("origin") != expected_origin:
        raise HTTPException(403, "invalid request origin")
    if request.headers.get("content-type", "").split(";", 1)[0] != "application/json":
        raise HTTPException(415, "application/json required")

    identity = current_session(request)
    cookie_id, user_id = identity[0], identity[1]
    with connect() as connection:
        dashboard = find_relay_dashboard(
            connection, cookie_id, dashboard_id, user_id
        )
        if dashboard is None:
            raise HTTPException(404, "resource not found")
        if method == "PUT":
            require_owned_filter_key(connection, dashboard, path_key)

    raw_body = await request.body()
    if len(raw_body) > MAX_STATE_BODY:
        raise HTTPException(413, "state body exceeds 64 KiB")
    state_body = invalid_body(SupersetFilterState, raw_body)
    if dashboard.kind == "cost":
        try:
            await run_in_threadpool(verify_binding, connect, dashboard, False)
            filters, chart_selection = normalize_cost_mask(state_body.value, request.query_params.get("tab_id"))
        except (SourceRejected, SupersetError) as error:
            raise source_http_error(error) from None
    else:
        filters, chart_selection = normalize_superset_state(
            state_body, request.query_params.get("tab_id"), dashboard.region_chart_id,
        )

    upstream_path = request.url.path
    upstream_query = filter_state_upstream_query(request.url.query, dashboard)
    if upstream_query:
        upstream_path += f"?{upstream_query}"
    status, headers, response_body = await run_in_threadpool(
        forward_superset_request,
        method,
        upstream_path,
        raw_body,
        request.headers,
    )
    if not 200 <= status < 300:
        return upstream_response(status, headers, response_body)

    state_key = filter_state_key("POST", None, response_body)
    if method == "PUT" and state_key != path_key:
        raise HTTPException(409, "filter context changed; reopen the BI link")
    request_hash = hashlib.sha256(raw_body).hexdigest()
    try:
        await run_in_threadpool(
            apply_filter_state,
            cookie_id,
            user_id,
            dashboard.dashboard_id,
            method,
            state_key,
            filters,
            chart_selection,
            request_hash,
        )
    except (psycopg.Error, SourceRejected):
        raise HTTPException(503, "state bridge degraded") from None
    if method == "PUT":
        # Superset 6.1's frontend reads message while its API returns key.
        response_body = json.dumps({**json.loads(response_body), "message": state_key}).encode()
    return upstream_response(status, headers, response_body)


@app.post("/api/v1/chart/data")
async def relay_chart_data(request: Request):
    if request.headers.get("content-type", "").split(";", 1)[0] != "application/json":
        raise HTTPException(415, "application/json required")

    identity = current_session(request)
    cookie_id, user_id = identity[0], identity[1]
    raw_body = await request.body()
    if len(raw_body) > MAX_CHART_BODY:
        raise HTTPException(413, "chart request exceeds 1 MiB")

    dashboard = None
    dashboard_id = request.query_params.get("dashboard_id")
    if dashboard_id is not None:
        with connect() as connection:
            dashboard = find_relay_dashboard(
                connection, cookie_id, dashboard_id, user_id
            )
    groups = (
        chart_query_filter_groups(raw_body, dashboard)
        if dashboard is not None else None
    )
    pin, request_sequence = None, None
    query_client = None
    def request_query_client():
        nonlocal query_client
        if query_client is None:
            query_client = superset_query_client(user_id)
        return query_client
    query_client_factory = request_query_client if dashboard is not None and dashboard.kind == "mini_erp" else None
    if dashboard is not None:
        try:
            with bounded_connect(connect)() as connection:
                ensure_state(connection, dashboard)
                state = canonical_state(dashboard, state_row(connection, dashboard, lock=True))
                if groups is not None:
                    request_sequence = analysis_evidence.start_request(
                        connection, dashboard, dashboard.category_chart_id)
            pin = await run_in_threadpool(analysis_evidence.prepare, connect, dashboard, raw_body, state,
                                         query_client_factory=query_client_factory)
        except (SourceRejected, SupersetError) as error:
            if isinstance(error, SourceRejected) and error.reason in analysis_evidence.METADATA_ERRORS:
                raise HTTPException(503, "analysis evidence storage degraded") from None
            pin = None
        except psycopg.Error:
            raise HTTPException(503, "analysis evidence storage degraded") from None

    upstream_path = request.url.path
    if request.url.query:
        upstream_path += f"?{request.url.query}"
    status, headers, response_body = await run_in_threadpool(
        forward_superset_request,
        "POST",
        upstream_path,
        raw_body,
        request.headers,
        MAX_CHART_BODY,
    )
    admission = "unsupported_or_invalid"
    json_response = [value.split(";", 1)[0].strip().lower() for name, value in headers
                     if name.lower() == "content-type"] == ["application/json"]
    if status == 200 and json_response and pin is not None:
        if isinstance(response_body, bytes):
            try:
                admission = await run_in_threadpool(analysis_evidence.admit, connect, dashboard, pin, response_body,
                                                   query_client_factory=query_client_factory)
            except (SourceRejected, SupersetError) as error:
                if isinstance(error, SourceRejected) and error.reason in analysis_evidence.METADATA_ERRORS:
                    raise HTTPException(503, "analysis evidence storage degraded") from None
                raise source_http_error(error) from None
            except psycopg.Error:
                raise HTTPException(503, "analysis evidence storage degraded") from None
        else:
            admission = "response_too_large"
    selection_valid = (status == 200 and json_response and isinstance(response_body, bytes)
        and analysis_evidence.successful_response(response_body)
        and (pin is None or admission == "accepted"))
    if groups is None or not selection_valid:
        response = upstream_response(status, headers, response_body)
        response.headers["X-TwinBI-Evidence"] = admission
        return response
    try:
        await run_in_threadpool(
            apply_chart_query,
            cookie_id,
            user_id,
            dashboard.dashboard_id,
            groups,
            request_sequence,
        )
    except (psycopg.Error, SourceRejected):
        raise HTTPException(503, "state bridge degraded") from None
    response = upstream_response(status, headers, response_body)
    response.headers["X-TwinBI-Evidence"] = admission
    return response


@app.post("/superset/log/")
async def relay_superset_log(request: Request):
    expected_origin = os.environ["TWINBI_PUBLIC_ORIGIN"].rstrip("/")
    if request.headers.get("origin") != expected_origin:
        raise HTTPException(403, "invalid request origin")
    content_type = request.headers.get("content-type", "").split(";", 1)[0]
    if content_type not in {
        "application/x-www-form-urlencoded",
        "multipart/form-data",
    }:
        raise HTTPException(415, "form body required")

    identity = current_session(request)
    cookie_id, user_id = identity[0], identity[1]

    raw_body = await request.body()
    if len(raw_body) > MAX_STATE_BODY:
        raise HTTPException(413, "event body exceeds 64 KiB")
    selected = (
        selected_dashboard_tab(raw_body, request.headers["content-type"])
        if request.query_params.get("explode") == "events"
        else None
    )
    if selected:
        dashboard_id, target_id, browser_event_ms = selected
        with connect() as connection:
            dashboard = find_relay_dashboard(
                connection, cookie_id, dashboard_id, user_id
            )
        if dashboard is None:
            raise HTTPException(404, "resource not found")
        if target_id is None and dashboard.kind != "cost":
            selected = None
        elif dashboard.kind == "cost" and browser_event_ms is None:
            raise HTTPException(422, "cost tab event requires browser timestamp")
        elif target_id is not None and target_id not in (
            COST_TABS if dashboard.kind == "cost" else TAB_IDS
        ):
            raise HTTPException(422, "tab does not belong to dashboard")
        if dashboard.kind == "cost":
            try:
                await run_in_threadpool(verify_binding, connect, dashboard, False)
            except (SourceRejected, SupersetError) as error:
                raise source_http_error(error) from None

    upstream_path = request.url.path
    if request.url.query:
        upstream_path += f"?{request.url.query}"
    status, headers, response_body = await run_in_threadpool(
        forward_superset_request,
        "POST",
        upstream_path,
        raw_body,
        request.headers,
    )
    if not 200 <= status < 300 or selected is None:
        return upstream_response(status, headers, response_body)

    try:
        await run_in_threadpool(
            apply_tab_state,
            cookie_id,
            user_id,
            dashboard_id,
            target_id,
            hashlib.sha256(raw_body).hexdigest(),
            browser_event_ms,
        )
    except psycopg.Error:
        raise HTTPException(503, "state bridge degraded") from None
    return upstream_response(status, headers, response_body)


@app.post("/api/v1/dashboard/{dashboard_id}/filter_state")
async def create_filter_state(
    request: Request,
    dashboard_id: str,
):
    return await relay_filter_state(request, dashboard_id, "POST")


@app.get("/api/v1/dashboard/{dashboard_id}/filter_state/{state_key}")
async def read_filter_state(request: Request, dashboard_id: str, state_key: str):
    identity = current_session(request)
    with connect() as connection:
        dashboard = find_relay_dashboard(
            connection, identity[0], dashboard_id, identity[1]
        )
        if dashboard is None:
            raise HTTPException(404, "resource not found")
        require_owned_filter_key(connection, dashboard, state_key)
    if dashboard.kind == "cost":
        try:
            await run_in_threadpool(verify_binding, connect, dashboard, False)
        except (SourceRejected, SupersetError) as error:
            raise source_http_error(error) from None
    # Reload reads only its issued key. The browser's subsequent POST synchronizes
    # canonical state; GET must not append events or advance the revision.
    status, headers, body = await run_in_threadpool(
        forward_superset_request, "GET", request.url.path, b"", request.headers
    )
    return upstream_response(status, headers, body)


@app.put("/api/v1/dashboard/{dashboard_id}/filter_state/{state_key}")
async def update_filter_state(
    request: Request,
    dashboard_id: str,
    state_key: str,
):
    return await relay_filter_state(
        request,
        dashboard_id,
        "PUT",
        state_key,
    )
