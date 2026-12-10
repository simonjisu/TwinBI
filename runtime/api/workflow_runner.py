"""Request-driven workflow segments. PostgreSQL is the only queue/checkpoint."""

from dataclasses import asdict
import json
import time
from threading import Event
from uuid import uuid4

import anyio
from fastapi import HTTPException

from analysis_scope import OwnedDashboard, find_owned_dashboard
from cost_context import POLICY, verify_binding
from mcp_contract import APPROVED, MAX_BYTES, digest, encoded
from mcp_functions import approved_tool, bounded_connect, test_call
from postgres_source import SourceRejected
from scoped_query import load_dataset, source_connection
from workflow_graph import (
    evaluate,
    resolve_value,
    validate_graph,
    validate_inputs,
    validate_output,
    value_type,
)
from workflow_runtime import activation_pin, get_activation
import workflow_store as store
import scoped_comparison

RUN_SECONDS = 60.0
SEGMENT_ACTIVE_SECONDS = 30.0
CHECKPOINT_SECONDS = 8.0
TERMINATION_SECONDS = 6.5 + 8.0 + CHECKPOINT_SECONDS


def json_value(value):
    return json.loads(encoded(value))


def validate_current(app_connect, graph, saved_pins=None):
    plan = validate_graph(graph)
    if saved_pins is not None and plan["tool_pins"] != saved_pins:
        raise SourceRejected("graph_pin_changed")
    for pin in plan["tool_pins"]:
        approved_tool(app_connect, pin["server_id"], pin["tool_name"], pin["revision"])
    return plan


def definitions(app_connect, workspace, definition_id=None):
    app_connect = bounded_connect(app_connect)
    with app_connect() as connection:
        if not definition_id:
            return {
                "definitions": [
                    row[0]
                    for row in connection.execute(
                        "SELECT to_jsonb(d) FROM workflow_definitions d WHERE workspace_id=%s ORDER BY updated_at DESC LIMIT 20",
                        (workspace,),
                    ).fetchall()
                ]
            }
        result = store.definition(connection, workspace, definition_id)
        result["versions"] = [
            row[0]
            for row in connection.execute(
                "SELECT to_jsonb(v) FROM workflow_versions v WHERE definition_id=%s ORDER BY version DESC LIMIT 20",
                (definition_id,),
            ).fetchall()
        ]
        return result


def save_draft(
    app_connect, workspace, graph, definition_id=None, expected_revision=None
):
    app_connect = bounded_connect(app_connect)
    plan = validate_current(app_connect, graph)
    with app_connect() as connection:
        if definition_id:
            old = store.definition(connection, workspace, definition_id, lock=True)
            if old["draft_revision"] != expected_revision:
                store.conflict()
            connection.execute(
                "UPDATE workflow_definitions SET graph_json=%s::jsonb,draft_hash=%s,draft_revision=draft_revision+1,updated_at=now() WHERE definition_id=%s",
                (encoded(graph), plan["hash"], definition_id),
            )
        else:
            definition_id = str(uuid4())
            connection.execute(
                "INSERT INTO workflow_definitions(definition_id,workspace_id,draft_hash,graph_json) VALUES(%s,%s,%s,%s::jsonb)",
                (definition_id, workspace, plan["hash"], encoded(graph)),
            )
        return store.definition(connection, workspace, definition_id)


def inspect_draft(app_connect, workspace, definition_id):
    current = definitions(app_connect, workspace, definition_id)
    plan = validate_current(app_connect, current["graph_json"])
    return {
        "valid": True,
        "draft_revision": current["draft_revision"],
        "graph_hash": plan["hash"],
        "tool_pins": plan["tool_pins"],
    }


