"""Approved catalog and one scoped MCP call; no graph, model or external server."""

from contextlib import asynccontextmanager, contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import sys
from threading import Event
from uuid import uuid4

import anyio
import psycopg
from mcp import Client
from mcp.client.stdio import StdioServerParameters, stdio_client

from analysis_scope import find_owned_dashboard
from cost_context import POLICY, margin_comparison, unit_cost_period_comparison, run_cost, verify_binding
from mcp_contract import (
    APPROVED,
    SERVER_ID,
    PROTOCOL,
    SDK_VERSION,
    MAX_BYTES,
    TIMEOUT_SECONDS,
    build_pin,
    digest,
    encoded,
    revision,
    validate_value,
)
from postgres_source import SourceRejected
from scoped_query import load_dataset, source_connection
from workflow_runtime import activation_pin, get_activation, run_workflow
from workflow_store import check_call as check_graph_call
import scoped_comparison

CHILD_ENV = {
    "DB_HOST",
    "DB_NAME",
    "DB_USER",
    "DB_PASSWORD",
    "TWINBI_SOURCE_SECRET",
    "TWINBI_SOURCE_POLICY_DIR",
    "TWINBI_SOURCE_PROFILE",
    "TWINBI_ODOO_COST_MAPPING_DIR",
    "SUPERSET_INTERNAL_URL",
    "SUPERSET_QUERY_PASSWORD",
}
PUBLIC_TOOL_ERRORS = {
    "graph_scope_revoked",
    "comparison_scope_invalid_or_expired",
    "comparison_draft_only",
    "comparison_capture_failed",
    "mcp_metadata_busy",
    "mcp_metadata_unavailable",
    "mcp_scope_invalid",
    "mcp_scope_expired_or_consumed",
    "mcp_scope_mismatch",
    "mcp_scope_revoked",
    "mcp_tool_not_approved",
    "mcp_tool_unavailable_or_changed",
    "mcp_input_schema_invalid",
    "mcp_output_schema_invalid",
    "cost_dashboard_required",
    "cost_binding_changed",
    "cost_binding_invalid",
    "cost_parent_not_found",
    "cost_summary_scope_changed",
    "cost_summary_reference_changed",
    "cost_period_basis_invalid",
    "cost_period_missing_provenance",
    "cost_needs_data_complete_product_month",
    "cost_needs_input_one_complete_month",
    "cost_needs_input_supported_month",
    "cost_product_unsupported",
    "cost_state_unsupported",
    "workflow_not_activated",
    "workflow_snapshot_changed",
    "workflow_source_changed",
    "workflow_busy",
    "workflow_query_budget_exceeded",
    "workflow_result_budget_exceeded",
    "relation_budget_exceeded",
    "profile_busy",
    "source_address_changed",
    "source_policy_invalid",
    "host_not_allowed",
    "address_not_allowed",
    "query_connection_failed",
}

METADATA_CLEANUP_SECONDS = 8
ACTIVE_TIMEOUT_SECONDS = 40
STDIO_CLEANUP_SECONDS = 6.5  # Pinned SDK: flush .5 + stdin 2 + SIGTERM 2 + reap 2.


def bounded_connect(app_connect):
    """W2 metadata only; reused helpers receive this same connection factory."""
    if getattr(app_connect, "_mcp_bounded", False):
        return app_connect

    @contextmanager
    def connection():
        try:
            with app_connect() as database:
                database.execute("SET LOCAL statement_timeout = '1s'")
                database.execute("SET LOCAL lock_timeout = '500ms'")
                yield database
        except (psycopg.errors.QueryCanceled, psycopg.errors.LockNotAvailable):
            raise SourceRejected("mcp_metadata_busy") from None
        except psycopg.OperationalError:
            raise SourceRejected("mcp_metadata_unavailable") from None

    connection._mcp_bounded = True
    return connection


def public_tool_error(value):
    return (
        value
        if isinstance(value, str) and value in PUBLIC_TOOL_ERRORS
        else "mcp_tool_error"
    )


def failure_reason(error):
    if isinstance(error, SourceRejected):
        return error.reason
    if isinstance(error, TimeoutError):
        return "mcp_timeout"
    if isinstance(error, BaseExceptionGroup):
        reasons = [failure_reason(item) for item in error.exceptions]
        return next(
            (reason for reason in reasons if reason != "mcp_protocol_failed"),
            "mcp_protocol_failed",
        )
    return "mcp_protocol_failed"


