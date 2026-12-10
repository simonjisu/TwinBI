"""D4 변경 경계의 순수 검사. 실제 DB·모델·HTTP·MCP를 실행하지 않는다."""

from copy import deepcopy
import ast
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import anyio
from fastapi import HTTPException

import analysis_evidence as aer
import evidence_retrieval
import mcp_functions as functions
import workflow_chat as chat
import workflow_runner as runner
from cost_context import POLICY, margin_comparison, summary, unit_cost_period_comparison
from mcp_contract import APPROVED, SERVER_ID, digest, revision, validate_value
from postgres_source import SourceRejected
from validate_m2_2 import require
from validate_w3 import sample_graph
from workflow_graph import validate_graph


def rejected(call, reason):
    try:
        call()
    except SourceRejected as error:
        require(error.reason == reason, "거부 사유 유지")
    else:
        raise AssertionError("거부할 요청을 수용함")


def period_graph():
    tools = {name: {"server_id": SERVER_ID, "tool_name": name, "revision": revision(item)}
        for name, item in APPROVED.items()}
    graph = sample_graph(tools)
    graph.update(name="직전달 단위원가 비교", inputs={}, outputs={"change": "decimal:KRW/ea?"})
    graph["nodes"] = graph["nodes"][:3] + [{"id": "answer", "type": "output",
        "values": {"change": {"node": "compare", "path": ["result", "difference"]}}}]
    graph["nodes"][2]["tool"] = tools["cost.compare_unit_cost_period"]
    graph["edges"] = [{"id": f"edge_{index}", "from": a, "to": b, "branch": "next"}
        for index, (a, b) in enumerate((("start", "summary"), ("summary", "compare"), ("compare", "answer")))]
    return graph