def publish(app_connect, dashboard, definition_id, expected_revision, test_run_id):
    app_connect = bounded_connect(app_connect)
    current = definitions(app_connect, dashboard.workspace_id, definition_id)
    with app_connect() as connection:
        tested = store.get_run(connection, dashboard, test_run_id)
        if scoped_comparison.is_scoped(tested):
            raise SourceRejected("comparison_draft_only")
    plan = validate_current(app_connect, current["graph_json"])
    with app_connect() as connection:
        draft = store.definition(
            connection, dashboard.workspace_id, definition_id, lock=True
        )
        if (
            draft["draft_revision"] != expected_revision
            or draft["draft_hash"] != plan["hash"]
        ):
            store.conflict()
        tested = store.get_run(connection, dashboard, test_run_id)
        if (
            tested["mode"] != "draft"
            or tested["status"] != "succeeded"
            or tested["definition_id"] != str(definition_id)
            or tested["graph_hash"] != draft["draft_hash"]
            or tested["scope_json"]["draft_revision"] != expected_revision
            or tested["pins_json"] != plan["tool_pins"]
        ):
            raise SourceRejected("graph_successful_test_required")
        number = connection.execute(
            "SELECT coalesce(max(version),0)+1 FROM workflow_versions WHERE definition_id=%s",
            (definition_id,),
        ).fetchone()[0]
        version_id = str(uuid4())
        connection.execute(
            "INSERT INTO workflow_versions(version_id,definition_id,version,graph_hash,graph_json,pins_json,test_run_id) VALUES(%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s)",
            (
                version_id,
                definition_id,
                number,
                draft["draft_hash"],
                encoded(draft["graph_json"]),
                encoded(plan["tool_pins"]),
                test_run_id,
            ),
        )
        return store.version(connection, dashboard.workspace_id, version_id)


def approval(app_connect, dashboard, dataset_id, kind):
    dataset = load_dataset(app_connect, dashboard.workspace_id, dataset_id)
    region = None
    if kind == "cost" or dashboard.kind == "cost":
        if (
            dashboard.kind != "cost"
            or str(dashboard.dataset_id) != str(dataset_id)
            or not dashboard.binding
            or dashboard.binding["source_id"] != str(dataset["source_id"])
        ):
            raise SourceRejected("graph_dataset_mismatch")
    if kind == "region":
        region = get_activation(app_connect, dashboard.workspace_id)
        if (
            dashboard.kind != "mini_erp"
            or not region
            or region["dataset_id"] != str(dataset_id)
        ):
            raise SourceRejected("graph_dataset_mismatch")
        region = activation_pin(region)
    return json_value(
        {
            "dataset_id": dataset["dataset_id"],
            "source_id": dataset["source_id"],
            "schema_fingerprint": dataset["schema_fingerprint"],
            "principal": dataset["principal"],
            "host": dataset["host"],
            "hostaddr": dataset["hostaddr"],
            "port": dataset["port"],
            "sslmode": dataset["sslmode"],
            "mapping_id": dataset["mapping_id"],
            "dashboard_id": dashboard.dashboard_id,
            "dashboard_kind": dashboard.kind,
            "binding": dashboard.binding,
            "region_activation": region,
            "policy": POLICY if kind == "cost" else None,
        }
    )


def activate(app_connect, dashboard, dataset_id, version_id):
    app_connect = bounded_connect(app_connect)
    with app_connect() as connection:
        published = store.version(connection, dashboard.workspace_id, version_id)
    validate_current(app_connect, published["graph_json"], published["pins_json"])
    approved = approval(
        app_connect, dashboard, dataset_id, published["graph_json"]["kind"]
    )
    with app_connect() as connection:
        # Serialize activation changes without overwriting previous approval identity.
        store.definition(
            connection, dashboard.workspace_id, published["definition_id"], lock=True
        )
        connection.execute(
            "UPDATE workflow_version_activations SET active=false,revision=revision+1 WHERE workspace_id=%s AND dataset_id=%s AND definition_id=%s AND active",
            (dashboard.workspace_id, dataset_id, published["definition_id"]),
        )
        activation_id = str(uuid4())
        connection.execute(
            "INSERT INTO workflow_version_activations(activation_id,workspace_id,dataset_id,definition_id,version_id,approval_json) VALUES(%s,%s,%s,%s,%s,%s::jsonb)",
            (
                activation_id,
                dashboard.workspace_id,
                dataset_id,
                published["definition_id"],
                version_id,
                encoded(approved),
            ),
        )
        return store.activation(connection, dashboard.workspace_id, activation_id)


def activations(app_connect, workspace, dataset_id):
    app_connect = bounded_connect(app_connect)
    load_dataset(app_connect, workspace, dataset_id)
    with app_connect() as connection:
        return {
            "activations": [
                row[0]
                for row in connection.execute(
                    "SELECT to_jsonb(a) FROM workflow_version_activations a WHERE workspace_id=%s AND dataset_id=%s ORDER BY created_at DESC LIMIT 20",
                    (workspace, dataset_id),
                ).fetchall()
            ]
        }