MIGRATIONS = (
    """CREATE TABLE IF NOT EXISTS mcp_descriptors (
        server_id text NOT NULL, tool_name text NOT NULL, revision text NOT NULL,
        descriptor_json jsonb NOT NULL, approved boolean NOT NULL,
        available boolean NOT NULL, build_pin text NOT NULL,
        captured_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (server_id,tool_name,revision))""",
    """CREATE TABLE IF NOT EXISTS mcp_catalog_status (
        server_id text PRIMARY KEY, refreshed_at timestamptz,
        error text, protocol text, pages integer)""",
    """CREATE TABLE IF NOT EXISTS mcp_function_runs (
        run_id uuid PRIMARY KEY, session_id uuid NOT NULL, superset_dashboard_id bigint NOT NULL,
        server_id text NOT NULL, tool_name text NOT NULL, revision text NOT NULL,
        build_pin text NOT NULL, scope_json jsonb NOT NULL, arguments_json jsonb NOT NULL,
        grant_hash text NOT NULL UNIQUE, expires_at timestamptz NOT NULL,
        claimed_at timestamptz, status text NOT NULL DEFAULT 'running',
        result_json jsonb, error text, created_at timestamptz NOT NULL DEFAULT now(),
        finished_at timestamptz,
        FOREIGN KEY (session_id,superset_dashboard_id)
            REFERENCES analysis_states(session_id,superset_dashboard_id))""",
    "ALTER TABLE mcp_function_runs ADD COLUMN IF NOT EXISTS native_run_id uuid",
)


@asynccontextmanager
async def server_client():
    params = StdioServerParameters(
        command=sys.executable,
        args=[str(Path(__file__).with_name("mcp_server.py"))],
        env={key: value for key, value in os.environ.items() if key in CHILD_ENV},
        cwd=str(Path(__file__).parent),
    )
    # SDK inherits only HOME/LOGNAME/PATH/SHELL/TERM/USER in addition to this set.
    # No stderr/tool exception text crosses into public API or persistent evidence.
    with open(os.devnull, "w") as errors:
        async with Client(
            stdio_client(params, errlog=errors),
            mode="legacy",
            cache=None,
            read_timeout_seconds=ACTIVE_TIMEOUT_SECONDS,
        ) as client:
            if (
                client.protocol_version != PROTOCOL
                or client.server_info is None
                or client.server_info.name != SERVER_ID
                or client.server_info.version != build_pin()
            ):
                raise SourceRejected("mcp_server_pin_changed")
            yield client


async def collect_tools(client):
    tools, cursors, cursor, size = {}, set(), None, 0
    for page_number in range(1, 9):
        page = await client.list_tools(cursor=cursor)
        size += len(page.model_dump_json().encode())
        if size > 128 * 1024 or len(page.tools) > 32:
            raise SourceRejected("mcp_catalog_budget_exceeded")
        for tool in page.tools:
            if (
                tool.name in tools
                or len(tool.description or "") > 2000
                or not tool.output_schema
            ):
                raise SourceRejected("mcp_descriptor_invalid")
            tools[tool.name] = tool.model_dump(
                mode="json", by_alias=True, exclude_none=True
            )
        if page.next_cursor is None:
            return tools, page_number
        cursor = page.next_cursor
        if cursor in cursors or len(cursor) > 256:
            raise SourceRejected("mcp_cursor_invalid")
        cursors.add(cursor)
    raise SourceRejected("mcp_catalog_budget_exceeded")


def install_snapshot(app_connect, tools, pages):
    app_connect = bounded_connect(app_connect)
    pin = build_pin()
    with app_connect() as connection:
        connection.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (SERVER_ID,)
        )
        connection.execute(
            "UPDATE mcp_descriptors SET available=false WHERE server_id=%s",
            (SERVER_ID,),
        )
        for name, tool in tools.items():
            approved = name in APPROVED and tool == APPROVED[name]["tool"]
            descriptor = APPROVED[name] if approved else {"tool": tool}
            connection.execute(
                """INSERT INTO mcp_descriptors(server_id,tool_name,revision,descriptor_json,approved,available,build_pin)
                   VALUES(%s,%s,%s,%s::jsonb,%s,true,%s)
                   ON CONFLICT(server_id,tool_name,revision) DO UPDATE SET
                     available=true, approved=EXCLUDED.approved, build_pin=EXCLUDED.build_pin,
                     descriptor_json=EXCLUDED.descriptor_json, captured_at=now()""",
                (SERVER_ID, name, digest(tool), encoded(descriptor), approved, pin),
            )
        connection.execute(
            """INSERT INTO mcp_catalog_status(server_id,refreshed_at,error,protocol,pages)
               VALUES(%s,now(),NULL,%s,%s) ON CONFLICT(server_id) DO UPDATE SET
               refreshed_at=now(),error=NULL,protocol=EXCLUDED.protocol,pages=EXCLUDED.pages""",
            (SERVER_ID, PROTOCOL, pages),
        )


