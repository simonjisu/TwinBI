import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

from agent_router import AgentUnavailable, route_question, settings
from validate_m2_2 import client, request, require, source_body
from validate_m3_2 import candidate


class FakeAgent(BaseHTTPRequestHandler):
    action = "run_workflow"
    content = None
    captured = None

    def do_POST(self):
        size = int(self.headers["content-length"])
        FakeAgent.captured = json.loads(self.rfile.read(size))
        content = FakeAgent.content or json.dumps({"action": FakeAgent.action})
        body = json.dumps(
            {"choices": [{"message": {"role": "assistant", "content": content}}]}
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        return


def validate_client_contract():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeAgent)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    old_url = os.environ.get("TWINBI_AGENT_BASE_URL")
    old_model = os.environ.get("TWINBI_AGENT_MODEL")
    try:
        os.environ["TWINBI_AGENT_BASE_URL"] = (
            f"http://127.0.0.1:{server.server_port}/v1"
        )
        os.environ["TWINBI_AGENT_MODEL"] = "contract-model"
        for action in ("run_workflow", "clarify", "unsupported"):
            FakeAgent.action = action
            decision, evidence = route_question("Rank revenue by region")
            require(decision == action, f"router lost {action}")
            require(
                evidence["outbound_policy"] == {
                    "fields": [
                        "workflow_contract",
                        "routing_examples",
                        "user_message",
                    ],
                    "database_values": False,
                    "workflow_results": False,
                    "credentials": False,
                    "external_provider": False,
                    "retention": "process-memory-only",
                },
                "outbound policy drifted",
            )
        payload = FakeAgent.captured
        require(
            payload["model"] == "contract-model"
            and payload["temperature"] == 0
            and payload["stream"] is False,
            "OpenAI-compatible request drifted",
        )
        require(
            payload["response_format"] == {"type": "json_object"}
            and payload["json_schema"]["additionalProperties"] is False,
            "router output is not schema constrained",
        )
        FakeAgent.content = "not-json"
        try:
            route_question("Rank revenue by region")
        except AgentUnavailable as error:
            require(
                error.reason == "agent_response_invalid"
                and error.evidence["decision"] == "model_error"
                and error.evidence["outbound_payload"],
                "invalid model response lost explicit failure evidence",
            )
        else:
            raise RuntimeError("invalid model response was accepted")
        FakeAgent.content = None
        os.environ["TWINBI_AGENT_BASE_URL"] = "https://example.com/v1"
        try:
            settings()
        except AgentUnavailable as error:
            require(error.reason == "agent_endpoint_not_local", "remote endpoint opened")
        else:
            raise RuntimeError("remote Agent endpoint was allowed")
    finally:
        server.shutdown()
        server.server_close()
        if old_url is None:
            os.environ.pop("TWINBI_AGENT_BASE_URL", None)
        else:
            os.environ["TWINBI_AGENT_BASE_URL"] = old_url
        if old_model is None:
            os.environ.pop("TWINBI_AGENT_MODEL", None)
        else:
            os.environ["TWINBI_AGENT_MODEL"] = old_model


def main():
    validate_client_contract()
    alpha = client("user_alpha", "ws_alpha")
    status, session = request(alpha, "GET", "/api/session")
    require(status == 200 and session["dashboard"], "dashboard missing")
    dashboard_id = session["dashboard"]["superset_dashboard_id"]
    base = (
        f"/api/workspaces/ws_alpha/sessions/{session['session_id']}"
        f"/dashboards/{dashboard_id}"
    )
    source = None

    status, inactive = request(
        alpha,
        "POST",
        base + "/chat/turns",
        {"message": "Rank revenue by region"},
    )
    require(status == 200, f"inactive chat failed: {status} {inactive}")
    require(
        inactive["workflow_run_id"] is None
        and inactive["agent"]["model_called"] is False
        and inactive["agent"]["decision"] == "workflow_not_activated",
        "inactive workflow reached the model",
    )

    try:
        status, model = request(alpha, "GET", "/api/agent/status")
        require(
            status == 200
            and model["status"] == "ready"
            and model["provider"] == "llama.cpp"
            and model["protocol"] == "openai-compatible"
            and model["local"] is True,
            f"local Agent unavailable: {status} {model}",
        )

        suffix = uuid4().hex[:8]
        status, source = request(
            alpha,
            "POST",
            "/api/workspaces/ws_alpha/sources/postgresql",
            source_body(f"M3.3 Agent {suffix}"),
        )
        require(status == 201, f"source create failed: {status} {source}")
        dataset_id = source["dataset"]["dataset_id"]
        dataset_path = f"/api/workspaces/ws_alpha/datasets/{dataset_id}"
        status, _ = request(alpha, "POST", dataset_path + "/profile")
        require(status == 200, "profile failed")
        status, discovery = request(alpha, "GET", dataset_path + "/candidates")
        require(status == 200, "candidate discovery failed")
        selected = candidate(discovery, "region", "revenue")
        status, _ = request(
            alpha,
            "POST",
            dataset_path + "/workflow-activation",
            {"candidate_id": selected["candidate_id"]},
        )
        require(status == 200, "activation failed")

        question = "Which regions have the highest total revenue? Rank them."
        status, turn = request(
            alpha,
            "POST",
            base + "/chat/turns",
            {"message": question},
        )
        require(status == 200, f"Agent chat failed: {status} {turn}")
        require(
            turn["agent"]["decision"] == "run_workflow"
            and turn["agent"]["model_called"] is True
            and turn["workflow_run_id"],
            f"Agent did not route workflow: {turn}",
        )
        require(
            "1위 Seoul 1370.00" in turn["assistant_message"]
            and "2위 Incheon 1310.00" in turn["assistant_message"],
            f"deterministic answer missing: {turn['assistant_message']}",
        )
        payload = turn["agent"]["outbound_payload"]
        require(payload["messages"][-1]["content"] == question, "question drifted")
        encoded = json.dumps(payload)
        require(
            all(value not in encoded for value in ("Seoul", "1370.00", "source_safe")),
            "database or workflow result leaked to model",
        )
        status, runs = request(alpha, "GET", base + "/workflow-runs")
        require(
            status == 200
            and runs["runs"][0]["run_id"] == turn["workflow_run_id"]
            and runs["runs"][0]["result"]["rows"][0]["region"] == "Seoul",
            "chat result was not linked to the workflow run",
        )
        status, unrelated = request(
            alpha,
            "POST",
            base + "/chat/turns",
            {"message": "파이썬 시를 써줘"},
        )
        require(
            status == 200
            and unrelated["agent"]["decision"] == "unsupported"
            and unrelated["workflow_run_id"] is None,
            f"unrelated request reached a workflow: {unrelated}",
        )
        status, unchanged_runs = request(alpha, "GET", base + "/workflow-runs")
        require(
            status == 200 and len(unchanged_runs["runs"]) == len(runs["runs"]),
            "unsupported request created a workflow run",
        )
        status, history = request(alpha, "GET", base + "/chat/turns")
        require(
            status == 200
            and history["turns"][-2]["agent"] == turn["agent"]
            and history["turns"][-2]["analysis_state"] == turn["analysis_state"]
            and history["turns"][-1]["agent"] == unrelated["agent"],
            "Agent evidence was not persisted",
        )
    finally:
        if source:
            request(
                alpha,
                "DELETE",
                f"/api/workspaces/ws_alpha/sources/{source['source_id']}",
            )

    print("M3.3 local llama.cpp router, chat workflow, and egress contract passed")


if __name__ == "__main__":
    main()