def deactivate(app_connect, workspace, activation_id, expected_revision):
    app_connect = bounded_connect(app_connect)
    with app_connect() as connection:
        active = store.activation(connection, workspace, activation_id, lock=True)
        if not active["active"] or active["revision"] != expected_revision:
            store.conflict()
        connection.execute(
            "UPDATE workflow_version_activations SET active=false,revision=revision+1 WHERE activation_id=%s",
            (activation_id,),
        )
        return store.activation(connection, workspace, activation_id)


def validate_scope(app_connect, dashboard, run, live=True):
    """Only reads; an abandoned deadline worker cannot checkpoint or launch a tool."""
    if scoped_comparison.is_scoped(run):
        scoped_comparison.validate(run)
    else:
        validate_current(app_connect, run["graph_json"], run["pins_json"])
    scope = run["scope_json"]
    with app_connect() as connection:
        owned = find_owned_dashboard(
            connection,
            dashboard.session_id,
            dashboard.workspace_id,
            dashboard.session_id,
            dashboard.dashboard_id,
        )
        if not owned or json_value(asdict(owned)) != scope["dashboard"]:
            raise SourceRejected("graph_scope_revoked")
        if run["activation_id"]:
            active = store.activation(
                connection, dashboard.workspace_id, run["activation_id"]
            )
            if not active["active"] or active != scope["activation"]:
                raise SourceRejected("graph_scope_revoked")
        if run["version_id"]:
            published = store.version(
                connection, dashboard.workspace_id, run["version_id"]
            )
            if (
                published["graph_hash"] != run["graph_hash"]
                or published["pins_json"] != run["pins_json"]
            ):
                raise SourceRejected("graph_pin_changed")
    current = approval(
        app_connect, dashboard, scope["dataset_id"], run["graph_json"]["kind"]
    )
    if current != scope["approval"]:
        raise SourceRejected("graph_scope_revoked")
    if live:
        dataset = (
            verify_binding(app_connect, dashboard)
            if dashboard.kind == "cost"
            else load_dataset(app_connect, dashboard.workspace_id, scope["dataset_id"])
        )
        connection = source_connection(dataset)
        try:
            with connection:
                connection.execute("SET TRANSACTION READ ONLY")
                connection.execute("SET LOCAL statement_timeout='5s'")
                principal, readonly = connection.execute(
                    "SELECT current_user,current_setting('transaction_read_only')::boolean"
                ).fetchone()
                if principal != dataset["principal"] or not readonly:
                    raise SourceRejected("graph_source_scope_invalid")
        finally:
            connection.close()


def comparison_replay(connection, dashboard, run_id):
    run = store.get_run(connection, dashboard, run_id)
    scoped_comparison.validate(run, live=False)
    if run["scope_json"]["dashboard"] != json_value(asdict(dashboard)):
        raise SourceRejected("graph_scope_revoked")


def comparison_existing(app_connect, dashboard, body):
    with bounded_connect(app_connect)() as connection:
        connection.execute("SELECT 1 FROM browser_sessions WHERE session_id=%s FOR UPDATE", (dashboard.session_id,))
        old = connection.execute(
            "SELECT run_id,request_hash FROM workflow_graph_runs WHERE session_id=%s AND idempotency_key=%s",
            (dashboard.session_id, body["idempotency_key"])).fetchone()
        if old:
            if old[1] != digest({"body": body, "retry_of": None}):
                store.conflict()
            comparison_replay(connection, dashboard, old[0])
            return store.public_run(connection, dashboard, old[0])
        return None