async def refresh_catalog(app_connect):
    app_connect = bounded_connect(app_connect)
    try:
        with anyio.fail_after(ACTIVE_TIMEOUT_SECONDS):
            async with server_client() as client:
                tools, pages = await collect_tools(client)
            await anyio.to_thread.run_sync(
                install_snapshot, app_connect, tools, pages, abandon_on_cancel=True
            )
        return {
            "server_id": SERVER_ID,
            "protocol": PROTOCOL,
            "sdk": SDK_VERSION,
            "pages": pages,
            "tools": len(tools),
            "status": "ready",
        }
    except Exception as error:
        reason = (
            error.reason if isinstance(error, SourceRejected) else "mcp_refresh_failed"
        )

        def record_failure():
            with app_connect() as connection:
                connection.execute(
                    "INSERT INTO mcp_catalog_status(server_id,error) VALUES(%s,%s) ON CONFLICT(server_id) DO UPDATE SET error=EXCLUDED.error",
                    (SERVER_ID, reason),
                )

        try:
            with anyio.fail_after(METADATA_CLEANUP_SECONDS, shield=True):
                await anyio.to_thread.run_sync(record_failure, abandon_on_cancel=True)
        except (SourceRejected, TimeoutError):
            pass  # A locked/unreachable DB cannot persist the diagnostic either.
        raise SourceRejected(reason) from None


def catalog(app_connect, workspace_id, dataset_id=None, query="", category=""):
    app_connect = bounded_connect(app_connect)
    dataset = (
        load_dataset(app_connect, workspace_id, dataset_id) if dataset_id else None
    )
    activation = get_activation(app_connect, workspace_id) if dataset else None
    with app_connect() as connection:
        rows = connection.execute("""SELECT server_id,tool_name,revision,descriptor_json,approved,available,build_pin
            FROM (SELECT DISTINCT ON(server_id,tool_name) * FROM mcp_descriptors
                  ORDER BY server_id,tool_name,captured_at DESC) latest
            ORDER BY server_id,tool_name LIMIT 100""").fetchall()
        statuses = connection.execute(
            "SELECT server_id,refreshed_at,error,protocol,pages FROM mcp_catalog_status ORDER BY server_id"
        ).fetchall()
        bound = (
            connection.execute(
                "SELECT 1 FROM workspace_dashboards WHERE workspace_id=%s AND kind='cost' AND dataset_id=%s",
                (workspace_id, dataset_id),
            ).fetchone()
            if dataset
            else None
        )
    results = []
    for server, name, rev, descriptor, approved, available, pin in rows:
        # Changed/unapproved descriptions are not rendered or indexed as trusted instructions.
        visible = (
            descriptor
            if approved
            else {"tool": {"name": name}, "aliases": [], "hierarchy": [], "tags": []}
        )
        if query.casefold() not in encoded(visible).casefold() or (
            category and category not in visible.get("hierarchy", [])
        ):
            continue
        reason = "ready"
        if not approved:
            reason = "tool_not_approved"
        elif not available:
            reason = "tool_unavailable"
        elif server != SERVER_ID or pin != build_pin():
            reason = "server_pin_changed"
        elif dataset is None:
            reason = "dataset_required"
        elif descriptor["kind"] == "cost" and not bound:
            reason = "cost_dashboard_required"
        elif descriptor["kind"] == "region" and (
            not activation or activation["dataset_id"] != str(dataset["dataset_id"])
        ):
            reason = "workflow_not_activated_for_dataset"
        results.append(
            {
                "server_id": server,
                "tool_name": name,
                "revision": rev,
                "build_pin": pin,
                "descriptor": visible,
                "approved": approved,
                "available": available,
                "eligibility": {"eligible": reason == "ready", "reason": reason},
            }
        )
    return {
        "functions": results[:100],
        "servers": [
            dict(zip(("server_id", "refreshed_at", "error", "protocol", "pages"), row))
            for row in statuses
        ],
    }


