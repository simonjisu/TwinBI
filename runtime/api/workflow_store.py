"""Additive workflow checkpoints and fencing, shared with the trusted MCP child."""

from dataclasses import asdict
import json

from fastapi import HTTPException

from analysis_scope import find_owned_dashboard
from mcp_contract import build_pin, digest, encoded
from postgres_source import SourceRejected
import scoped_comparison

MIGRATIONS = (
    """CREATE TABLE IF NOT EXISTS workflow_definitions (
        definition_id uuid PRIMARY KEY, workspace_id text NOT NULL,
        draft_revision integer NOT NULL DEFAULT 1, draft_hash text NOT NULL, graph_json jsonb NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS workflow_versions (
        version_id uuid PRIMARY KEY, definition_id uuid NOT NULL REFERENCES workflow_definitions,
        version integer NOT NULL, graph_hash text NOT NULL, graph_json jsonb NOT NULL,
        pins_json jsonb NOT NULL, test_run_id uuid NOT NULL, published_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE(definition_id,version))""",
    """CREATE TABLE IF NOT EXISTS workflow_version_activations (
        activation_id uuid PRIMARY KEY, workspace_id text NOT NULL,
        dataset_id uuid NOT NULL REFERENCES source_datasets(dataset_id),
        definition_id uuid NOT NULL REFERENCES workflow_definitions,
        version_id uuid NOT NULL REFERENCES workflow_versions, approval_json jsonb NOT NULL,
        revision integer NOT NULL DEFAULT 1, active boolean NOT NULL DEFAULT true,
        created_at timestamptz NOT NULL DEFAULT now())""",
    """CREATE UNIQUE INDEX IF NOT EXISTS workflow_version_active_dataset
        ON workflow_version_activations(workspace_id,dataset_id,definition_id) WHERE active""",
    """CREATE TABLE IF NOT EXISTS workflow_graph_runs (
        run_id uuid PRIMARY KEY, session_id uuid NOT NULL, superset_dashboard_id bigint NOT NULL,
        workspace_id text NOT NULL,
        definition_id uuid NOT NULL REFERENCES workflow_definitions, version_id uuid REFERENCES workflow_versions,
        activation_id uuid REFERENCES workflow_version_activations,
        mode text NOT NULL, graph_hash text NOT NULL, graph_json jsonb NOT NULL,
        pins_json jsonb NOT NULL, scope_json jsonb NOT NULL, inputs_json jsonb NOT NULL,
        cursor text NOT NULL, status text NOT NULL DEFAULT 'running', revision integer NOT NULL DEFAULT 1,
        lease_id uuid, lease_until timestamptz, generation integer NOT NULL DEFAULT 0,
        charged_seconds double precision NOT NULL DEFAULT 0, tool_calls integer NOT NULL DEFAULT 0,
        result_bytes integer NOT NULL DEFAULT 0, segment_json jsonb, output_json jsonb, error text,
        idempotency_key uuid NOT NULL, request_hash text NOT NULL,
        retry_of uuid REFERENCES workflow_graph_runs, created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz,
        UNIQUE(session_id,idempotency_key),
        FOREIGN KEY(session_id,superset_dashboard_id) REFERENCES analysis_states(session_id,superset_dashboard_id))""",
    """CREATE TABLE IF NOT EXISTS workflow_node_runs (
        run_id uuid NOT NULL REFERENCES workflow_graph_runs, node_id text NOT NULL,
        status text NOT NULL DEFAULT 'pending', input_json jsonb, output_json jsonb,
        mcp_run_id uuid, error text, started_at timestamptz, finished_at timestamptz,
        PRIMARY KEY(run_id,node_id))""",
)


def conflict():
    raise HTTPException(409, "workflow_revision_conflict")


def definition(connection, workspace, definition_id, lock=False):
    row = connection.execute(
        "SELECT to_jsonb(d) FROM workflow_definitions d WHERE definition_id=%s AND workspace_id=%s"
        + (" FOR UPDATE" if lock else ""),
        (definition_id, workspace),
    ).fetchone()
    if not row:
        raise HTTPException(404, "resource not found")
    return row[0]


def version(connection, workspace, version_id):
    row = connection.execute(
        """SELECT to_jsonb(v) FROM workflow_versions v JOIN workflow_definitions d USING(definition_id)
           WHERE version_id=%s AND workspace_id=%s""",
        (version_id, workspace),
    ).fetchone()
    if not row:
        raise HTTPException(404, "resource not found")
    return row[0]


def activation(connection, workspace, activation_id, lock=False):
    row = connection.execute(
        "SELECT to_jsonb(a) FROM workflow_version_activations a WHERE activation_id=%s AND workspace_id=%s"
        + (" FOR UPDATE" if lock else ""),
        (activation_id, workspace),
    ).fetchone()
    if not row:
        raise HTTPException(404, "resource not found")
    return row[0]


def get_run(connection, dashboard, run_id, lock=False):
    row = connection.execute(
        """SELECT to_jsonb(r), (lease_id IS NOT NULL AND lease_until<=now()) AS stale
           FROM workflow_graph_runs r WHERE run_id=%s AND session_id=%s AND superset_dashboard_id=%s"""
        + (" FOR UPDATE" if lock else ""),
        (run_id, dashboard.session_id, dashboard.dashboard_id),
    ).fetchone()
    if not row:
        raise HTTPException(404, "resource not found")
    run = row[0]
    run["stale"] = row[1]
    return run