def start(
    app_connect,
    dashboard,
    state,
    body,
    retry_of=None,
    *,
    origin_turn_id=None,
    origin_revision=None,
    comparison_snapshot=None,
    state_loader=None,
):
    app_connect = bounded_connect(app_connect)
    request_hash = digest({"body": body, "retry_of": retry_of})
    with app_connect() as connection:
        # Session row lock also covers concurrent requests with the same start key.
        connection.execute(
            "SELECT 1 FROM browser_sessions WHERE session_id=%s FOR UPDATE",
            (dashboard.session_id,),
        )
        if origin_turn_id is not None:
            # Internal Chat linkage only; public start schemas forbid these arguments.
            origin = connection.execute(
                """SELECT w.phase,w.revision,w.run_key,w.context_json,t.analysis_state
                FROM chat_workflow_turns w JOIN chat_turns t USING(turn_id)
                WHERE w.turn_id=%s AND t.session_id=%s AND t.superset_dashboard_id=%s
                FOR UPDATE OF w""",
                (origin_turn_id, dashboard.session_id, dashboard.dashboard_id),
            ).fetchone()
            if not origin or origin[0] != "ready" or origin[1] != origin_revision:
                store.conflict()
            if (
                retry_of is not None
                or body
                != {
                    "mode": "published",
                    "activation_id": origin[3]["activation_id"],
                    "inputs": origin[3]["inputs"],
                    "idempotency_key": str(origin[2]),
                }
                or state != origin[4]
            ):
                raise SourceRejected("chat_scope_invalid")
            if origin[3].get("requires_approval"):
                row = connection.execute("""SELECT active_tabs,filters,revision,observed_at,
                    superset_filter_state_key,chart_selection FROM analysis_states
                    WHERE session_id=%s AND superset_dashboard_id=%s FOR UPDATE""",
                    (dashboard.session_id, dashboard.dashboard_id)).fetchone()
                snapshot = origin[4]
                if (not row or list(row[:3]) != [snapshot["active_tabs"], snapshot["filters"], snapshot["revision"]]
                    or row[3].isoformat() != snapshot["observed_at"]
                    or row[4] != snapshot["superset_filter_state_key"]
                    or row[5] != snapshot.get("chart_selection")):
                    raise SourceRejected("chat_approval_scope_changed")
        old = connection.execute(
            "SELECT run_id,request_hash FROM workflow_graph_runs WHERE session_id=%s AND idempotency_key=%s",
            (dashboard.session_id, body["idempotency_key"]),
        ).fetchone()
        if old:
            if old[1] != request_hash:
                store.conflict()
            if comparison_snapshot is not None:
                comparison_replay(connection, dashboard, old[0])
            return store.public_run(connection, dashboard, old[0])
        if comparison_snapshot is not None:
            if retry_of or origin_turn_id is not None or state_loader is None:
                raise SourceRejected("comparison_draft_only")
            scoped_comparison.validate_capture(comparison_snapshot)
            state = state_loader(connection)
            if state["revision"] != body["expected_state_revision"]:
                store.conflict()
        active, version_id = None, None
        if retry_of:
            old_run = store.get_run(connection, dashboard, retry_of, lock=True)
            if scoped_comparison.is_scoped(old_run):
                raise SourceRejected("comparison_draft_only")
            store.expire_run(connection, old_run)
            if old_run["status"] not in {"failed", "cancelled"}:
                store.conflict()
            graph, definition_id, version_id, active = (
                old_run["graph_json"],
                old_run["definition_id"],
                old_run["version_id"],
                old_run["scope_json"]["activation"],
            )
            mode, inputs, state, dataset_id = (
                old_run["mode"],
                old_run["inputs_json"],
                old_run["scope_json"]["state"],
                old_run["scope_json"]["dataset_id"],
            )
            validate_scope(app_connect, dashboard, old_run, live=False)
        elif comparison_snapshot is not None:
            graph, definition_id, mode, inputs, dataset_id = (
                scoped_comparison.fixed_graph(), str(uuid4()), "draft", {}, body["dataset_id"]
            )
        elif body["mode"] == "draft":
            draft = store.definition(
                connection, dashboard.workspace_id, body["definition_id"]
            )
            if draft["draft_revision"] != body["draft_revision"]:
                store.conflict()
            graph, definition_id, mode, inputs, dataset_id = (
                draft["graph_json"],
                draft["definition_id"],
                "draft",
                body["inputs"],
                body["dataset_id"],
            )
        else:
            active = store.activation(
                connection, dashboard.workspace_id, body["activation_id"]
            )
            if not active["active"]:
                raise SourceRejected("graph_activation_required")
            published = store.version(
                connection, dashboard.workspace_id, active["version_id"]
            )
            graph, definition_id, version_id = (
                published["graph_json"],
                published["definition_id"],
                published["version_id"],
            )
            mode, inputs, dataset_id = "published", body["inputs"], active["dataset_id"]
            validate_current(app_connect, graph, published["pins_json"])
        plan = validate_graph(graph) if comparison_snapshot is not None else validate_current(app_connect, graph)
        validate_inputs(graph, inputs)
        approved = approval(app_connect, dashboard, dataset_id, graph["kind"])
        if active and active["approval_json"] != approved:
            raise SourceRejected("graph_scope_revoked")
        scope = {
            "dashboard": json_value(asdict(dashboard)),
            "state": state,
            "dataset_id": str(dataset_id),
            "draft_revision": old_run["scope_json"]["draft_revision"]
            if retry_of
            else (1 if comparison_snapshot is not None else body.get("draft_revision")),
            "source_id": approved["source_id"],
            "approval": approved,
            "activation": active,
        }
        if origin_turn_id is not None and origin[3].get("requires_approval"):
            scope["period_approval"] = {"evidence_turn_id": origin[3]["evidence_turn_id"],
                "workflow_turn_id": origin_turn_id, "state_revision": state["revision"]}
        run_id = str(uuid4())
        if comparison_snapshot is not None:
            scope["authorization_kind"] = scoped_comparison.AUTHORIZATION
            candidate = {"run_id": run_id, "workspace_id": dashboard.workspace_id,
                "session_id": dashboard.session_id, "superset_dashboard_id": dashboard.dashboard_id,
                "definition_id": definition_id, "mode": mode, "version_id": None,
                "activation_id": None, "retry_of": None, "graph_json": graph,
                "graph_hash": plan["hash"], "pins_json": plan["tool_pins"],
                "scope_json": scope, "inputs_json": inputs}
            scope["comparison_binding"] = scoped_comparison.bind(candidate, comparison_snapshot)
            scoped_comparison.validate(candidate)
            connection.execute(
                "INSERT INTO workflow_definitions(definition_id,workspace_id,draft_hash,graph_json) VALUES(%s,%s,%s,%s::jsonb)",
                (definition_id, dashboard.workspace_id, plan["hash"], encoded(graph)))
        connection.execute(
            """INSERT INTO workflow_graph_runs(run_id,session_id,superset_dashboard_id,workspace_id,definition_id,version_id,activation_id,mode,graph_hash,graph_json,pins_json,scope_json,inputs_json,cursor,idempotency_key,request_hash,retry_of)
          VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s::jsonb,%s,%s,%s,%s)""",
            (
                run_id,
                dashboard.session_id,
                dashboard.dashboard_id,
                dashboard.workspace_id,
                definition_id,
                version_id,
                active["activation_id"] if active else None,
                mode,
                plan["hash"],
                encoded(graph),
                encoded(plan["tool_pins"]),
                encoded(scope),
                encoded(inputs),
                plan["start"],
                body["idempotency_key"],
                request_hash,
                retry_of,
            ),
        )
        for node_id in plan["nodes"]:
            connection.execute(
                "INSERT INTO workflow_node_runs(run_id,node_id) VALUES(%s,%s)",
                (run_id, node_id),
            )
        if origin_turn_id is not None:
            connection.execute(
                "UPDATE chat_workflow_turns SET graph_run_id=%s,phase='running',revision=revision+1 WHERE turn_id=%s",
                (run_id, origin_turn_id),
            )
        return store.public_run(connection, dashboard, run_id)