def approved_tool(app_connect, server, name, rev):
    app_connect = bounded_connect(app_connect)
    if server != SERVER_ID or name not in APPROVED or rev != revision(APPROVED[name]):
        raise SourceRejected("mcp_tool_not_approved")
    with app_connect() as connection:
        row = connection.execute(
            "SELECT approved,available,build_pin FROM mcp_descriptors WHERE server_id=%s AND tool_name=%s AND revision=%s",
            (server, name, rev),
        ).fetchone()
    if row != (True, True, build_pin()):
        raise SourceRejected("mcp_tool_unavailable_or_changed")
    return APPROVED[name]


async def capture_comparison_tools():
    try:
        with anyio.fail_after(ACTIVE_TIMEOUT_SECONDS):
            pin = build_pin()
            async with server_client() as client:
                tools, _ = await collect_tools(client)
            return scoped_comparison.capture(tools, pin)
    except SourceRejected:
        raise
    except Exception:
        # Discovery failure has no global catalog/status write or SDK error body.
        raise SourceRejected("comparison_capture_failed") from None


def graph_approved_tool(app_connect, graph_run, server, name, rev):
    if graph_run and scoped_comparison.is_scoped(graph_run):
        return scoped_comparison.approved_tool(graph_run, server, name, rev)
    return approved_tool(app_connect, server, name, rev)


def create_grant(
    app_connect,
    dashboard,
    state,
    server,
    name,
    rev,
    arguments,
    run_id=None,
    token=None,
    cancelled=None,
    graph_scope=None,
):
    app_connect = bounded_connect(app_connect)
    graph_run = None
    if graph_scope:
        with app_connect() as connection:
            graph_run = check_graph_call(connection, graph_scope, run_id, name, arguments)
    descriptor = graph_approved_tool(app_connect, graph_run, server, name, rev)
    validate_value(
        descriptor["tool"]["inputSchema"], arguments, "mcp_input_schema_invalid"
    )
    activation = None
    if descriptor["kind"] == "cost":
        if (
            dashboard.kind != "cost"
            or not dashboard.dataset_id
            or not dashboard.binding
        ):
            raise SourceRejected("cost_dashboard_required")
        # Scope issuance uses only local approval. All live BI/source checks run
        # inside the bounded child, which repeats the exact binding validation.
        dataset = load_dataset(
            app_connect, dashboard.workspace_id, str(dashboard.dataset_id)
        )
        if str(dataset["source_id"]) != dashboard.binding["source_id"]:
            raise SourceRejected("cost_binding_changed")
    else:
        if dashboard.kind != "mini_erp":
            raise SourceRejected("mcp_dashboard_kind_mismatch")
        activation = get_activation(app_connect, dashboard.workspace_id)
        if not activation:
            raise SourceRejected("workflow_not_activated")
        activation = activation_pin(activation)
        dataset = load_dataset(
            app_connect, dashboard.workspace_id, activation["dataset_id"]
        )
    token, run_id = token or secrets.token_hex(32), run_id or str(uuid4())
    scope = {
        "dashboard": json.loads(encoded(asdict(dashboard))),
        "state": state,
        "dataset_id": str(dataset["dataset_id"]),
        "source_id": str(dataset["source_id"]),
        "activation": activation,
        "arguments_hash": digest(arguments),
        "node_id": graph_scope["node_id"] if graph_scope else "explicit-test",
        "graph": graph_scope,
        "summary_run_id": arguments.get("summary_run_id"),
    }
    if cancelled is not None and cancelled.is_set():
        raise SourceRejected("mcp_cancelled")
    with app_connect() as connection:
        if graph_scope:
            graph_run = check_graph_call(
                connection, graph_scope, run_id, name, arguments
            )
            graph_approved_tool(app_connect, graph_run, server, name, rev)
            if (
                graph_run["scope_json"]["state"] != state
                or graph_run["scope_json"]["dataset_id"] != scope["dataset_id"]
                or graph_run["scope_json"]["source_id"] != scope["source_id"]
            ):
                raise SourceRejected("graph_scope_revoked")
            approved = graph_run["scope_json"]["approval"]
            if approved["region_activation"] != activation or any(
                str(dataset[key]) != str(approved[key])
                for key in (
                    "schema_fingerprint",
                    "principal",
                    "host",
                    "hostaddr",
                    "port",
                    "sslmode",
                    "mapping_id",
                )
            ):
                raise SourceRejected("graph_scope_revoked")
        if name == "cost.compare_unit_cost_period":
            saved = connection.execute("""SELECT input_json,result_json,evidence_json FROM cost_runs
                WHERE run_id=%s AND session_id=%s AND superset_dashboard_id=%s""",
                (arguments["summary_run_id"], dashboard.session_id, dashboard.dashboard_id)).fetchone()
            if saved is None:
                raise SourceRejected("cost_parent_not_found")
            scope["summary_hash"] = digest(dict(zip(("input", "result", "evidence"), saved)))
            if graph_scope:
                declared = next(node for node in graph_run["graph_json"]["nodes"] if node["id"] == graph_scope["node_id"])
                upstream = connection.execute("""SELECT output_json FROM workflow_node_runs
                    WHERE run_id=%s AND node_id=%s AND status='succeeded'""",
                    (graph_run["run_id"], declared["arguments"]["summary_run_id"]["node"])).fetchone()
                if not upstream or digest({key: upstream[0][key] for key in ("input", "result", "evidence")}) != scope["summary_hash"]:
                    raise SourceRejected("cost_summary_reference_changed")
        connection.execute(
            """INSERT INTO mcp_function_runs(run_id,session_id,superset_dashboard_id,server_id,tool_name,revision,build_pin,scope_json,arguments_json,grant_hash,expires_at)
               VALUES(%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,now()+interval '60 seconds')""",
            (
                run_id,
                dashboard.session_id,
                dashboard.dashboard_id,
                server,
                name,
                rev,
                build_pin(),
                encoded(scope),
                encoded(arguments),
                hashlib.sha256(token.encode()).hexdigest(),
            ),
        )
    # A timed-out API may abandon this DB worker. It must not leave a usable grant.
    if cancelled is not None and cancelled.is_set():
        with app_connect() as connection:
            connection.execute(
                "UPDATE mcp_function_runs SET status='failed',error='mcp_cancelled',finished_at=now() WHERE run_id=%s",
                (run_id,),
            )
        raise SourceRejected("mcp_cancelled")
    return run_id, token


