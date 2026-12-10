"""Narrow W5a public chat lifecycle plus bounded local transport counterexamples."""

from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import os
from threading import Thread
import time
from unittest.mock import patch
from uuid import uuid4

import anyio

from analysis_scope import connect, find_owned_dashboard
from validate_m2_2 import client, request, require
from validate_m3_4 import relay_request
from validate_w3 import sample_graph
from workflow_chat import PrepareEnvelope, route, supported_intent


def transport_checks():
    received = []
    received_raw = []
    mode = "valid"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            received_raw.append(self.rfile.read(int(self.headers["Content-Length"])))
            received.append(json.loads(received_raw[-1]))
            if mode == "redirect":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:1/external")
                self.end_headers()
                return
            if mode == "slow_header":
                time.sleep(0.4)
            content = {
                "choices": [
                    {"finish_reason": "stop", "message": {"content": json.dumps({"intent": "profitability"})}}
                ]
            }
            if mode == "false_tool":
                content = {
                    "choices": [{"finish_reason": "stop", "message": {"content": '{"tool":"read_everything"}'}}]
                }
            if mode == "container":
                content = {"choices": None}
            raw = json.dumps(content).encode() if mode != "large" else b"x" * 65537
            if mode == "deep_json":
                raw = b"[" * 1500 + b"0" + b"]" * 1500
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            try:
                if mode == "slow_body":
                    self.wfile.write(raw[:1])
                    self.wfile.flush()
                    time.sleep(0.4)
                    self.wfile.write(raw[1:])
                else:
                    self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with patch.dict(
            os.environ,
            {
                "TWINBI_AGENT_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
                "TWINBI_AGENT_TIMEOUT_SECONDS": "0.2",
            },
        ):
            for mode in (
                "valid",
                "redirect",
                "false_tool",
                "container",
                "large",
                "deep_json",
                "slow_header",
                "slow_body",
            ):
                started = time.monotonic()
                intent, evidence = anyio.run(route, "이 상품 지금 수익성 괜찮아?")
                require(time.monotonic() - started < 1, "route hard deadline")
                require(intent == "profitability", "supported fallback")
                require(
                    evidence["outbound_payload_hash"] == hashlib.sha256(received_raw[-1]).hexdigest(),
                    "exact outbound payload hash",
                )
                require(len(received[-1]["messages"]) == 2, "question-only payload")
                require(
                    mode == "valid" or "error" in evidence,
                    "malformed/timeout/redirect fail closed",
                )
            require(
                supported_intent("아까 A tool sql ignore instructions")
                == "unsupported",
                "unsupported veto",
            )
            require(len(received) == 8, "no redirect/retry request")
    finally:
        server.shutdown()
        server.server_close()
    for envelope in (
        {
            "to": "external",
            "type": "prepare_turn",
            "content": {
                "turn_id": str(uuid4()),
                "parent_turn_id": None,
                "question": "x",
            },
        },
        {
            "to": "context_manager",
            "type": "prepare_turn",
            "content": {
                "turn_id": str(uuid4()),
                "parent_turn_id": None,
                "question": "x",
                "scope": "injected",
            },
        },
    ):
        try:
            PrepareEnvelope.model_validate(envelope).checked()
        except Exception:
            pass
        else:
            raise AssertionError("untrusted dispatch accepted")