def history(app_connect, dashboard, run_id=None):
    app_connect = bounded_connect(app_connect)
    with app_connect() as connection:
        if run_id:
            return store.public_run(connection, dashboard, run_id)
        ids = connection.execute(
            "SELECT run_id FROM workflow_graph_runs WHERE session_id=%s AND superset_dashboard_id=%s ORDER BY created_at DESC LIMIT 10",
            (dashboard.session_id, dashboard.dashboard_id),
        ).fetchall()
        return {
            "runs": [store.public_run(connection, dashboard, row[0]) for row in ids]
        }


def cancel(app_connect, dashboard, run_id, expected_revision):
    app_connect = bounded_connect(app_connect)
    with app_connect() as connection:
        run = store.get_run(connection, dashboard, run_id, lock=True)
        if run["revision"] != expected_revision or run["status"] not in {
            "running",
            "waiting_input",
        }:
            store.conflict()
        connection.execute(
            "UPDATE workflow_graph_runs SET status='cancelled',revision=revision+1,lease_id=NULL,lease_until=NULL,finished_at=now(),updated_at=now(),output_json=NULL WHERE run_id=%s",
            (run_id,),
        )
        connection.execute(
            "UPDATE workflow_node_runs SET status='cancelled',error='graph_cancelled',finished_at=now() WHERE run_id=%s AND status IN ('running','waiting_input')",
            (run_id,),
        )
        return store.public_run(connection, dashboard, run_id)