def claim_grant(app_connect, token, name, arguments):
    app_connect = bounded_connect(app_connect)
    if not isinstance(token, str) or len(token) != 64:
        raise SourceRejected("mcp_scope_invalid")
    with app_connect() as connection:
        row = connection.execute(
            """UPDATE mcp_function_runs SET claimed_at=now() WHERE grant_hash=%s
               AND claimed_at IS NULL AND expires_at>now() AND status='running'
               RETURNING run_id,server_id,tool_name,revision,build_pin,scope_json""",
            (hashlib.sha256(token.encode()).hexdigest(),),
        ).fetchone()
    if row is None:
        raise SourceRejected("mcp_scope_expired_or_consumed")
    run_id, server, tool, rev, pin, scope = row
    if (
        server != SERVER_ID
        or tool != name
        or pin != build_pin()
        or scope["arguments_hash"] != digest(arguments)
        or (not scope.get("graph") and scope["node_id"] != "explicit-test")
    ):
        raise SourceRejected("mcp_scope_mismatch")
    saved = scope["dashboard"]
    with app_connect() as connection:
        graph_run = check_graph_call(connection, scope["graph"], str(run_id), name, arguments) if scope.get("graph") else None
        graph_approved_tool(app_connect, graph_run, server, tool, rev)
        dashboard = find_owned_dashboard(
            connection,
            saved["session_id"],
            saved["workspace_id"],
            saved["session_id"],
            saved["dashboard_id"],
        )
    if dashboard is None or json.loads(encoded(asdict(dashboard))) != saved:
        raise SourceRejected("mcp_scope_revoked")
    return str(run_id), dashboard, scope


