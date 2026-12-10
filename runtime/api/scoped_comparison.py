"""Server-owned, short-lived authorization for one fixed comparison draft.

The digest detects accidental mutation; authority comes from the DB-owned run,
normal ownership/lease checks and a freshly pinned first-party MCP handshake.
No public request may supply this binding.
"""

from datetime import datetime, timedelta, timezone
import json

from mcp_contract import APPROVED, PROTOCOL, SDK_VERSION, SERVER_ID, build_pin, digest, encoded, revision
from postgres_source import SourceRejected
from workflow_graph import validate_graph

TOOLS = ("cost.summarize_product", "cost.compare_unit_cost_period")
TTL_SECONDS = 300
AUTHORIZATION = "run_scoped_comparison_v1"


def is_scoped(run):
    scope = run["scope_json"]
    return "comparison_binding" in scope or scope.get("authorization_kind") == AUTHORIZATION


def reject():
    raise SourceRejected("comparison_scope_invalid_or_expired")


def fixed_graph():
    return {"schema_version": 1, "name": "직전달 단위원가 비교", "kind": "cost",
        "policy": "hanbit_cost_v1", "purpose": "현재 필터의 단위원가를 같은 범위의 직전달과 비교하는 제한된 초안 실행", "inputs": {}, "outputs": {"change": "decimal:KRW/ea?"},
        "nodes": [
            {"id": "start", "type": "input"},
            {"id": "summary", "type": "mcp_call", "tool": tool_pin(TOOLS[0]), "arguments": {}},
            {"id": "compare", "type": "mcp_call", "tool": tool_pin(TOOLS[1]),
                "arguments": {"summary_run_id": {"node": "summary", "path": ["run_id"]}}},
            {"id": "answer", "type": "output", "values": {
                "change": {"node": "compare", "path": ["result", "difference"]}}}],
        "edges": [{"id": f"edge_{i}", "from": a, "to": b, "branch": "next"}
            for i, (a, b) in enumerate((("start", "summary"), ("summary", "compare"), ("compare", "answer")))]}


def tool_pin(name):
    return {"server_id": SERVER_ID, "tool_name": name, "revision": revision(APPROVED[name])}


def capture(tools, pin):
    """Called only after server_client's protocol/server-version handshake."""
    if pin != build_pin() or any(tools.get(name) != APPROVED[name]["tool"] for name in TOOLS):
        reject()
    now = datetime.now(timezone.utc)
    return json.loads(encoded({"version": 1, "server_id": SERVER_ID, "protocol": PROTOCOL,
        "sdk_version": SDK_VERSION, "build_pin": pin,
        "tools": {name: APPROVED[name] for name in TOOLS},
        "captured_at": now.isoformat(), "expires_at": (now + timedelta(seconds=TTL_SECONDS)).isoformat()}))


def validate_capture(snapshot, live=True):
    try:
        if set(snapshot) != {"version", "server_id", "protocol", "sdk_version", "build_pin", "tools", "captured_at", "expires_at"}:
            reject()
        captured = datetime.fromisoformat(snapshot["captured_at"])
        expires = datetime.fromisoformat(snapshot["expires_at"])
        now = datetime.now(timezone.utc)
        if (type(snapshot["version"]) is not int or snapshot["version"] != 1
            or snapshot["server_id"] != SERVER_ID or snapshot["protocol"] != PROTOCOL
            or snapshot["sdk_version"] != SDK_VERSION or (live and snapshot["build_pin"] != build_pin())
            or snapshot["tools"] != {name: APPROVED[name] for name in TOOLS}
            or not captured.tzinfo or not expires.tzinfo
            or (live and not captured <= now < expires) or not 0 < (expires - captured).total_seconds() <= TTL_SECONDS):
            reject()
    except (KeyError, TypeError, ValueError, AttributeError):
        reject()


def context(run):
    scope = run["scope_json"]
    return {"run_id": str(run["run_id"]), "workspace_id": run["workspace_id"],
        "session_id": str(run["session_id"]), "dashboard_id": run["superset_dashboard_id"],
        "definition_id": str(run["definition_id"]), "graph_hash": run["graph_hash"],
        "pins": run["pins_json"], "inputs": run["inputs_json"],
        "dashboard": scope["dashboard"], "state": scope["state"],
        "dataset_id": scope["dataset_id"], "source_id": scope["source_id"],
        "approval": scope["approval"], "draft_revision": scope["draft_revision"],
        "authorization_kind": scope["authorization_kind"]}