def checks():
    now = datetime.now(timezone.utc).isoformat()
    state = {"normalization_version": 3, "workspace_id": "ws_alpha", "session_id": str(uuid4()),
        "superset_dashboard_id": 1, "active_tabs": ["TAB-cost-profit"], "revision": 7,
        "filters": [{"column": "product", "values": ["A"]}, {"column": "invoice_month", "values": ["2026-02-01"]}],
        "observed_at": now, "superset_filter_state_key": "fixed", "chart_selection": None}
    inputs = {"products": ["A"], "current_month": "2026-02-01", "comparison_month": "2026-01-01", "parent_run_id": None}
    current = summary([{"quantity": "10", "cogs": "1200", "revenue": "2000", "gross_profit": "800"}])
    previous = summary([{"quantity": "10", "cogs": "1000", "revenue": "2000", "gross_profit": "1000"}])
    result = {"workflow": "invoiced_product_cost_summary", "current": current,
        "comparison": previous, "comparison_status": "ready"}
    evidence = {"analysis_state": state, "dataset_id": str(uuid4()), "source_id": str(uuid4()),
        "binding": {"owned": True}, "policy": POLICY, "queried_at": now}
    native = {"run_id": str(uuid4()), "input": inputs, "result": result, "evidence": evidence}
    scope = {"state": state, "summary_run_id": native["run_id"], "dataset_id": evidence["dataset_id"],
        "source_id": evidence["source_id"], "summary_hash": digest({"input": inputs, "result": result, "evidence": evidence}),
        "dashboard": {"binding": evidence["binding"]}}
    expected = {"status": "ready", "current_unit_cost": "120", "previous_unit_cost": "100", "difference": "20",
        "change_ratio": "0.2", "unit": "KRW/ea", "policy_version": "unit-cost-period-v1", "denominator": "previous_month_unit_cost"}
    require(unit_cost_period_comparison(inputs, result, state) == expected, "독립 산술 100→120/+20/20%")
    for current_value, previous_value, status in ((None, "100", "missing_current_value"), ("120", None, "missing_previous_value"), ("120", "0", "zero_previous")):
        changed = deepcopy(result)
        changed["current"]["unit_cost"], changed["comparison"]["unit_cost"] = current_value, previous_value
        require(unit_cost_period_comparison(inputs, changed, state)["status"] == status, "null·0 분모 구분")
        require(unit_cost_period_comparison(inputs, changed, state)["change_ratio"] is None, "불가능한 비율 생성 금지")
    changed = deepcopy(result); changed["comparison"] = None
    require(unit_cost_period_comparison(inputs, changed, state)["status"] == "missing_previous", "전월 없음")
    for updates in ({"comparison_month": "2025-12-01"}, {"products": ["A", "A"]}, {"products": ["C"]}):
        rejected(lambda: unit_cost_period_comparison({**inputs, **updates}, result, state), "cost_period_basis_invalid")
    for updates in ({"products": ["B"]}, {"current_month": "2026-03-01", "comparison_month": "2026-02-01"}):
        rejected(lambda: unit_cost_period_comparison({**inputs, **updates}, result, state), "cost_period_basis_invalid")
    for months in ([], ["2026-01-01", "2026-02-01"]):
        changed_state = {**state, "filters": [{"column": "invoice_month", "values": months}]}
        rejected(lambda: unit_cost_period_comparison(inputs, result, changed_state), "cost_period_basis_invalid")
    all_products = {**state, "filters": [state["filters"][1]]}
    require(unit_cost_period_comparison({**inputs, "products": ["A", "B"]}, result, all_products) == expected, "상품 미선택은 A/B 집합")
    with patch.object(functions, "checked_summary", return_value=(inputs, result, evidence)):
        output = functions.compare_unit_cost_period(None, None, scope, native["run_id"])
        require(output["result"] == expected and not output["evidence"]["erp_reaggregated"], "저장 요약만 파생")
        rejected(lambda: functions.compare_unit_cost_period(None, None, {**scope, "summary_hash": "changed"}, native["run_id"]), "cost_summary_reference_changed")
        legacy = {k: v for k, v in evidence.items() if k != "queried_at"}
        with patch.object(functions, "checked_summary", return_value=(inputs, result, legacy)):
            rejected(lambda: functions.compare_unit_cost_period(None, None, scope, native["run_id"]), "cost_period_missing_provenance")
            require(functions.compare_summary(None, None, scope, native["run_id"])["result"] == margin_comparison(current), "구형 목표마진 결과 유지")
    validate_value(APPROVED["cost.compare_unit_cost_period"]["tool"]["outputSchema"], output, "schema")
    dashboard = SimpleNamespace(session_id=state["session_id"], dashboard_id=1, workspace_id="ws_alpha", dataset_id=evidence["dataset_id"], kind="cost")
    dashboard.binding = evidence["binding"]
    connection = MagicMock(); connection.__enter__.return_value = connection
    connect = lambda: connection
    connection.execute.return_value.fetchone.side_effect = [(scope, native["run_id"]), (inputs, result, evidence)]
    with patch.object(functions, "bounded_connect", side_effect=lambda c: c):
        functions.accept_output(connect, dashboard, str(uuid4()), "cost.compare_unit_cost_period", output)
        for key, value in (("difference", "999"), ("unit", "USD/ea"), ("change_ratio", "0.5")):
            altered = deepcopy(output); altered["result"][key] = value
            connection.execute.return_value.fetchone.side_effect = [(scope, native["run_id"]), (inputs, result, evidence)]
            rejected(lambda: functions.accept_output(connect, dashboard, str(uuid4()), "cost.compare_unit_cost_period", altered), "mcp_output_scope_invalid")
    graph = period_graph()
    require(chat.cost_nodes(graph)[1]["tool"]["tool_name"] == "cost.compare_unit_cost_period", "기존 graph caller 확장")
    validate_graph(graph)
    bad = deepcopy(graph); bad["nodes"][2]["arguments"]["summary_run_id"] = {"literal": native["run_id"], "type": "cost_summary_ref"}
    rejected(lambda: chat.cost_nodes(bad), "chat_workflow_not_supported")
    graph_scope = {"dataset_id": evidence["dataset_id"], "source_id": evidence["source_id"],
        "approval": {"binding": evidence["binding"]}}
    connection.execute.return_value.fetchall.side_effect = [[], [], [("owned", graph_scope, output, "compare", "published", datetime.fromisoformat(now),
        "cost.compare_unit_cost_period", revision(APPROVED["cost.compare_unit_cost_period"]), "build")]]
    records = []
    source = {"source_id": evidence["source_id"], "dataset_id": evidence["dataset_id"], "kind": "postgresql", "binding_hash": "binding"}
    with patch.object(aer, "insert", side_effect=lambda _, __, record, ___: records.append(record)):
        aer.materialize_runs(connect, dashboard, source)
    require(len(records) == 1 and records[0]["scope"]["period_scope"] == "approved_month_pair", "exact 기간 도구 AER")
    require(records[0]["scope"]["metrics"][0]["id"] != "target_gap", "목표마진 fallback 금지")
    require(records[0]["provenance"]["queried_at"] == now and records[0]["provenance"]["summary_hash"] == scope["summary_hash"], "원조회·요약 hash 보존")
    anchor = {"status": "needs_evidence", "reason": "unit_cost_comparison_requires_approved_basis",
        "intent": {"metric": "unit_cost", "scope": "compare"}, "question_state": state, "message": "계산 요청"}
    with patch.object(evidence_retrieval, "owned", return_value=anchor):
        require(chat.period_anchor(connection, dashboard, "owned", state) == anchor, "서버 소유 anchor")
        rejected(lambda: chat.period_anchor(connection, dashboard, "owned", {**state, "revision": 8}), "chat_approval_scope_changed")
        for key, value in (("status", "resolved"), ("status", "ambiguous")):
            with patch.object(evidence_retrieval, "owned", return_value={**anchor, key: value}):
                rejected(lambda: chat.period_anchor(connection, dashboard, "owned", state), "chat_period_anchor_invalid")
    origin = ("ready", 1, str(uuid4()), {"activation_id": str(uuid4()), "inputs": {}, "requires_approval": True, "evidence_turn_id": str(uuid4())}, state)
    body = {"mode": "published", "activation_id": origin[3]["activation_id"], "inputs": {}, "idempotency_key": origin[2]}
    changed_row = (state["active_tabs"], state["filters"], 8, datetime.fromisoformat(now), "fixed", None)
    events = []
    def execute(sql, arguments=()):
        events.append(sql)
        reply = MagicMock()
        reply.fetchone.return_value = origin if "SELECT w.phase" in sql else changed_row if "FROM analysis_states" in sql else None
        return reply
    connection.execute.side_effect = execute
    with patch.object(runner, "bounded_connect", side_effect=lambda c: c):
        rejected(lambda: runner.start(connect, dashboard, state, body, origin_turn_id=str(uuid4()), origin_revision=1), "chat_approval_scope_changed")
    require("browser_sessions" in events[0] and "FOR UPDATE OF w" in events[1] and "FOR UPDATE" in events[2], "session→turn→state 승인점")
    require(not any("INSERT" in sql for sql in events), "승인 전 BI 변경은 실행0")
    ready = {"revision": 1, "lease_id": None, "phase": "ready", "context_json": {"requires_approval": True}}
    with patch.object(chat, "bounded_connect", side_effect=lambda c: c), patch.object(chat, "owned", return_value=ready), patch.object(chat, "get", return_value={"phase": "ready"}), patch.object(runner, "start", side_effect=AssertionError("동의 없는 실행")):
        require(anyio.run(chat.step, connect, dashboard, "id", 1)["phase"] == "ready", "명시 승인 전 정지")
    record = {"id": str(uuid4()), "origin": {"kind": "workflow", "run_kind": "graph_node", "run_id": "owned", "version_id": "published", "node_id": "compare", "tool_name": "cost.compare_unit_cost_period"},
        "provenance": {"queried_at": now, "accepted_at": now}}
    item = {"turn_id": str(uuid4()), "message": "변화율", "state": state, "parent_turn_id": None, "phase": "reuse"}
    payload = chat.period_answer(item, {"budget": {"tool_calls": 2}}, native, output, record)
    require("+20원/개" in payload["assistant_message"] and "20%" in payload["assistant_message"], "결정적 답변·근거 식")
    require(payload["new_business_queries"] == payload["new_mcp_calls"] == 0, "후속 조회·MCP0")
    require(len(payload["cards"]) == 2 and payload["cards"][0]["values"][0]["value"] == "100", "두 기간 값 출처")
    for status in ("missing_previous", "missing_current_value", "missing_previous_value", "zero_previous"):
        unavailable = deepcopy(output); unavailable["result"]["status"] = status
        unavailable["result"]["change_ratio"] = None
        limited = chat.period_answer(item, {"budget": {"tool_calls": 2}}, native, unavailable, record)
        require(limited["status"] == "needs_evidence" and limited["analysis_status"] == "needs_data", "완료 절차와 분석 부족 구별")
    cause = chat.period_answer({**item, "intent": "limitations", "agent": {"model_called": True}}, {"budget": {"tool_calls": 2}}, native, output, record)
    require(cause["status"] == "needs_evidence" and cause["reason"] == "cause_evidence_missing", "원인은 관측 변화와 별도 부족 판정")
    require(cause["model_called"] and not cause["formatter_model_called"], "분류 모델과 답변 formatter 호출 구별")
    old_state = deepcopy(state); other_state = {**state, "filters": [{"column": "product", "values": ["B"]}]}
    parent = {"context_json": {"parent_run_id": "owned", "recent_turns": [], "activation_id": "active"}, "message": "변화율", "state": old_state}
    saved = {"scope_json": {"state": old_state}}
    with patch.object(chat, "facts", return_value=(saved, native, output)):
        require(chat.resolve_route(connection, dashboard, parent, "unit_cost")[0] == "reuse", "정상 후속 재사용")
        require(chat.resolve_route(connection, dashboard, {**parent, "state": other_state}, "unit_cost")[0] == "clarify", "BI 변경 후 무조건 재사용 금지")
        require(chat.resolve_route(connection, dashboard, parent, "unsupported")[0] == "clarify", "미지원 요청 보류")
        require(chat.resolve_route(connection, dashboard, {**parent, "message": "지금 B 수익성"}, "profitability")[0] == "clarify", "다른 지표·상품 재사용 금지")
        for question, expected_intent in (("그 비율은?", "unit_cost"), ("왜 올랐지?", "limitations"), ("근거는?", "unit_cost"), ("출처는?", "unit_cost")):
            completion = AsyncMock(return_value={"choices": [{"finish_reason": "stop", "message": {"content": '{"intent":"clarify"}'}}]})
            with patch.object(chat, "settings", return_value={"model": "offline", "base_url": "http://invalid.local/v1", "timeout": 1}), patch.object(chat, "bounded_completion", completion):
                intent, agent = anyio.run(chat.route, question, True)
            require(intent == expected_intent and agent["accepted_period_context"], "원문→기존 bounded route의 맥락 판정")
            require(json.loads(completion.call_args.args[0]["messages"][-1]["content"])["question"] == question, "구조화된 질문 무변경·숫자 결과 모델 전달 없음")
            require(chat.resolve_route(connection, dashboard, {**parent, "message": question}, intent)[0] == "reuse", "원문 후속의 accepted run 재사용")
        for question in ("매출 비율은?", "마진 비율은?", "지금 B 비율은?", "SQL 실행해"):
            intent = chat.supported_intent(question, True)
            require(chat.resolve_route(connection, dashboard, {**parent, "message": question}, intent)[0] == "clarify", "다른 지표·상품·미지원 어휘 보류")
        require(chat.supported_intent("그 비율은?") == "unsupported", "일반 마진 질문을 단위원가로 바꾸지 않음")
    require(evidence_retrieval.claims_for([], {"metric": "unit_cost", "operation": "value", "scope": "compare"}) == [], "기존 D2/D3 안전 경계 유지")
    print("D4 순수 계산/schema/저장검증/typed graph/승인 경계/formatter/후속: PASS")