def checked_summary(app_connect, dashboard, scope, summary_run_id):
    app_connect = bounded_connect(app_connect)
    dataset = verify_binding(app_connect, dashboard)
    with app_connect() as guard:
        row = guard.execute(
            "SELECT input_json,result_json,evidence_json FROM cost_runs WHERE run_id=%s AND session_id=%s AND superset_dashboard_id=%s",
            (summary_run_id, dashboard.session_id, dashboard.dashboard_id),
        ).fetchone()
        if row is None:
            raise SourceRejected("cost_parent_not_found")
        inputs, result, evidence = row
        if (
            evidence.get("dataset_id") != scope["dataset_id"]
            or str(dataset["source_id"]) != scope["source_id"]
            or evidence.get("binding") != dashboard.binding
            or evidence.get("policy") != POLICY
        ):
            raise SourceRejected("cost_summary_scope_changed")
        if not guard.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s,0))", (scope["source_id"],)
        ).fetchone()[0]:
            raise SourceRejected("workflow_busy")
        try:
            # Live permission/endpoint/CA and E2 semantic guards, no monthly reaggregation.
            with source_connection(dataset) as source:
                principal, read_only, temp_bytes = source.execute(
                    "SELECT current_user,current_setting('transaction_read_only')::boolean,pg_size_bytes(current_setting('temp_file_limit'))"
                ).fetchone()
                if (
                    principal != dataset["principal"]
                    or not read_only
                    or not 0 <= temp_bytes <= 32 * MAX_BYTES
                ):
                    raise SourceRejected("odoo_cost_query_scope_invalid")
        finally:
            guard.execute(
                "SELECT pg_advisory_unlock(hashtextextended(%s,0))",
                (scope["source_id"],),
            )
    validate_value(
        APPROVED["cost.summarize_product"]["tool"]["outputSchema"],
        {
            "run_id": summary_run_id,
            "input": inputs,
            "result": result,
            "evidence": evidence,
        },
        "mcp_saved_summary_invalid",
    )
    return inputs, result, evidence


def compare_summary(app_connect, dashboard, scope, summary_run_id):
    inputs, result, evidence = checked_summary(app_connect, dashboard, scope, summary_run_id)
    return {
        "summary_run_id": summary_run_id,
        "input": inputs,
        "result": margin_comparison(result["current"]),
        "evidence": {
            "analysis_state": evidence["analysis_state"],
            "dataset_id": scope["dataset_id"],
            "source_id": scope["source_id"],
            "policy": POLICY,
            "summary_run_id": summary_run_id,
            "erp_reaggregated": False,
            "live_policy_rechecked": True,
            "model_called": False,
        },
    }


def compare_unit_cost_period(app_connect, dashboard, scope, summary_run_id):
    inputs, result, evidence = checked_summary(app_connect, dashboard, scope, summary_run_id)
    if not evidence.get("queried_at"):
        raise SourceRejected("cost_period_missing_provenance")
    if evidence["analysis_state"] != scope["state"]:
        raise SourceRejected("cost_period_basis_invalid")
    summary_hash = digest({"input": inputs, "result": result, "evidence": evidence})
    if scope.get("summary_hash") != summary_hash:
        raise SourceRejected("cost_summary_reference_changed")
    return {"summary_run_id": summary_run_id, "input": inputs,
        "result": unit_cost_period_comparison(inputs, result, scope["state"]),
        "evidence": {"analysis_state": evidence["analysis_state"], "source_id": scope["source_id"],
            "dataset_id": scope["dataset_id"], "policy": POLICY, "summary_run_id": summary_run_id,
            "summary_hash": summary_hash, "queried_at": evidence.get("queried_at"),
            "derived_at": datetime.now(timezone.utc).isoformat(), "erp_reaggregated": False,
            "live_policy_rechecked": True, "model_called": False}}


def execute_grant(app_connect, token, name, arguments):
    app_connect = bounded_connect(app_connect)
    if name not in APPROVED:
        raise SourceRejected("mcp_tool_not_approved")
    validate_value(
        APPROVED[name]["tool"]["inputSchema"], arguments, "mcp_input_schema_invalid"
    )
    call_id, dashboard, scope = claim_grant(app_connect, token, name, arguments)
    if name == "cost.summarize_product":
        output = run_cost(app_connect, dashboard, scope["state"])
    elif name == "cost.compare_margin_target":
        output = compare_summary(
            app_connect, dashboard, scope, arguments["summary_run_id"]
        )
    elif name == "cost.compare_unit_cost_period":
        output = compare_unit_cost_period(app_connect, dashboard, scope, arguments["summary_run_id"])
    else:
        output = run_workflow(
            app_connect,
            dashboard.workspace_id,
            dashboard.user_id,
            dashboard.session_id,
            dashboard.dashboard_id,
            scope["state"],
            expected_activation=scope["activation"],
            expected_source_id=scope["source_id"],
        )
    output = json.loads(encoded(output))
    validate_value(
        APPROVED[name]["tool"]["outputSchema"], output, "mcp_output_schema_invalid"
    )
    with app_connect() as connection:
        connection.execute(
            "UPDATE mcp_function_runs SET native_run_id=%s WHERE run_id=%s AND status='running'",
            (output.get("run_id", output.get("summary_run_id")), call_id),
        )
    return output


