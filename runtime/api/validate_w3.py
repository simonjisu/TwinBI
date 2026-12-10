"""W3 public lifecycle and small typed/fencing counterexamples on synthetic data."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from decimal import Decimal
import json
import os
from pathlib import Path
import signal
import time
from uuid import uuid4

import anyio

from analysis_scope import connect, find_owned_dashboard
from postgres_source import SourceRejected
from validate_m2_2 import client, request, require
from validate_m3_4 import relay_request
from workflow_graph import evaluate, literal, validate_graph, validate_output


def sample_graph(tools):
    def tool(name):
        return {key: tools[name][key] for key in ("server_id", "tool_name", "revision")}

    def ref(node, *path):
        return {"node": node, "path": list(path)}

    def text(value):
        return {"literal": value, "type": "text"}

    def output(node_id, conclusion):
        return {
            "id": node_id,
            "type": "output",
            "values": {
                "profit": ref("summary", "result", "current", "gross_profit"),
                "gap": ref("compare", "result", "profit_gap"),
                "conclusion": text(conclusion),
            },
        }

    nodes = [
        {"id": "start", "type": "input"},
        {
            "id": "summary",
            "type": "mcp_call",
            "tool": tool("cost.summarize_product"),
            "arguments": {},
        },
        {
            "id": "compare",
            "type": "mcp_call",
            "tool": tool("cost.compare_margin_target"),
            "arguments": {"summary_run_id": ref("summary", "run_id")},
        },
        {
            "id": "computable",
            "type": "condition",
            "predicate": {
                "op": "ne",
                "left": ref("compare", "result", "status"),
                "right": text("not_computable"),
            },
        },
        {
            "id": "below",
            "type": "condition",
            "predicate": {
                "op": "eq",
                "left": ref("compare", "result", "status"),
                "right": text("below_target"),
            },
        },
        {
            "id": "review",
            "type": "require_input",
            "key": "decision",
            "prompt": "목표 미달을 확인했습니다. 추가 조사 여부를 선택하세요.",
        },
        output("reviewed", "review_required"),
        output("normal", "target_met"),
        output("unknown", "not_computable"),
    ]
    edges = [
        ("start", "summary", "next"),
        ("summary", "compare", "next"),
        ("compare", "computable", "next"),
        ("computable", "below", "true"),
        ("computable", "unknown", "false"),
        ("below", "review", "true"),
        ("below", "normal", "false"),
        ("review", "reviewed", "next"),
    ]
    return {
        "schema_version": 1,
        "name": "상품 원가 점검",
        "purpose": "합성 승인 목표와 비교하고 다음 업무 선택을 기다립니다.",
        "kind": "cost",
        "policy": "hanbit_cost_v1",
        "inputs": {"decision": ["investigate", "finish"]},
        "outputs": {
            "profit": "decimal:KRW",
            "gap": "decimal:KRW",
            "conclusion": "text",
        },
        "nodes": nodes,
        "edges": [
            {"id": f"edge_{index}", "from": a, "to": b, "branch": branch}
            for index, (a, b, branch) in enumerate(edges)
        ],
    }


def native_graph(left="1.0", right="1", op="eq"):
    return {
        "schema_version": 1,
        "name": "typed native",
        "purpose": "decimal comparison proof",
        "kind": "native",
        "policy": None,
        "inputs": {},
        "outputs": {"answer": "text"},
        "nodes": [
            {"id": "start", "type": "input"},
            {
                "id": "choice",
                "type": "condition",
                "predicate": {
                    "op": op,
                    "left": {"literal": left, "type": "decimal:KRW"},
                    "right": {"literal": right, "type": "decimal:KRW"},
                },
            },
            {
                "id": "yes",
                "type": "output",
                "values": {"answer": {"literal": "yes", "type": "text"}},
            },
            {
                "id": "no",
                "type": "output",
                "values": {"answer": {"literal": "no", "type": "text"}},
            },
        ],
        "edges": [
            {"id": "one", "from": "start", "to": "choice", "branch": "next"},
            {"id": "two", "from": "choice", "to": "yes", "branch": "true"},
            {"id": "three", "from": "choice", "to": "no", "branch": "false"},
        ],
    }


def main():
    alpha, other, beta = (
        client("user_alpha", "ws_alpha"),
        client("user_alpha", "ws_alpha"),
        client("user_beta", "ws_beta"),
    )
    _, session = request(alpha, "GET", "/api/session")
    cost = next(item for item in session["dashboards"] if item["kind"] == "cost")
    dashboard_id = cost["superset_dashboard_id"]
    with connect() as connection:
        owned = find_owned_dashboard(
            connection,
            session["session_id"],
            "ws_alpha",
            session["session_id"],
            dashboard_id,
        )
    dataset_id = str(owned.dataset_id)
    base = f"/api/workspaces/ws_alpha/sessions/{session['session_id']}/dashboards/{dashboard_id}"
    registry = "/api/workspaces/ws_alpha/workflow-definitions"
    runs = base + "/graph-runs"
    _, csrf = request(alpha, "GET", "/api/v1/security/csrf_token/")

    def ok(method, path, body=None, browser=alpha, status=200):
        observed, result = request(browser, method, path, body)
        require(
            observed == status, f"{method} {path}: {observed} != {status}: {result}"
        )
        return result

    def select(product="A", month=1769904000000):
        masks = {}
        for key, column, values in (
            ("product", "product", [product]),
            ("month", "invoice_month", [month]),
        ):
            native_id = "NATIVE_FILTER-cost-" + key
            masks[native_id] = {
                "id": native_id,
                "extraFormData": {
                    "filters": [{"col": column, "op": "IN", "val": values}]
                },
                "filterState": {"value": values},
            }
        status, _ = relay_request(
            alpha,
            "POST",
            f"/api/v1/dashboard/{dashboard_id}/filter_state?tab_id=w3",
            {"value": json.dumps(masks)},
            csrf["result"],
        )
        require(status == 201, "BI selection")

    def draft_start(draft, inputs=None, key=None):
        body = {
            "mode": "draft",
            "definition_id": draft["definition_id"],
            "draft_revision": draft["draft_revision"],
            "dataset_id": dataset_id,
            "inputs": inputs or {},
            "idempotency_key": key or str(uuid4()),
        }
        return ok("POST", runs, body), body

    def drive(run):
        for _ in range(20):
            if run["status"] != "running":
                return run
            run = ok(
                "POST",
                runs + "/" + run["run_id"] + "/advance",
                {"expected_revision": run["revision"]},
            )
        raise AssertionError("runner did not terminate")

    ok("POST", "/api/workspaces/ws_alpha/functions/refresh")
    tools = {
        item["tool_name"]: item
        for item in ok("GET", "/api/workspaces/ws_alpha/functions")["functions"]
    }
    graph = sample_graph(tools)
    validate_graph(graph)
    for left, right, op, expected in (
        ("1.0", "1", "eq", True),
        ("0.40", "0.4", "ne", False),
        ("10", "2", "gt", True),
    ):
        predicate = native_graph(left, right, op)["nodes"][1]["predicate"]
        require(
            evaluate(predicate, {}, literal) is expected, "typed decimal comparison"
        )
    try:
        validate_output({"outputs": {"required": "choice"}}, {"required": None})
    except SourceRejected:
        pass
    else:
        raise AssertionError("nonnullable graph output accepted")

    bad_graphs = []
    changed = deepcopy(graph)
    changed["schema_version"] = True
    bad_graphs.append(changed)
    changed = deepcopy(graph)
    changed["nodes"].append(changed["nodes"][0])
    bad_graphs.append(changed)
    changed = deepcopy(graph)
    changed["edges"][0]["to"] = "missing"
    bad_graphs.append(changed)
    changed = deepcopy(graph)
    changed["edges"][0]["to"] = "start"
    bad_graphs.append(changed)
    changed = deepcopy(graph)
    changed["nodes"][2]["arguments"]["summary_run_id"]["path"] = [
        "evidence",
        "dataset_id",
    ]
    bad_graphs.append(changed)
    changed = deepcopy(graph)
    changed["nodes"][2]["tool"]["revision"] = "0" * 64
    bad_graphs.append(changed)
    changed = deepcopy(graph)
    changed["outputs"]["profit"] = "decimal:ratio"
    bad_graphs.append(changed)
    changed = deepcopy(graph)
    changed["nodes"][7]["values"]["profit"] = {"node": "review", "path": ["value"]}
    bad_graphs.append(changed)
    for bad in bad_graphs:
        ok("POST", registry, {"graph": bad}, status=422)

    select()
    draft = ok("POST", registry, {"graph": graph})
    ok("POST", registry + "/" + draft["definition_id"] + "/validate", {})
    run, body = draft_start(draft)
    require(ok("POST", runs, body)["run_id"] == run["run_id"], "start idempotency")
    ok("POST", runs, {**body, "inputs": {"decision": "finish"}}, status=409)
    first_revision = run["revision"]
    run = ok(
        "POST",
        runs + "/" + run["run_id"] + "/advance",
        {"expected_revision": first_revision},
    )
    require(
        run["status"] == "running" and run["tool_calls"] == 1,
        "one MCP call per segment",
    )
    ok(
        "POST",
        runs + "/" + run["run_id"] + "/advance",
        {"expected_revision": first_revision},
        status=409,
    )
    summary = next(node for node in run["nodes"] if node["node_id"] == "summary")[
        "output_json"
    ]
    for field, value in {
        "quantity": "80",
        "revenue": "16000",
        "cogs": "9600",
        "gross_profit": "6400",
        "margin_rate": "0.4",
        "unit_cost": "120",
    }.items():
        require(
            Decimal(summary["result"]["current"][field]) == Decimal(value),
            "literal A February oracle",
        )
    select("B")
    run = drive(run)
    require(
        run["status"] == "waiting_input" and run["tool_calls"] == 2,
        "business input wait",
    )
    comparison = next(node for node in run["nodes"] if node["node_id"] == "compare")[
        "output_json"
    ]
    require(
        Decimal(comparison["result"]["profit_gap"]) == -800
        and Decimal(comparison["result"]["target_profit"]) == 7200
        and Decimal(comparison["result"]["margin_gap_percentage_points"]) == -5,
        "saved summary target oracle",
    )
    require(
        comparison["input"]["products"] == ["A"]
        and comparison["evidence"]["erp_reaggregated"] is False,
        "BI change does not reaggregate",
    )
    require(
        next(node for node in run["nodes"] if node["node_id"] == "normal")["status"]
        == "skipped",
        "unchosen branch skipped",
    )
    ok(
        "POST",
        runs + "/" + run["run_id"] + "/resume",
        {"expected_revision": run["revision"], "values": {"decision": "credential"}},
        status=422,
    )
    resume_body = {
        "expected_revision": run["revision"],
        "values": {"decision": "investigate"},
    }
    run = ok("POST", runs + "/" + run["run_id"] + "/resume", resume_body)
    require(
        run["status"] == "succeeded" and Decimal(run["output_json"]["profit"]) == 6400,
        "wait resumes original snapshot",
    )
    ok("POST", runs + "/" + run["run_id"] + "/resume", resume_body, status=409)
    ok("GET", runs + "/" + run["run_id"], browser=other, status=404)
    ok(
        "GET",
        registry.replace("ws_alpha", "ws_beta") + "/" + draft["definition_id"],
        browser=beta,
        status=404,
    )
    version = ok(
        "POST",
        registry + "/" + draft["definition_id"] + "/publish",
        {
            "expected_revision": 1,
            "test_run_id": run["run_id"],
            "dashboard_id": dashboard_id,
        },
    )
    activation_path = (
        f"/api/workspaces/ws_alpha/datasets/{dataset_id}/workflow-version-activations"
    )
    active = ok(
        "POST",
        activation_path,
        {"version_id": version["version_id"], "dashboard_id": dashboard_id},
    )
    edited = deepcopy(graph)
    edited["name"] = "new draft only"
    draft = ok(
        "PUT",
        registry + "/" + draft["definition_id"],
        {"expected_revision": 1, "graph": edited},
    )
    persisted = ok("GET", registry + "/" + draft["definition_id"])
    require(
        persisted["versions"][0]["graph_json"] == graph, "immutable published graph"
    )
    ok(
        "POST",
        registry + "/" + draft["definition_id"] + "/publish",
        {
            "expected_revision": 2,
            "test_run_id": run["run_id"],
            "dashboard_id": dashboard_id,
        },
        status=422,
    )

    # E2's normal March append is part of this synthetic runtime, not a DB mutation here.
    select("A", 1772323200000)
    published = ok(
        "POST",
        runs,
        {
            "mode": "published",
            "activation_id": active["activation_id"],
            "inputs": {},
            "idempotency_key": str(uuid4()),
        },
    )
    published = drive(published)
    require(
        published["status"] == "succeeded"
        and published["output_json"]["conclusion"] == "target_met"
        and Decimal(published["output_json"]["profit"]) == 1000,
        "actual MCP normal branch March oracle",
    )

    # Native-only execution uses the same lifecycle, graph parser and version proof.
    simple = ok("POST", registry, {"graph": native_graph()})
    native, _ = draft_start(simple)
    native = drive(native)
    require(
        native["output_json"] == {"answer": "yes"} and native["tool_calls"] == 0,
        "native graph",
    )
    pending, _ = draft_start(simple)
    cancelled = ok(
        "POST",
        runs + "/" + pending["run_id"] + "/cancel",
        {"expected_revision": pending["revision"]},
    )
    require(cancelled["status"] == "cancelled", "cancel checkpoint")
    key = str(uuid4())
    retried = ok(
        "POST", runs + "/" + pending["run_id"] + "/retry", {"idempotency_key": key}
    )
    require(
        retried["retry_of"] == pending["run_id"]
        and retried["run_id"] != pending["run_id"],
        "retry is new run",
    )
    require(
        ok("POST", runs + "/" + pending["run_id"] + "/retry", {"idempotency_key": key})[
            "run_id"
        ]
        == retried["run_id"],
        "retry idempotency",
    )
    require(drive(retried)["status"] == "succeeded", "retry executes")

    missing = native_graph()
    missing["inputs"] = {"decision": ["investigate", "finish"]}
    missing["outputs"] = {"answer": "choice"}
    for node in missing["nodes"][-2:]:
        node["values"]["answer"] = {"node": "start", "path": ["decision"]}
    missing_draft = ok("POST", registry, {"graph": missing})
    missing_run, _ = draft_start(missing_draft)
    missing_run = drive(missing_run)
    require(
        missing_run["error"] == "graph_output_not_computable"
        and next(node for node in missing_run["nodes"] if node["node_id"] == "yes")[
            "status"
        ]
        == "failed",
        "attempted nonnullable output is failed, not pending",
    )

    select("A", 1767225600000)
    unknown_graph = deepcopy(graph)
    unknown_graph["nodes"][3]["predicate"] = {
        "op": "exists",
        "value": {"node": "summary", "path": ["result", "comparison", "margin_rate"]},
    }
    unknown_draft = ok("POST", registry, {"graph": unknown_graph})
    unknown, _ = draft_start(unknown_draft)
    unknown = drive(unknown)
    require(
        unknown["status"] == "succeeded"
        and unknown["output_json"]["conclusion"] == "not_computable",
        "missing prior period takes explicit unknown branch",
    )
    null_graph = deepcopy(graph)
    null_graph["nodes"][3]["predicate"] = {
        "op": "gt",
        "left": {"node": "summary", "path": ["result", "comparison", "margin_rate"]},
        "right": {"literal": "0", "type": "decimal:ratio"},
    }
    null_draft = ok("POST", registry, {"graph": null_graph})
    null_run, _ = draft_start(null_draft)
    null_run = drive(null_run)
    require(
        null_run["error"] == "graph_condition_not_computable"
        and next(node for node in null_run["nodes"] if node["node_id"] == "computable")[
            "status"
        ]
        == "failed",
        "unknown comparison is an attempted failed node",
    )

    select("A")

    def children():
        found = set()
        for entry in Path("/proc").iterdir():
            if entry.name.isdigit():
                try:
                    if b"/app/mcp_server.py" in (entry / "cmdline").read_bytes().split(
                        b"\0"
                    ):
                        found.add(int(entry.name))
                except (FileNotFoundError, PermissionError):
                    pass
        return found

    for mode in ("cancel", "child_crash"):
        interrupted, _ = draft_start(unknown_draft)
        interrupted_path = runs + "/" + interrupted["run_id"]
        before = children()
        lock = connect()
        lock.execute("LOCK TABLE cost_runs IN ACCESS EXCLUSIVE MODE")
        pid = None
        try:
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(
                    request,
                    alpha,
                    "POST",
                    interrupted_path + "/advance",
                    {"expected_revision": interrupted["revision"]},
                )
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    observed = children() - before
                    if observed:
                        require(len(observed) == 1, "one request-owned child")
                        pid = observed.pop()
                        os.kill(pid, signal.SIGSTOP)
                        break
                    time.sleep(0.01)
                require(pid is not None, "actual child started")
                if mode == "cancel":
                    running = ok("GET", interrupted_path)
                    cancelled = ok(
                        "POST",
                        interrupted_path + "/cancel",
                        {"expected_revision": running["revision"]},
                    )
                    require(
                        cancelled["status"] == "cancelled", "inflight cancel accepted"
                    )
                else:
                    os.kill(pid, signal.SIGKILL)
                lock.rollback()
                http_status, finished = future.result(timeout=20)
                require(
                    http_status == 200
                    and finished["status"]
                    == ("cancelled" if mode == "cancel" else "failed"),
                    "interrupted child cannot succeed",
                )
                require(pid not in children(), "interrupted child reaped")
                observed = ok("GET", interrupted_path)
                require(
                    observed["output_json"] is None
                    and observed["status"] == finished["status"],
                    "late output fenced",
                )
        finally:
            lock.rollback()
            lock.close()
            if pid in children():
                os.kill(pid, signal.SIGKILL)

    # Actual Python task cancellation is distinct from user cancel and SIGKILL.
    import workflow_runner

    task_run, _ = draft_start(unknown_draft)
    before = children()

    async def cancel_task():
        async with anyio.create_task_group() as group:

            async def execute():
                await workflow_runner.advance(
                    connect, owned, task_run["run_id"], task_run["revision"]
                )

            group.start_soon(execute)
            with anyio.fail_after(10):
                while not children() - before:
                    await anyio.sleep(0.005)
            group.cancel_scope.cancel()

    anyio.run(cancel_task)
    observed = ok("GET", runs + "/" + task_run["run_id"])
    require(
        observed["status"] == "failed"
        and observed["error"] == "graph_cancelled"
        and observed["output_json"] is None
        and not observed["segment_in_progress"],
        "cancelled Python task stores terminal failed checkpoint",
    )
    require(not children() - before, "cancelled task reaped its child")
    ok(
        "POST",
        runs + "/" + task_run["run_id"] + "/advance",
        {"expected_revision": observed["revision"]},
        status=409,
    )

    blocked, _ = draft_start(simple)
    trigger = "w3_checkpoint_" + uuid4().hex
    lock = connect()
    try:
        with connect() as connection:
            connection.execute(f"""CREATE FUNCTION {trigger}() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN PERFORM pg_advisory_xact_lock(739351); RETURN NEW; END $$""")
            connection.execute(f"""CREATE TRIGGER {trigger} BEFORE UPDATE ON workflow_graph_runs
                FOR EACH ROW WHEN (NEW.run_id='{blocked["run_id"]}' AND NEW.status='succeeded')
                EXECUTE FUNCTION {trigger}()""")
        lock.execute("SELECT pg_advisory_xact_lock(739351)")
        started = time.monotonic()
        rejected, body = request(
            alpha,
            "POST",
            runs + "/" + blocked["run_id"] + "/advance",
            {"expected_revision": blocked["revision"]},
        )
        require(
            rejected == 422 and time.monotonic() - started < 10,
            "checkpoint SQL lock bounded",
        )
        lock.rollback()
        time.sleep(0.1)
        observed = ok("GET", runs + "/" + blocked["run_id"])
        require(
            observed["status"] != "succeeded" and observed["output_json"] is None,
            "unlock cannot commit abandoned success",
        )
    finally:
        lock.rollback()
        lock.close()
        with connect() as connection:
            connection.execute(
                f"DROP TRIGGER IF EXISTS {trigger} ON workflow_graph_runs"
            )
            connection.execute(f"DROP FUNCTION IF EXISTS {trigger}()")

    exhausted, _ = draft_start(simple)
    stale, _ = draft_start(simple)
    with connect() as connection:
        connection.execute(
            "UPDATE workflow_graph_runs SET charged_seconds=59 WHERE run_id=%s",
            (exhausted["run_id"],),
        )
        connection.execute(
            "UPDATE workflow_graph_runs SET lease_id=%s,lease_until=now()-interval '1 second' WHERE run_id=%s",
            (str(uuid4()), stale["run_id"]),
        )
    exhausted = drive(exhausted)
    require(
        exhausted["error"] == "graph_budget_exceeded" and exhausted["tool_calls"] == 0,
        "cleanup budget reserved before any call",
    )
    observed = ok("GET", runs + "/" + stale["run_id"])
    require(
        observed["error"] == "recovery_required"
        and observed["status_basis"] == "expired_lease_at_read_not_persisted",
        "crash recovery is explicit",
    )
    stale = drive(stale)
    require(
        stale["error"] == "recovery_required" and stale["status_basis"] == "persisted",
        "stale advance never reexecutes",
    )
    ok(
        "POST",
        f"/api/workspaces/ws_alpha/workflow-version-activations/{active['activation_id']}/deactivate",
        {"expected_revision": active["revision"]},
    )
    ok(
        "POST",
        runs,
        {
            "mode": "published",
            "activation_id": active["activation_id"],
            "inputs": {},
            "idempotency_key": str(uuid4()),
        },
        status=422,
    )
    print(
        "W3 graph/typed decimal/registry/version/activation/actual MCP/branches/wait/CAS/idempotency/budget/recovery: PASS"
    )


if __name__ == "__main__":
    main()