def bind(run, snapshot):
    validate_capture(snapshot)
    body = {"snapshot": snapshot, "context": context(run)}
    # Freeze a JSON copy; callers retain no mutable references to stored authority.
    return json.loads(encoded({**body, "hash": digest(body)}))


def validate(run, live=True):
    try:
        binding = run["scope_json"]["comparison_binding"]
        if set(binding) != {"snapshot", "context", "hash"}:
            reject()
        validate_capture(binding["snapshot"], live=live)
        scope = run["scope_json"]
        saved = scope["dashboard"]
        approved = scope["approval"]
        if (binding["hash"] != digest({"snapshot": binding["snapshot"], "context": binding["context"]})
            or binding["context"] != context(run)
            or scope["authorization_kind"] != AUTHORIZATION
            or run["mode"] != "draft" or run["version_id"] is not None or run["activation_id"] is not None
            or run.get("retry_of") is not None or scope["activation"] is not None
            or run["graph_json"] != fixed_graph() or run["graph_hash"] != digest(fixed_graph())
            or run["inputs_json"] != {} or scope["draft_revision"] != 1
            or run["pins_json"] != [{**pin, "build_pin": binding["snapshot"]["build_pin"]} for pin in validate_graph(fixed_graph())["tool_pins"]]
            or (live and run.get("status", "running") != "running")
            or saved["kind"] != "cost" or saved["workspace_id"] != run["workspace_id"]
            or saved["session_id"] != str(run["session_id"]) or saved["dashboard_id"] != run["superset_dashboard_id"]
            or str(saved["dataset_id"]) != scope["dataset_id"]
            or scope["source_id"] != approved["source_id"] or scope["dataset_id"] != str(approved["dataset_id"])
            or approved["binding"] != saved["binding"]
            or saved["binding"]["source_id"] != scope["source_id"]
            or scope["state"]["workspace_id"] != run["workspace_id"]
            or scope["state"]["session_id"] != str(run["session_id"])
            or scope["state"]["superset_dashboard_id"] != run["superset_dashboard_id"]):
            reject()
        return binding
    except (KeyError, TypeError, ValueError, AttributeError):
        reject()


def approved_tool(run, server, name, rev):
    validate(run)
    if server != SERVER_ID or name not in TOOLS or rev != revision(APPROVED[name]):
        reject()
    return APPROVED[name]


def draft_references(run):
    """Two stored monthly field paths from one native summary, never two charts."""
    validate(run, live=False)
    if run["status"] != "succeeded":
        return None
    try:
        nodes = {node["node_id"]: node for node in run["nodes"]}
        summary = nodes["summary"]["output_json"]
        compare = nodes["compare"]["output_json"]
        evidence = compare["evidence"]
        if (nodes["summary"]["status"] != "succeeded" or nodes["compare"]["status"] != "succeeded"
            or compare["summary_run_id"] != summary["run_id"]
            or compare["input"] != summary["input"]
            or evidence["summary_hash"] != digest({key: summary[key] for key in ("input", "result", "evidence")})
            or evidence["queried_at"] != summary["evidence"]["queried_at"]
            or not datetime.fromisoformat(evidence["queried_at"]).tzinfo
            or compare["input"]["comparison_month"] == compare["input"]["current_month"]):
            reject()
        return {"kind": "draft_diagnostic", "published": False,
            "basis": "one_native_summary_two_monthly_fields", "references": [
                {"graph_run_id": run["run_id"], "node_id": "compare", "summary_run_id": summary["run_id"],
                    "period": compare["input"][month], "field_path": ["result", field],
                    "summary_hash": evidence["summary_hash"], "queried_at": evidence["queried_at"]}
                for month, field in (("comparison_month", "previous_unit_cost"), ("current_month", "current_unit_cost"))]}
    except (KeyError, TypeError, ValueError, AttributeError):
        reject()