async def test_call(
    app_connect,
    dashboard,
    state,
    server,
    name,
    rev,
    arguments,
    *,
    graph_scope=None,
    call_id=None,
    active_timeout=None,
):
    app_connect = bounded_connect(app_connect)
    run_id, token, cancelled = call_id or str(uuid4()), secrets.token_hex(32), Event()
    issued = False
    output, reason, accepted = None, None, False
    try:
        with anyio.fail_after(
            min(
                ACTIVE_TIMEOUT_SECONDS,
                active_timeout
                if active_timeout is not None
                else ACTIVE_TIMEOUT_SECONDS,
            )
        ):
            await anyio.to_thread.run_sync(
                create_grant,
                app_connect,
                dashboard,
                state,
                server,
                name,
                rev,
                arguments,
                run_id,
                token,
                cancelled,
                graph_scope,
                abandon_on_cancel=True,
            )
            issued = True
            async with server_client() as client:
                tools, _ = await collect_tools(client)
                if tools.get(name) != APPROVED[name]["tool"]:
                    raise SourceRejected("mcp_descriptor_changed")
                result = await client.call_tool(
                    name, arguments, meta={"twinbi_scope": token}
                )
                if result.is_error:
                    # Only fixed, bounded machine reason codes are copied out of the wire.
                    detail = result.structured_content or {}
                    reason = public_tool_error(detail.get("error"))
                    raise SourceRejected(reason)
                output = result.structured_content
                validate_value(
                    APPROVED[name]["tool"]["outputSchema"],
                    output,
                    "mcp_output_schema_invalid",
                )
                await anyio.to_thread.run_sync(
                    accept_output,
                    app_connect,
                    dashboard,
                    run_id,
                    name,
                    output,
                    abandon_on_cancel=True,
                )
            accepted = True
    except TimeoutError:
        reason = "mcp_timeout"
    except SourceRejected as error:
        reason = error.reason
    except Exception as error:
        reason = failure_reason(error)
    finally:
        cancelled.set()
        # 40s execution + SDK shutdown <=6.5s + persistence/read-back <=8s.
        # Never return success if the durable write/read-back cannot be confirmed.
        try:
            with anyio.fail_after(METADATA_CLEANUP_SECONDS, shield=True):
                result = await anyio.to_thread.run_sync(
                    finish_run,
                    app_connect,
                    dashboard,
                    run_id,
                    accepted,
                    output,
                    reason or (None if accepted else "mcp_cancelled"),
                    abandon_on_cancel=True,
                )
        except TimeoutError:
            raise SourceRejected("mcp_metadata_unavailable") from None
    if not issued:
        raise SourceRejected(reason or "mcp_cancelled")
    return result


def finish_run(app_connect, dashboard, run_id, accepted, output, reason):
    app_connect = bounded_connect(app_connect)
    with app_connect() as connection:
        connection.execute(
            "UPDATE mcp_function_runs SET status=%s,result_json=%s::jsonb,error=%s,finished_at=now() WHERE run_id=%s",
            (
                "succeeded" if accepted else "failed",
                encoded(output) if accepted else None,
                reason,
                run_id,
            ),
        )
    return read_run(app_connect, dashboard, run_id)