def acquire(app_connect, dashboard, run_id, expected_revision, values):
    with app_connect() as connection:
        run = store.get_run(connection, dashboard, run_id, lock=True)
        if run["revision"] != expected_revision:
            store.conflict()
        if store.expire_run(connection, run):
            return None
        expected = "waiting_input" if values is not None else "running"
        if run["status"] != expected or run["lease_id"]:
            store.conflict()
        if values is not None:
            node = next(
                item
                for item in run["graph_json"]["nodes"]
                if item["id"] == run["cursor"]
            )
            validate_inputs(run["graph_json"], values)
            if (
                node["type"] != "require_input"
                or set(values) != {node["key"]}
                or node["key"] in run["inputs_json"]
            ):
                raise SourceRejected("graph_input_invalid")
            run["inputs_json"].update(values)
        remaining = RUN_SECONDS - run["charged_seconds"]
        active = min(SEGMENT_ACTIVE_SECONDS, remaining - TERMINATION_SECONDS)
        if active <= 0:
            connection.execute(
                "UPDATE workflow_graph_runs SET status='failed',error='graph_budget_exceeded',revision=revision+1,finished_at=now() WHERE run_id=%s",
                (run_id,),
            )
            return None
        reservation = active + TERMINATION_SECONDS
        lease_id = str(uuid4())
        connection.execute(
            """UPDATE workflow_graph_runs SET status='running',revision=revision+1,generation=generation+1,
          lease_id=%s,lease_until=now()+interval '60 seconds',charged_seconds=charged_seconds+%s,
          inputs_json=%s::jsonb,updated_at=now() WHERE run_id=%s""",
            (lease_id, reservation, encoded(run["inputs_json"]), run_id),
        )
        run.update(
            lease_id=lease_id,
            generation=run["generation"] + 1,
            reservation=reservation,
            active_limit=active,
            charged_before=run["charged_seconds"],
        )
        return run


def current_lease(app_connect, dashboard, run):
    with app_connect() as connection:
        current = store.get_run(connection, dashboard, run["run_id"])
    return (
        current["status"] == "running"
        and current["lease_id"] == run["lease_id"]
        and not current["stale"]
    )


def checkpoint(
    app_connect,
    dashboard,
    run,
    updates,
    cursor,
    status,
    output,
    error,
    elapsed,
    successful,
    cancelled,
    deadline,
):
    def check_deadline():
        if cancelled.is_set() or time.monotonic() >= deadline:
            raise SourceRejected("graph_checkpoint_unavailable")

    with app_connect() as connection:
        check_deadline()
        current = store.get_run(connection, dashboard, run["run_id"], lock=True)
        if (
            current["status"] != "running"
            or current["lease_id"] != run["lease_id"]
            or current["stale"]
        ):
            return store.public_run(connection, dashboard, run["run_id"])
        if successful:
            try:
                validate_scope(app_connect, dashboard, current if scoped_comparison.is_scoped(current) else run, live=False)
            except SourceRejected as failure:
                updates, status, output, error, successful = (
                    [],
                    "failed",
                    None,
                    failure.reason,
                    False,
                )
        check_deadline()
        total_bytes = sum(
            len(encoded(item["output"]).encode())
            for item in updates
            if item["output"] is not None
        )
        if current["result_bytes"] + total_bytes > MAX_BYTES:
            updates, status, output, error, successful = (
                [],
                "failed",
                None,
                "graph_result_budget_exceeded",
                False,
            )
            total_bytes = 0
        for item in updates:
            check_deadline()
            connection.execute(
                "UPDATE workflow_node_runs SET status=%s,input_json=%s::jsonb,output_json=%s::jsonb,error=%s,started_at=coalesce(started_at,now()),finished_at=CASE WHEN %s='waiting_input' THEN NULL ELSE now() END WHERE run_id=%s AND node_id=%s AND status IN ('pending','running','waiting_input')",
                (
                    item["status"],
                    encoded(item["input"]),
                    encoded(item["output"]) if item["output"] is not None else None,
                    item.get("error"),
                    item["status"],
                    run["run_id"],
                    item["id"],
                ),
            )
        if status in {"succeeded", "failed"}:
            connection.execute(
                "UPDATE workflow_node_runs SET status=%s,error=%s,finished_at=now() WHERE run_id=%s AND status='running'",
                ("failed" if status == "failed" else "succeeded", error, run["run_id"]),
            )
        if status == "succeeded":
            connection.execute(
                "UPDATE workflow_node_runs SET status='skipped',finished_at=now() WHERE run_id=%s AND status='pending'",
                (run["run_id"],),
            )
        else:
            plan = validate_graph(run["graph_json"])
            reachable, frontier = set(), [cursor]
            while frontier:
                node_id = frontier.pop()
                if node_id not in reachable:
                    reachable.add(node_id)
                    frontier.extend(plan["next"][node_id].values())
            connection.execute(
                "UPDATE workflow_node_runs SET status='skipped',finished_at=now() WHERE run_id=%s AND status='pending' AND NOT(node_id=ANY(%s))",
                (run["run_id"], list(reachable)),
            )
        # Success refunds unused reservation; failure/crash never does. Final DB time is
        # not measured yet, so its full 8s reservation remains charged (not 'actual').
        charged = (
            min(run["reservation"], elapsed + CHECKPOINT_SECONDS)
            if successful
            else run["reservation"]
        )
        connection.execute(
            """UPDATE workflow_graph_runs SET cursor=%s,status=%s,output_json=%s::jsonb,error=%s,
          lease_id=NULL,lease_until=NULL,charged_seconds=%s,result_bytes=result_bytes+%s,segment_json=%s::jsonb,updated_at=now(),
          finished_at=CASE WHEN %s IN ('succeeded','failed') THEN now() ELSE NULL END WHERE run_id=%s""",
            (
                cursor,
                status,
                encoded(output) if output is not None else None,
                error,
                run["charged_before"] + charged,
                total_bytes,
                encoded(
                    {
                        "measured_execution_seconds": elapsed,
                        "unmeasured_checkpoint_reservation_seconds": CHECKPOINT_SECONDS,
                        "segment_reserved_seconds": run["reservation"],
                        "segment_charged_seconds": charged,
                        "settlement": "measured_plus_checkpoint_reservation"
                        if successful
                        else "failure_no_refund",
                    }
                ),
                status,
                run["run_id"],
            ),
        )
        result = store.public_run(connection, dashboard, run["run_id"])
        check_deadline()  # The abandoned worker must roll back, not commit late success.
        connection.execute(
            "SELECT set_config('statement_timeout',%s,true)",
            (str(max(1, int((deadline - time.monotonic()) * 1000))) + "ms",),
        )
        check_deadline()
        return result