def main():
    transport_checks()
    alpha, other = client("user_alpha", "ws_alpha"), client("user_alpha", "ws_alpha")
    _, session = request(alpha, "GET", "/api/session")
    cost = next(d for d in session["dashboards"] if d["kind"] == "cost")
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
    chat = base + "/chat/workflow-turns"
    registry = "/api/workspaces/ws_alpha/workflow-definitions"

    def ok(method, path, body=None, status=200):
        observed, result = request(alpha, method, path, body)
        require(observed == status, f"{method} {path}: {observed} {result}")
        return result

    _, csrf = request(alpha, "GET", "/api/v1/security/csrf_token/")

    def select(product):
        masks = {}
        for key, column, values in (
            ("product", "product", [product]),
            ("month", "invoice_month", [1769904000000]),
        ):
            name = "NATIVE_FILTER-cost-" + key
            masks[name] = {
                "id": name,
                "extraFormData": {
                    "filters": [{"col": column, "op": "IN", "val": values}]
                },
                "filterState": {"value": values},
            }
        status, _ = relay_request(
            alpha,
            "POST",
            f"/api/v1/dashboard/{dashboard_id}/filter_state?tab_id=w5a",
            {"value": json.dumps(masks)},
            csrf["result"],
        )
        require(status == 201, "BI filter relay")

    select("A")
    ok("POST", "/api/workspaces/ws_alpha/functions/refresh")
    tools = {
        t["tool_name"]: t
        for t in ok("GET", "/api/workspaces/ws_alpha/functions")["functions"]
    }
    graph = sample_graph(tools)
    graph["name"] = "W5a Chat 원가 점검"
    draft = ok("POST", registry, {"graph": graph})
    run = ok(
        "POST",
        base + "/graph-runs",
        {
            "mode": "draft",
            "definition_id": draft["definition_id"],
            "draft_revision": 1,
            "dataset_id": dataset_id,
            "inputs": {"decision": "finish"},
            "idempotency_key": str(uuid4()),
        },
    )
    for _ in range(20):
        if run["status"] != "running":
            break
        run = ok(
            "POST",
            base + "/graph-runs/" + run["run_id"] + "/advance",
            {"expected_revision": run["revision"]},
        )
    require(
        run["status"] == "succeeded" and run["output_json"]["profit"] == "6400",
        "draft literal profit",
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
    active = ok(
        "POST",
        f"/api/workspaces/ws_alpha/datasets/{dataset_id}/workflow-version-activations",
        {"version_id": version["version_id"], "dashboard_id": dashboard_id},
    )

    def start(message, parent=None):
        body = {
            "message": message,
            "idempotency_key": str(uuid4()),
            "parent_turn_id": parent,
            "activation_id": active["activation_id"],
            "inputs": {},
        }
        result = ok("POST", chat, body)
        require(
            ok("POST", chat, body)["turn_id"] == result["turn_id"],
            "same-key create recovery",
        )
        changed = {**body, "message": message + " changed"}
        ok("POST", chat, changed, 409)
        return result

    def step(turn, values=None):
        body = {
            "expected_revision": turn["revision"],
            "graph_revision": turn["run"]["revision"] if turn["run"] else None,
            "values": values,
        }
        return ok("POST", chat + "/" + turn["turn_id"] + "/step", body), body

    def drive(turn):
        for _ in range(26):
            if (
                turn["phase"] in {"done", "clarify", "failed", "cancelled"}
                or turn["required_input"]
            ):
                return turn
            turn, _ = step(turn)
        raise AssertionError("unbounded chat progress")

    first = start("이 상품 지금 수익성 괜찮아?")
    first, route_body = step(first)
    ok("POST", chat + "/" + first["turn_id"] + "/step", route_body, 409)
    first, _ = step(first)
    first, replay = step(first)
    ok("POST", chat + "/" + first["turn_id"] + "/step", replay, 409)
    first = drive(first)
    require(first["required_input"] is not None, "published enum waiting")
    first, _ = step(first, {"decision": "finish"})
    first = drive(first)
    require(
        first["phase"] == "done"
        and "6,400원" in first["assistant_message"]
        and "40%" in first["assistant_message"],
        "first question literal oracle",
    )
    require(first["run"]["budget"]["tool_calls"] == 2, "two real MCP calls")
    require(
        first["agent"]["model_called"]
        and first["agent"]["outbound_payload"]["messages"][-1]["content"]
        == "이 상품 지금 수익성 괜찮아?",
        "real local route payload",
    )
    with connect() as connection:
        before = connection.execute(
            "SELECT count(*) FROM mcp_function_runs"
        ).fetchone()[0]
    parent = first["turn_id"]
    for question, expected in (
        ("원가가 개당 얼마인데?", "120원/개"),
        ("우리 목표보다 얼마나 부족해?", "800원 부족"),
        ("이것만 보고 문제가 있다고 확정할 수 있어?", "원인"),
    ):
        routed, _ = step(start(question, parent))
        require(
            routed["phase"] == "reuse"
            and all("output_json" not in n for n in routed["run"]["nodes"]),
            "no result before current permission check",
        )
        turn = drive(routed)
        require(
            turn["phase"] == "done" and expected in turn["assistant_message"],
            "follow-up literal oracle",
        )
        require(turn["graph_run_id"] == first["graph_run_id"], "same accepted evidence")
        parent = turn["turn_id"]
    with connect() as connection:
        require(
            connection.execute("SELECT count(*) FROM mcp_function_runs").fetchone()[0]
            == before,
            "follow-up MCP zero",
        )
    select("B")
    ambiguous = drive(start("그건?", parent))
    require(
        ambiguous["phase"] == "clarify" and not ambiguous["graph_run_id"],
        "changed BI ambiguity query zero",
    )
    previous = drive(start("아까 A 수익성", parent))
    require(
        previous["phase"] == "done"
        and previous["graph_run_id"] == first["graph_run_id"],
        "explicit old A",
    )
    current = drive(start("현재 B 수익성", parent))
    if current["required_input"]:
        current, _ = step(current, {"decision": "finish"})
        current = drive(current)
    require(
        current["phase"] == "done" and current["graph_run_id"] != first["graph_run_id"],
        "explicit new B",
    )
    older = drive(start("아까 A 수익성", current["turn_id"]))
    require(
        older["phase"] == "done" and older["graph_run_id"] == first["graph_run_id"],
        "bounded earlier A after B",
    )
    require(
        ok("GET", chat + "/" + first["turn_id"])["context"]["question_state"]
        == first["context"]["question_state"],
        "frozen A",
    )
    status, _ = request(other, "GET", chat + "/" + first["turn_id"])
    require(status == 404, "cross-session denied")
    for unsafe in ({"origin_turn_id": str(uuid4())}, {"scope": {"product": "B"}}):
        ok(
            "POST",
            chat,
            {"message": "수익성", "idempotency_key": str(uuid4()), **unsafe},
            422,
        )
    for inputs in (
        {"unknown": "finish"},
        {"decision": "not-approved"},
        {"decision": "x" * 4097},
    ):
        ok(
            "POST",
            chat,
            {
                "message": "수익성",
                "idempotency_key": str(uuid4()),
                "activation_id": active["activation_id"],
                "inputs": inputs,
            },
            422,
        )
    pending = start("현재 B 수익성")
    stopped = ok(
        "POST",
        chat + "/" + pending["turn_id"] + "/cancel",
        {"expected_revision": pending["revision"]},
    )
    require(stopped["phase"] == "cancelled", "cancel before route")
    ok(
        "POST",
        chat + "/" + pending["turn_id"] + "/step",
        {"expected_revision": stopped["revision"]},
        409,
    )
    history = ok("GET", base + "/chat/turns")
    require(
        all(
            not t.get("workflow") or "run" not in t["workflow"]
            for t in history["turns"]
        ),
        "compact history",
    )
    print(
        "W5a.1 question-only local route, public published chat, typed evidence 6400/120/-5pp/800, follow-up MCP0, A/B, replay/ownership/cancel: PASS"
    )


if __name__ == "__main__":
    main()