def nodes(connection, run_id):
    return {
        row[0]["node_id"]: row[0]
        for row in connection.execute(
            "SELECT to_jsonb(n) FROM workflow_node_runs n WHERE run_id=%s ORDER BY node_id",
            (run_id,),
        ).fetchall()
    }


def public_run(connection, dashboard, run_id):
    run = get_run(connection, dashboard, run_id)
    observed_stale = run.pop("stale") and run["status"] == "running"
    if observed_stale:
        run.update(status="failed", error="recovery_required", output_json=None)
    run["status_basis"] = (
        "expired_lease_at_read_not_persisted" if observed_stale else "persisted"
    )
    run["segment_in_progress"] = bool(run.pop("lease_id")) and not observed_stale
    run.pop("lease_until")
    run.pop("request_hash")
    run["nodes"] = list(nodes(connection, run_id).values())
    if scoped_comparison.is_scoped(run):
        run["draft_references"] = scoped_comparison.draft_references(run)
    if observed_stale:
        for node in run["nodes"]:
            if node["status"] == "running":
                node.update(
                    status="failed", error="recovery_required", output_json=None
                )
    run["budget"] = {
        "active_limit_seconds": 60,
        "segment_active_max_seconds": 30,
        "stdio_cleanup_seconds": 6.5,
        "mcp_cleanup_seconds": 8,
        "checkpoint_cleanup_seconds": 8,
        "charged_seconds": run["charged_seconds"],
        "tool_calls": run["tool_calls"],
        "result_bytes": run["result_bytes"],
        "model_called": False,
        "automatic_retries": 0,
    }
    return run


def expire_run(connection, run):
    if run["stale"] and run["status"] == "running":
        connection.execute(
            "UPDATE workflow_graph_runs SET status='failed',error='recovery_required',lease_id=NULL,lease_until=NULL,revision=revision+1,finished_at=now() WHERE run_id=%s",
            (run["run_id"],),
        )
        connection.execute(
            "UPDATE workflow_node_runs SET status='failed',error='recovery_required',finished_at=now() WHERE run_id=%s AND status='running'",
            (run["run_id"],),
        )
        run.update(status="failed", error="recovery_required", lease_id=None)
        return True
    return False


def check_call(connection, graph_scope, call_id, name, arguments):
    """Re-read the active lease, version, node, binding and same-run provenance."""
    row = connection.execute(
        """SELECT to_jsonb(r),to_jsonb(n) FROM workflow_graph_runs r JOIN workflow_node_runs n USING(run_id)
        WHERE r.run_id=%s AND n.node_id=%s AND n.mcp_run_id=%s AND r.status='running'
          AND n.status='running' AND r.lease_id=%s AND r.generation=%s AND r.lease_until>now() FOR SHARE OF r""",
        (
            graph_scope["run_id"],
            graph_scope["node_id"],
            call_id,
            graph_scope["lease_id"],
            graph_scope["generation"],
        ),
    ).fetchone()
    if not row:
        raise SourceRejected("graph_scope_revoked")
    run, node = row
    if scoped_comparison.is_scoped(run):
        scoped_comparison.validate(run)
    if any(pin["build_pin"] != build_pin() for pin in run["pins_json"]):
        raise SourceRejected("graph_scope_revoked")
    if (
        run["graph_hash"] != graph_scope["graph_hash"]
        or run["version_id"] != graph_scope["version_id"]
        or run["activation_id"] != graph_scope["activation_id"]
        or digest(run["graph_json"]) != run["graph_hash"]
    ):
        raise SourceRejected("graph_scope_revoked")
    declared = next(
        item for item in run["graph_json"]["nodes"] if item["id"] == node["node_id"]
    )
    if (
        declared["type"] != "mcp_call"
        or declared["tool"]["tool_name"] != name
        or node["input_json"] != arguments
    ):
        raise SourceRejected("graph_scope_revoked")
    saved = run["scope_json"]["dashboard"]
    owned = find_owned_dashboard(
        connection,
        saved["session_id"],
        saved["workspace_id"],
        saved["session_id"],
        saved["dashboard_id"],
    )
    if owned is None or json.loads(encoded(asdict(owned))) != saved:
        raise SourceRejected("graph_scope_revoked")
    if run["activation_id"]:
        active = activation(connection, run["workspace_id"], run["activation_id"])
        if not active["active"] or active != run["scope_json"]["activation"]:
            raise SourceRejected("graph_scope_revoked")
    if run["version_id"]:
        published = version(connection, run["workspace_id"], run["version_id"])
        if (
            published["graph_hash"] != run["graph_hash"]
            or published["pins_json"] != run["pins_json"]
        ):
            raise SourceRejected("graph_scope_revoked")
    if name in {"cost.compare_margin_target", "cost.compare_unit_cost_period"}:
        upstream_id = declared["arguments"]["summary_run_id"]["node"]
        upstream = connection.execute(
            "SELECT output_json FROM workflow_node_runs WHERE run_id=%s AND node_id=%s AND status='succeeded'",
            (run["run_id"], upstream_id),
        ).fetchone()
        if not upstream or upstream[0]["run_id"] != arguments["summary_run_id"]:
            raise SourceRejected("graph_scope_revoked")
    return run