def begin_call(app_connect, dashboard, run, node, arguments):
    with app_connect() as connection:
        current = store.get_run(connection, dashboard, run["run_id"], lock=True)
        if (
            current["lease_id"] != run["lease_id"]
            or current["status"] != "running"
            or current["stale"]
        ):
            raise SourceRejected("graph_scope_revoked")
        if current["tool_calls"] >= 20:
            raise SourceRejected("graph_budget_exceeded")
        call_id = str(uuid4())
        changed = connection.execute(
            "UPDATE workflow_node_runs SET status='running',input_json=%s::jsonb,mcp_run_id=%s,started_at=now() WHERE run_id=%s AND node_id=%s AND status='pending'",
            (encoded(arguments), call_id, run["run_id"], node["id"]),
        )
        if changed.rowcount != 1:
            raise SourceRejected("graph_scope_revoked")
        connection.execute(
            "UPDATE workflow_graph_runs SET tool_calls=tool_calls+1 WHERE run_id=%s",
            (run["run_id"],),
        )
        return call_id


async def advance(app_connect, dashboard, run_id, expected_revision, values=None):
    app_connect = bounded_connect(app_connect)
    run = await anyio.to_thread.run_sync(
        acquire,
        app_connect,
        dashboard,
        run_id,
        expected_revision,
        values,
        abandon_on_cancel=True,
    )
    if run is None:
        return history(app_connect, dashboard, run_id)
    started = time.monotonic()
    updates, output, error, status, successful = [], None, None, "running", False
    cursor = run["cursor"]
    attempted = None
    try:
        with anyio.fail_after(run["active_limit"]):
            await anyio.to_thread.run_sync(
                validate_scope, app_connect, dashboard, run, abandon_on_cancel=True
            )
            plan = validate_graph(run["graph_json"])
            with app_connect() as connection:
                stored = store.nodes(connection, run_id)
            results = {
                key: item["output_json"]
                for key, item in stored.items()
                if item["status"] == "succeeded"
            }
            called = False
            while True:
                await anyio.lowlevel.checkpoint()
                if not await anyio.to_thread.run_sync(
                    current_lease, app_connect, dashboard, run, abandon_on_cancel=True
                ):
                    raise SourceRejected("graph_scope_revoked")
                node = plan["nodes"][cursor]
                kind, inputs, branch = node["type"], {}, "next"
                if kind == "mcp_call" and called:
                    break
                attempted = cursor
                if kind == "mcp_call":
                    inputs = {
                        key: resolve_value(value, results)
                        for key, value in node["arguments"].items()
                    }
                    call_id = await anyio.to_thread.run_sync(
                        begin_call,
                        app_connect,
                        dashboard,
                        run,
                        node,
                        inputs,
                        abandon_on_cancel=True,
                    )
                    graph_scope = {
                        key: run[key]
                        for key in (
                            "version_id",
                            "activation_id",
                            "graph_hash",
                            "lease_id",
                            "generation",
                        )
                    }
                    graph_scope.update(run_id=run_id, node_id=cursor)
                    async with anyio.create_task_group() as tasks:

                        async def watch_cancel():
                            while True:
                                await anyio.sleep(0.25)
                                if not await anyio.to_thread.run_sync(
                                    current_lease,
                                    app_connect,
                                    dashboard,
                                    run,
                                    abandon_on_cancel=True,
                                ):
                                    tasks.cancel_scope.cancel()
                                    return

                        tasks.start_soon(watch_cancel)
                        called_result = await test_call(
                            app_connect,
                            dashboard,
                            run["scope_json"]["state"],
                            node["tool"]["server_id"],
                            node["tool"]["tool_name"],
                            node["tool"]["revision"],
                            inputs,
                            graph_scope=graph_scope,
                            call_id=call_id,
                            active_timeout=max(
                                0.001,
                                run["active_limit"] - (time.monotonic() - started),
                            ),
                        )
                        tasks.cancel_scope.cancel()
                    if not await anyio.to_thread.run_sync(
                        current_lease,
                        app_connect,
                        dashboard,
                        run,
                        abandon_on_cancel=True,
                    ):
                        raise SourceRejected("graph_scope_revoked")
                    if called_result["status"] != "succeeded":
                        raise SourceRejected(
                            called_result["error"] or "graph_tool_failed"
                        )
                    result, called = called_result["output"], True
                elif kind == "input":
                    result = {
                        key: run["inputs_json"].get(key)
                        for key in run["graph_json"]["inputs"]
                    }
                elif kind == "require_input":
                    if node["key"] not in run["inputs_json"]:
                        updates.append(
                            {
                                "id": cursor,
                                "status": "waiting_input",
                                "input": {
                                    "key": node["key"],
                                    "prompt": node["prompt"],
                                    "choices": run["graph_json"]["inputs"][node["key"]],
                                },
                                "output": None,
                            }
                        )
                        status = "waiting_input"
                        break
                    result = {"value": run["inputs_json"][node["key"]]}
                elif kind == "condition":
                    resolve_type = lambda value: value_type(
                        value, plan["nodes"], run["graph_json"]["inputs"], set(results)
                    )
                    result = {
                        "value": evaluate(node["predicate"], results, resolve_type)
                    }
                    branch = "true" if result["value"] else "false"
                else:
                    result = {
                        key: resolve_value(value, results)
                        for key, value in node["values"].items()
                    }
                    validate_output(run["graph_json"], result)
                    output, status = result, "succeeded"
                results[cursor] = result
                updates.append(
                    {
                        "id": cursor,
                        "status": "succeeded",
                        "input": inputs,
                        "output": result,
                    }
                )
                if status == "succeeded":
                    break
                cursor = plan["next"][cursor][branch]
            successful = True
    except SourceRejected as failure:
        error, status = failure.reason, "failed"
    except TimeoutError:
        error, status = "graph_timeout", "failed"
    except Exception:
        error, status = "graph_execution_failed", "failed"
    except BaseException:
        error, status = "graph_cancelled", "failed"
        raise
    finally:
        cancelled = Event()
        if (
            status == "failed"
            and attempted == cursor
            and not any(item["id"] == cursor for item in updates)
        ):
            updates.append(
                {
                    "id": cursor,
                    "status": "failed",
                    "input": None,
                    "output": None,
                    "error": error,
                }
            )
        try:
            with anyio.fail_after(CHECKPOINT_SECONDS, shield=True):
                result = await anyio.to_thread.run_sync(
                    checkpoint,
                    app_connect,
                    dashboard,
                    run,
                    updates,
                    cursor,
                    status,
                    output,
                    error,
                    time.monotonic() - started,
                    successful,
                    cancelled,
                    time.monotonic() + CHECKPOINT_SECONDS,
                    abandon_on_cancel=True,
                )
        except TimeoutError:
            raise SourceRejected("graph_checkpoint_unavailable") from None
        finally:
            cancelled.set()
    return result