def accept_output(app_connect, dashboard, call_id, name, output):
    """Schemas are not ownership: accept only this grant's saved native evidence."""
    app_connect = bounded_connect(app_connect)
    with app_connect() as connection:
        scope, native_run_id = connection.execute(
            "SELECT scope_json,native_run_id FROM mcp_function_runs WHERE run_id=%s",
            (call_id,),
        ).fetchone()
        if scope.get("graph"):
            arguments = (
                {"summary_run_id": scope["summary_run_id"]}
                if scope["summary_run_id"]
                else {}
            )
            check_graph_call(connection, scope["graph"], call_id, name, arguments)
        summary_id = (
            scope["summary_run_id"]
            if name in {"cost.compare_margin_target", "cost.compare_unit_cost_period"}
            else output["run_id"]
        )
        if str(native_run_id) != summary_id:
            raise SourceRejected("mcp_output_scope_invalid")
        table = "workflow_runs" if name == "region_revenue_ranking" else "cost_runs"
        row = connection.execute(
            f"SELECT input_json,result_json,evidence_json FROM {table} WHERE run_id=%s AND session_id=%s AND superset_dashboard_id=%s",
            (summary_id, dashboard.session_id, dashboard.dashboard_id),
        ).fetchone()
    if row is None:
        raise SourceRejected("mcp_output_scope_invalid")
    inputs, result, evidence = row
    if evidence.get("dataset_id") != scope["dataset_id"]:
        raise SourceRejected("mcp_output_scope_invalid")
    if name in {"cost.compare_margin_target", "cost.compare_unit_cost_period"}:
        valid = (
            output["summary_run_id"] == summary_id
            and output["input"] == inputs
            and output["result"] == (margin_comparison(result["current"]) if name == "cost.compare_margin_target"
                else unit_cost_period_comparison(inputs, result, scope["state"]))
            and output["evidence"].get("analysis_state") == evidence["analysis_state"]
            and output["evidence"].get("source_id") == scope["source_id"]
            and output["evidence"].get("dataset_id") == scope["dataset_id"]
            and output["evidence"].get("policy") == POLICY
            and evidence.get("binding") == scope["dashboard"]["binding"]
        )
        if name == "cost.compare_unit_cost_period":
            valid = valid and output["evidence"].get("summary_hash") == scope.get("summary_hash") == digest(
                {"input": inputs, "result": result, "evidence": evidence})
            valid = valid and bool(evidence.get("queried_at")) and output["evidence"].get("queried_at") == evidence.get("queried_at")
            valid = valid and evidence["analysis_state"] == scope["state"]
            try:
                queried = datetime.fromisoformat(evidence["queried_at"])
                derived = datetime.fromisoformat(output["evidence"]["derived_at"])
                valid = valid and queried.tzinfo is not None and derived.tzinfo is not None and queried <= derived <= datetime.now(timezone.utc)
            except (KeyError, TypeError, ValueError):
                valid = False
    else:
        valid = (
            output["input"] == inputs
            and output["result"] == result
            and output["evidence"] == evidence
            and evidence.get("analysis_state") == scope["state"]
        )
        if name == "region_revenue_ranking":
            valid = (
                valid and activation_pin(output["activation"]) == scope["activation"]
            )
        else:
            valid = (
                valid
                and evidence.get("binding") == scope["dashboard"]["binding"]
                and evidence.get("policy") == POLICY
            )
    if not valid:
        raise SourceRejected("mcp_output_scope_invalid")


def read_run(app_connect, dashboard, run_id=None):
    app_connect = bounded_connect(app_connect)
    with app_connect() as connection:
        rows = connection.execute(
            """SELECT run_id,server_id,tool_name,revision,build_pin,status,result_json,error,created_at,finished_at,scope_json,arguments_json,
            (status='running' AND expires_at<=now()) AS expired
            FROM mcp_function_runs WHERE session_id=%s AND superset_dashboard_id=%s
            AND (%s::uuid IS NULL OR run_id=%s::uuid) ORDER BY created_at DESC LIMIT 20""",
            (dashboard.session_id, dashboard.dashboard_id, run_id, run_id),
        ).fetchall()
    results = []
    for row in rows:
        item = dict(
            zip(
                (
                    "run_id",
                    "server_id",
                    "tool_name",
                    "revision",
                    "build_pin",
                    "status",
                    "output",
                    "error",
                    "created_at",
                    "finished_at",
                    "scope",
                    "arguments",
                    "expired",
                ),
                row,
            )
        )
        scope = item.pop("scope")
        if item.pop("expired"):
            item.update(status="failed", output=None, error="mcp_timeout")
            item["status_basis"] = "grant_expired_at_read_not_persisted"
        else:
            item["status_basis"] = "persisted"
        item["evidence"] = {
            "analysis_state": scope["state"],
            "dataset_id": scope["dataset_id"],
            "source_id": scope["source_id"],
            "activation": scope["activation"],
            "summary_run_id": scope["summary_run_id"],
            "node_id": scope["node_id"],
            "protocol": PROTOCOL,
            "sdk": SDK_VERSION,
            "model_called": False,
            "automatic_retries": 0,
            "timeout_seconds": TIMEOUT_SECONDS,
            "active_timeout_seconds": ACTIVE_TIMEOUT_SECONDS,
            "stdio_cleanup_seconds": STDIO_CLEANUP_SECONDS,
            "metadata_cleanup_seconds": METADATA_CLEANUP_SECONDS,
        }
        results.append(item)
    return results[0] if run_id and results else {"runs": results}