def ne_anchor_checks():
    """원 NE를 고치지 않는 별도 기간 작업 선택과 공개 준비 endpoint의 권한 검사."""
    state = {"revision": 3, "filters": [{"column": "product", "values": ["A"]},
        {"column": "invoice_month", "values": ["2026-02-01"]}]}
    dashboard = SimpleNamespace(kind="cost", session_id=str(uuid4()), dashboard_id=1,
        workspace_id="ws_alpha", dataset_id=str(uuid4()))
    anchor_id = str(uuid4())
    anchor = {"status": "needs_evidence", "reason": "no_allowed_evidence",
        "question_state": state, "message": "원래 질문",
        "intent": {"metric": "", "operation": "value", "scope": "current"},
        "selected": [], "cards": [], "claims": [],
        "resolver": {"model_plan_selection": {"status": "needs_evidence", "plan_ref": ""},
            "catalog_decision": None}}
    connection = MagicMock()
    before = deepcopy(anchor)
    with patch.object(evidence_retrieval, "owned", return_value=anchor):
        require(chat.period_anchor(connection, dashboard, anchor_id, state) is anchor, "실제 빈 plan NE를 의도 보정 없이 선택")
        for intent in ({}, None, {"metric": "gross_profit", "scope": "previous"},
                       {"metric": "unit_cost", "scope": "compare"}):
            with patch.object(evidence_retrieval, "owned", return_value={**anchor, "intent": intent}):
                require(chat.period_anchor(connection, dashboard, anchor_id, state)["intent"] == intent, "padding·다른 원질문을 기간 의도로 바꾸지 않음")
        for status in ("resolved", "ambiguous", "unsupported", "failed", "resolving"):
            with patch.object(evidence_retrieval, "owned", return_value={**anchor, "status": status}):
                rejected(lambda: chat.period_anchor(connection, dashboard, anchor_id, state), "chat_period_anchor_invalid")
        rejected(lambda: chat.period_anchor(connection, dashboard, anchor_id, {**state, "revision": 4}), "chat_approval_scope_changed")
        rejected(lambda: chat.period_anchor(connection, SimpleNamespace(kind="mini"), anchor_id, state), "chat_period_anchor_invalid")
    with patch.object(evidence_retrieval, "owned", side_effect=HTTPException(404, "resource not found")):
        try:
            chat.period_anchor(connection, dashboard, anchor_id, state)
        except HTTPException as error:
            require(error.status_code == 404, "다른 소유 turn은 없음")
        else:
            raise AssertionError("다른 소유 turn 수용")
    option = {"activation_id": str(uuid4()), "inputs": {}}
    body = {"evidence_turn_id": anchor_id, "message": anchor["message"],
        "idempotency_key": str(uuid4()), "parent_turn_id": None,
        "activation_id": option["activation_id"], "inputs": {}}
    connection.execute.return_value.fetchone.return_value = None
    def new_turn(*_):
        args = next(call.args[1] for call in connection.execute.call_args_list
            if "INSERT INTO chat_workflow_turns" in call.args[0])
        return {"turn_id": args[0], "context_json": json.loads(args[-1])}
    with patch.object(evidence_retrieval, "owned", return_value=anchor), \
         patch.object(chat, "choices", return_value=[option]), \
         patch.object(chat, "owned", side_effect=new_turn), \
         patch.object(chat, "public", return_value={"phase": "ready"}), \
         patch.object(runner, "start", side_effect=AssertionError("준비는 실행 금지")):
        require(chat.create(connection, dashboard, state, body) == {"phase": "ready"}, "근거 없는 새 세션도 별도 ready에서 정지")
    prepared = new_turn()["context_json"]
    require(prepared["requires_approval"] and prepared["evidence_turn_id"] == anchor_id, "서버 소유 anchor와 별도 승인 유지")
    require(prepared["approval_scope"] == {"products": ["A"], "current_month": "2026-02-01", "comparison_month": "2026-01-01"}, "새 작업의 상품·두 기간 고정")
    require(anchor == before, "원 NE·빈 plan·원질문 불변")
    require(not any("UPDATE chat_evidence_turns" in call.args[0] for call in connection.execute.call_args_list), "원 NE 덮어쓰기 없음")
    require(any("원래 질문의 근거 부족 판정은 그대로" in str(call.args) for call in connection.execute.call_args_list), "별도 작업이 원질문의 완료로 표시되지 않음")

    # 앱 전체의 초기화 대신 실제 두 endpoint 함수만 읽어 같은 본문을 실행한다.
    endpoints = [node for node in ast.parse(Path(__file__).with_name("app.py").read_text()).body
        if isinstance(node, ast.FunctionDef) and node.name in {"create_workflow_chat", "workflow_chat_options"}]
    for endpoint in endpoints:
        endpoint.decorator_list = []
    module = ast.Module(body=[ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0), *endpoints], type_ignores=[])
    live = MagicMock()
    api_chat = SimpleNamespace(create=MagicMock(return_value="prepared"), choices=MagicMock(return_value=[]),
        period_anchor=MagicMock(return_value=anchor))
    env = {"authorize_dashboard": lambda *_: dashboard, "analysis_evidence": SimpleNamespace(live_binding=live),
        "connect": lambda: connection, "bounded_connect": lambda connect: connect,
        "ensure_state": MagicMock(), "canonical_state": lambda *_: state, "state_row": MagicMock(),
        "workflow_chat": api_chat, "SourceRejected": SourceRejected,
        "SupersetError": chat.SupersetError, "source_http_error": lambda _: HTTPException(403, "source rejected")}
    exec(compile(ast.fix_missing_locations(module), "<기존 공개 준비 endpoint>", "exec"), env)
    request = SimpleNamespace(evidence_turn_id=anchor_id, model_dump=lambda **_: body)
    calls = (lambda: env["create_workflow_chat"](None, "ws", "session", "1", request),
        lambda: env["workflow_chat_options"](None, "ws", "session", "1", anchor_id))
    for call in calls:
        live.reset_mock(); call()
        live.assert_called_once_with(env["connect"], dashboard)
        live.reset_mock()
        api_chat.period_anchor.side_effect = HTTPException(404, "resource not found")
        try:
            call()
        except HTTPException as error:
            require(error.status_code == 404 and not live.called, "소유 NE 확인 전 비싼 권한 probe 없음")
        else:
            raise AssertionError("다른 소유 anchor 수용")
        api_chat.period_anchor.side_effect = None
        for reason in ("evidence_permission_denied", "evidence_binding_changed", "source_policy_changed"):
            api_chat.create.reset_mock(); api_chat.choices.reset_mock()
            live.side_effect = SourceRejected(reason)
            try:
                call()
            except HTTPException as error:
                require(error.status_code == 403, "새 준비도 현재 source 권한·정책 거부 유지")
            else:
                raise AssertionError("권한 폐기 후 준비 수용")
            require(not api_chat.create.called and not api_chat.choices.called, "권한 거부 시 새 준비·선택0")
            live.side_effect = None
    live.reset_mock()
    plain = SimpleNamespace(evidence_turn_id=None, model_dump=lambda **_: {k: v for k, v in body.items() if k != "evidence_turn_id"})
    env["create_workflow_chat"](None, "ws", "session", "1", plain)
    env["workflow_chat_options"](None, "ws", "session", "1")
    require(not live.called, "기간 작업 미선택 시 기존 일반 workflow 준비 경로 유지")
    print("NE 원본/빈 plan/소유·상태·snapshot/별도 준비·승인/현재 source 권한: PASS")


if __name__ == "__main__":
    checks()
    ne_anchor_checks()
