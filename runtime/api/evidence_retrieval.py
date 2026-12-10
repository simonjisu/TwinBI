"""Bounded deterministic retrieval and cited answers; never calls a model or tool."""

from copy import deepcopy
from decimal import Decimal
from datetime import datetime, timezone
import re
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict
from typing import Literal

import analysis_evidence as aer
from analysis_scope import find_owned_dashboard
from mcp_functions import bounded_connect
from postgres_source import SourceRejected

PROTOCOL = "d2-scope-ranking-v1"
MIGRATIONS = (
    """CREATE TABLE IF NOT EXISTS chat_evidence_turns (
      turn_id uuid PRIMARY KEY REFERENCES chat_turns,
      session_id uuid NOT NULL REFERENCES browser_sessions,
      idempotency_key uuid NOT NULL, request_hash text NOT NULL,
      evidence_json jsonb NOT NULL,
      UNIQUE(session_id,idempotency_key))""",
)


class Intent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    metric: Literal["gross_profit", "margin_ratio", "unit_cost", "revenue", "cogs",
                    "quantity", "category_revenue", "category_cost", "category_profit"]
    operation: Literal["value", "table", "rank", "months"] = "value"
    scope: Literal["current", "previous", "compare"] = "current"


def chart_location(dashboard, record):
    origin = record["origin"]
    if origin["kind"] != "chart":
        return {"dashboard": "한빛상품 원가 시나리오", "tab": "저장된 실행",
                "chart": f"{origin['run_kind']} · {origin.get('tool_name') or '원가 요약'}",
                "tab_ids": [], "version": origin.get("version_id"),
                "node": origin.get("node_id")}
    if dashboard.kind != "cost":
        return {"dashboard": "Mini ERP v1", "tab": "Category margin",
                "chart": "Category revenue and margin", "tab_ids": ["TAB-category", "TAB-region"]}
    position = dashboard.binding["position"]
    for node in position.values():
        if isinstance(node, dict) and node.get("meta", {}).get("chartId") == origin["chart_id"]:
            tabs = [key for key in node.get("parents", []) if position[key].get("type") == "TAB"]
            return {"dashboard": "한빛상품 원가 시나리오",
                    "tab": " / ".join(position[key]["meta"]["text"] for key in tabs),
                    "chart": node["meta"]["sliceName"], "tab_ids": tabs}
    raise SourceRejected("evidence_binding_changed")


def words(text):
    return set(re.findall(r"[\w]+", text.casefold()))


def language_baseline(records, message):
    """Owner-checked candidates only. No state, eligibility, timestamp or order cues."""
    query = words(message)
    return sorted(({
        "evidence_id": item["id"],
        "score": len(query & words(" ".join(
            metric["label"] + " " + metric["id"] for metric in item["scope"]["metrics"]))),
    } for item in records), key=lambda item: (-item["score"], item["evidence_id"]))


def values(record, metric):
    """Allowlisted metric paths only; no caller-supplied path evaluation."""
    if "rows" in record["result"]:
        return [{"path": f"rows.{index}.{metric}",
                 "dimensions": {key: row[key] for key in record["scope"]["dimensions"]},
                 "value": row[metric]} for index, row in enumerate(record["result"]["rows"])]
    result = record["result"]["value"]
    if "current" not in result:
        return []
    key = "margin_rate" if metric == "margin_ratio" else metric
    return [{"path": f"value.current.{key}", "dimensions": {},
             "value": result["current"][key]}]


def compatible(record, intent):
    scope = record["scope"]
    specs = [m for m in scope["metrics"] if m["id"] == intent["metric"]]
    if len(specs) != 1:
        return "metric_mismatch"
    expected_unit = "ratio" if intent["metric"] == "margin_ratio" else (
        "KRW/ea" if intent["metric"] == "unit_cost" else "ea" if intent["metric"] == "quantity" else "KRW")
    if specs[0]["unit"] != expected_unit:
        return "unit_mismatch"
    category = intent["metric"].startswith("category_")
    if scope["policy_version"] != ("mini_erp_v1" if category else "w1-v1"):
        return "policy_mismatch"
    if intent["operation"] == "months":
        return None if scope["dimensions"] == ["invoice_month", "product"] and scope["period_scope"] == "all_closed_months" else "grain_or_period_mismatch"
    if scope["period_scope"] != ("all_fixture_dates" if category else "selected_month"):
        return "grain_or_period_mismatch"
    allowed = [["category"]] if category else [["product"], []]
    if scope["dimensions"] not in allowed:
        return "grain_or_period_mismatch"
    if intent["metric"] == "category_revenue" and intent["operation"] == "rank":
        # Chart ingestion rejects truncated results; also verify the saved contract
        # before interpreting the category sum as the full in-scope denominator.
        rows = record["result"].get("rows")
        limit = scope.get("result_limit")
        if (record["origin"].get("contract") != "mini_category" or record["origin"]["kind"] != "chart"
            or specs[0]["label"] != "sum_revenue" or type(limit) is not int
            or not isinstance(rows, list) or not 0 < len(rows) < limit
            or any(row.get("category_revenue") is None for row in rows)
            or len({row["category"] for row in rows}) != len(rows)):
            return "incomplete_category_revenue"
    if intent["operation"] == "value" and len(values(record, intent["metric"])) != 1:
        return "multiple_targets"
    return None


def retrieve(records, dashboard, state, intent):
    decisions, candidates = [], []
    for record in records[:100]:
        owner = record["owner"]
        source_id = dashboard.binding["source_id"] if dashboard.kind == "cost" else "fixture:mini_erp_v1"
        dataset_id = str(dashboard.dataset_id) if dashboard.kind == "cost" else aer.MINI_DATASET
        reason = "source_or_owner_mismatch" if (
            owner["workspace_id"] != dashboard.workspace_id or owner["session_id"] != dashboard.session_id
            or owner["dashboard_id"] != dashboard.dashboard_id or owner["source_id"] != source_id
            or owner["dataset_id"] != dataset_id) else compatible(record, intent)
        if reason is None and not aer.matches(record["scope"], state):
            reason = "scope_mismatch"
        if reason is None and not record["eligibility"]["within_ttl"]:
            reason = "refresh_required"
        if reason is None and not values(record, intent["metric"]):
            reason = "empty_result"
        location = chart_location(dashboard, record)
        linked = bool(state.get("chart_selection") and record["origin"].get("contract") == "mini_category")
        active = bool(set(state["active_tabs"]) & set(location["tab_ids"]))
        decision = {"evidence_id": record["id"], "reason": reason or "compatible",
                    "rank": [int(linked), int(active)], "selected": False}
        decisions.append(decision)
        if reason is None:
            candidates.append((record, decision))
    # ponytail: scan at most 100 records. No index/search service until this ceiling matters.
    latest = {}
    for record, decision in candidates:
        identity = aer.encoded([record["owner"], record["origin"], record["scope"]])
        stamp = record["provenance"].get("queried_at") or ""
        if identity not in latest or stamp > latest[identity]:
            latest[identity] = stamp
    remaining = []
    for record, decision in candidates:
        identity = aer.encoded([record["owner"], record["origin"], record["scope"]])
        if (record["provenance"].get("queried_at") or "") < latest[identity]:
            decision["reason"] = "superseded_same_chart_scope"
        else:
            remaining.append((record, decision))
    if not remaining:
        ambiguous = any(d["reason"] == "multiple_targets" for d in decisions)
        return {"status": "ambiguous" if ambiguous else "needs_evidence", "selected": [], "decisions": decisions}
    highest = max(tuple(d["rank"]) for _, d in remaining)
    winners = [(r, d) for r, d in remaining if tuple(d["rank"]) == highest]
    # Equal refreshes of the same chart/scope/result are one source, not ambiguity.
    unique = {}
    for record, decision in winners:
        identity = aer.encoded([record["owner"], record["origin"], record["scope"], record["result"]])
        unique.setdefault(identity, []).append((record, decision))
    if len(unique) != 1:
        for _, decision in winners:
            decision["reason"] = "ambiguous_equal_candidates"
        return {"status": "ambiguous", "selected": [], "decisions": decisions}
    chosen, choice = sorted(next(iter(unique.values())), key=lambda pair: pair[0]["id"])[0]
    choice.update(selected=True, reason="scope_metric_link_tab_match")
    for _, decision in remaining:
        if not decision["selected"]:
            decision["reason"] = "equivalent_duplicate" if tuple(decision["rank"]) == highest else "lower_tab_or_link_rank"
    return {"status": "resolved", "selected": [chosen["id"]], "decisions": decisions}


def readable_scope(record):
    parts = [f"{item['column']}: {', '.join(item['values'])}" for item in record["scope"]["filters"]]
    if record["scope"]["period_scope"] == "all_fixture_dates" and not parts:
        parts.append("전체 지역")
    parts.append({"all_closed_months": "전체 완결월 · 월 filter 제외",
                  "all_fixture_dates": "fixture 전체 날짜", "selected_month": "선택 월"}[record["scope"]["period_scope"]])
    return " · ".join(parts)


def number(value, unit):
    if value is None:
        return "계산 불가"
    decimal = Decimal(value)
    if unit == "ratio":
        decimal *= 100
    return f"{decimal:,.2f}".rstrip("0").rstrip(".") + {"ratio": "%", "KRW": "원", "KRW/ea": "원/개", "ea": "개", "%p": "%p"}[unit]


def make_card(record, dashboard, intent, role):
    spec = next(m for m in record["scope"]["metrics"] if m["id"] == intent["metric"])
    points = values(record, intent["metric"])
    points = [{**point, "display": number(point["value"], spec["unit"])} for point in points]
    share = {}
    if intent["metric"] == "category_revenue" and intent["operation"] == "rank":
        share = {"share_basis": points, "scope_total": str(sum(Decimal(p["value"]) for p in points)),
                 "regions": [v for f in record["scope"]["filters"] if f["column"] == "region" for v in f["values"]]}
    if intent["operation"] == "rank" and points:
        numeric = [point for point in points if point["value"] is not None]
        if numeric:
            maximum = max(Decimal(p["value"]) for p in numeric)
            points = [p for p in numeric if Decimal(p["value"]) == maximum]
    return {**share, "evidence_id": record["id"], "role": role, "scope": readable_scope(record),
            "source": chart_location(dashboard, record), "metric": spec,
            "values": points, "queried_at": record["provenance"].get("queried_at"),
            "recorded_at": record["provenance"].get("recorded_at"),
            "is_cached": record["provenance"].get("is_cached"),
            "cached_at": record["provenance"].get("cached_at"),
            "provenance": "차트 결과" if record["origin"]["kind"] == "chart" else "저장된 절차 결과",
            "reason": "이전 질문의 소유 근거" if role == "이전 답변" else "질문 당시 범위·지표·grain·기간 일치",
            "limitation": "관측값이며 원인은 현재 근거로 확인하지 못함"}


def claims_for(cards, intent):
    if intent.get("metric") == "unit_cost" and intent["scope"] == "compare":
        return []  # Scalar pairs are not an approved unit-cost comparison basis.
    claims = []
    for index, card in enumerate(cards, 1):
        for point in card["values"]:
            target = " · ".join(str(v) for v in point["dimensions"].values())
            if "share_basis" in card:
                total = Decimal(card["scope_total"])
                revenue = Decimal(point["value"])
                tied = len(card["values"]) > 1
                region = ", ".join(card["regions"])
                place = " in " + region if region else " across all regions"
                leader = "ties for first" if tied else "leads"
                rank_ko = "공동 1위" if tied else "1위"
                role = "Previously, " if card["role"] == "이전 답변" else ""
                summary = f"{role}{target} {leader}{place} with KRW {revenue:,f} of KRW {total:,f}"
                text = f"{region or '전체 지역'} 매출 {rank_ko}: {target}, {revenue:,f}원 / 총 {total:,f}원"
                if total:
                    share = number(str(revenue / total), "ratio")
                    english = f"{summary} ({share})."
                    text += f" ({share})."
                    calculation = f"{revenue:,f} / {total:,f} × 100 = {share}"
                else:
                    english = f"{summary}. The total is zero, so the share is undefined."
                    text += ". 합계가 0이므로 비중을 계산할 수 없습니다."
                    calculation = f"{revenue:,f} / 0"
                claims.append({"text": text, "text_en": english, "evidence_ids": [card["evidence_id"]],
                    "value_paths": [p["path"] for p in card["share_basis"]], "citations": [index],
                    "derivation_ref": "top-category-share-of-scope", "calculation": calculation})
                continue
            claims.append({"text": f"{card['role']} {target} {card['metric']['label']}: {number(point['value'], card['metric']['unit'])}",
                "evidence_ids": [card["evidence_id"]], "value_paths": [point["path"]],
                "citations": [index], "derivation_ref": None, "calculation": "차트에서 읽은 값" if card["provenance"] == "차트 결과" else "저장된 실행에서 읽은 값"})
    if intent["scope"] == "compare":
        left, right = cards
        # D2 compares accepted values only; period-change computation belongs to D4.
        if len(left["values"]) != 1 or len(right["values"]) != 1 or any(c["values"][0]["value"] is None for c in cards):
            return []
        a, b = [Decimal(c["values"][0]["value"]) for c in cards]
        difference = (a - b) * (100 if left["metric"]["unit"] == "ratio" else 1)
        unit = "%p" if left["metric"]["unit"] == "ratio" else left["metric"]["unit"]
        formula = f"{number(str(a), left['metric']['unit'])} − {number(str(b), right['metric']['unit'])} = {number(str(difference), unit)}"
        claims.append({"text": f"현재 − 이전: {number(str(difference), unit)}",
            "evidence_ids": [c["evidence_id"] for c in cards],
            "value_paths": [c["values"][0]["path"] for c in cards], "citations": [1, 2],
            "derivation_ref": "d2-current-minus-parent-v1", "calculation": formula})
    return claims


def owned(connection, dashboard, turn_id):
    row = connection.execute("""SELECT e.evidence_json FROM chat_evidence_turns e
        JOIN chat_turns t USING(turn_id) WHERE e.turn_id=%s AND t.session_id=%s
        AND t.superset_dashboard_id=%s""", (turn_id, dashboard.session_id, dashboard.dashboard_id)).fetchone()
    if not row:
        raise HTTPException(404, "resource not found")
    return row[0]


def history(app_connect, dashboard, state, ids):
    """Never expose cached numeric answers before checking current source permission."""
    with bounded_connect(app_connect)() as connection:
        rows = connection.execute("""SELECT e.turn_id::text,e.evidence_json
            FROM chat_evidence_turns e JOIN chat_turns t USING(turn_id)
            WHERE e.turn_id=ANY(%s::uuid[]) AND t.session_id=%s AND t.superset_dashboard_id=%s""",
            (ids, dashboard.session_id, dashboard.dashboard_id)).fetchall()
    references = {evidence_id for _, payload in rows for evidence_id in payload["selected"]}
    if references:
        checked = aer.read(app_connect, dashboard, state, evidence_ids=sorted(references))["records"]
        if references != {record["id"] for record in checked}:
            raise SourceRejected("evidence_binding_changed")
        hashes = {record["id"]: record_hash(record) for record in checked}
        if any(hashes[evidence_id] != payload["selected_hashes"][evidence_id]
               for _, payload in rows for evidence_id in payload["selected"]):
            raise SourceRejected("evidence_reference_changed")
    for _, item in rows:
        if item["status"] == "resolving" and aer.timestamp(item["resolver"]["deadline"]) < datetime.now(timezone.utc):
            item.update(status="failed", status_basis="expired_reservation_at_read_not_persisted",
                reason="resolver_recovery_required", assistant_message="질문 해석이 중단되었습니다. 자동 재호출하지 않습니다. 새 질문으로 명시적으로 다시 요청해 주세요.")
    return dict(rows)


def record_hash(record):
    return aer.digest({key: value for key, value in record.items() if key != "eligibility"})


def history_turn_hash(turn):
    return aer.digest({key: turn[key] for key in ("turn_id", "status", "intent", "selected", "selected_hashes")})


def verify_resolver_history(app_connect, dashboard, state, resolver):
    expected = resolver.get("history_hashes", {})
    if not expected:
        return
    checked = history(app_connect, dashboard, state, list(expected))
    if set(checked) != set(expected) or any(history_turn_hash(checked[key]) != value for key, value in expected.items()):
        raise SourceRejected("resolver_history_changed")


def get(app_connect, dashboard, state, turn_id):
    result = history(app_connect, dashboard, state, [turn_id])
    if turn_id not in result:
        raise HTTPException(404, "resource not found")
    return result[turn_id]


def mark_resolver_status(resolver, status):
    selection = resolver["model_plan_selection"] if resolver.get("model_output_contract") in {"d3-factored-plan-v1", "d3-semantic-plan-v1", "d3-admissible-plan-v1", "d3-direct-ref-plan-v1", "d3-difference-ref-plan-v1", "d3-explicit-followup-v1", "d3-semantic-target-v1"} else resolver["model_decision"]
    resolver.update(final_status=status, model_selection_accepted=(
        status == "resolved" and resolver["decision"] == "resolved"
        and selection["status"] == "resolved"))


def normalize_resolver_result(payload):
    if payload["status"] != "resolved":
        payload.update(selected=[], selected_hashes={}, cards=[], claims=[])
        for decision in payload["decisions"]:
            decision["selected"] = False
    mark_resolver_status(payload["resolver"], payload["status"])


def create(app_connect, dashboard, state, body, *, resolver=None, reservation=None):
    app_connect = bounded_connect(app_connect)
    request_hash = reservation["request_hash"] if reservation else aer.digest({key: value for key, value in body.items() if key != "idempotency_key"})
    with app_connect() as connection:
        row = connection.execute("""SELECT turn_id::text,request_hash FROM chat_evidence_turns
            WHERE session_id=%s AND idempotency_key=%s""", (dashboard.session_id, body["idempotency_key"])).fetchone()
    if row and not reservation:
        if row[1] != request_hash:
            raise HTTPException(409, "evidence_request_conflict")
        return get(app_connect, dashboard, state, row[0])
    intent = body["intent"]
    records = aer.read(app_connect, dashboard, state)["records"]
    selection = retrieve(records, dashboard, state, intent)
    cards, parent = [], None
    if intent["scope"] in {"previous", "compare"}:
        if not body.get("parent_turn_id"):
            selection.update(status="ambiguous", selected=[], reason="parent_question_required")
        else:
            parent = get(app_connect, dashboard, state, body["parent_turn_id"])
            if parent["status"] != "resolved" or len(parent["selected"]) != 1:
                selection.update(status="ambiguous", selected=[], reason="parent_requires_one_accepted_evidence")
            else:
                previous = aer.read(app_connect, dashboard, state, parent["selected"][0])
                reason = compatible(previous, intent)
                if reason:
                    selection.update(status="ambiguous", selected=[], reason="parent_" + reason)
                elif intent["scope"] == "previous":
                    selection.update(status="resolved", selected=[previous["id"]], reason="explicit_parent_history")
                    cards = [make_card(previous, dashboard, intent, "이전 답변")]
                elif selection["status"] == "resolved":
                    current = next(r for r in records if r["id"] == selection["selected"][0])
                    if (current["owner"] != previous["owner"] or current["scope"]["dimensions"] != previous["scope"]["dimensions"]
                        or current["scope"]["period_scope"] != previous["scope"]["period_scope"]
                        or current["scope"]["policy_version"] != previous["scope"]["policy_version"]
                        or current["scope"]["filters"] == previous["scope"]["filters"]
                        or [f for f in current["scope"]["filters"] if f["column"] == "invoice_month"]
                           != [f for f in previous["scope"]["filters"] if f["column"] == "invoice_month"]):
                        selection.update(status="ambiguous", selected=[], reason="comparison_scopes_not_distinct_or_compatible")
                    else:
                        selection["selected"].append(previous["id"])
                        cards = [make_card(current, dashboard, intent, "질문 당시"), make_card(previous, dashboard, intent, "이전 답변")]
    elif selection["status"] == "resolved":
        cards = [make_card(next(r for r in records if r["id"] == selection["selected"][0]), dashboard, intent, "질문 당시")]
    if resolver:
        # Model proposals never replace the existing semantic/scope/TTL gate.
        expected = resolver.get("expected_selected", [])
        if resolver["decision"] != "resolved":
            selection.update(status=resolver["decision"], selected=[], reason=resolver["reason"])
        elif selection["status"] == "resolved" and selection["selected"] != expected:
            selection.update(status="ambiguous", selected=[], reason="resolver_selection_disagrees_with_server")
        elif selection["status"] == "resolved" and any(
            record_hash(record) != resolver["candidate_hashes"].get(record["id"])
            for record in records if record["id"] in expected):
            raise SourceRejected("evidence_reference_changed")
    claims = claims_for(cards, intent) if cards else []
    if cards and not claims and selection["status"] == "resolved":
        reason = "unit_cost_comparison_requires_approved_basis" if intent["metric"] == "unit_cost" and intent["scope"] == "compare" else "comparison_value_unavailable"
        selection.update(status="needs_evidence", selected=[], reason=reason)
        cards = []
    if selection["status"] != "resolved":
        cards, claims = [], []
    for decision in selection["decisions"]:
        decision["selected"] = decision["evidence_id"] in selection["selected"]
        if intent["scope"] == "previous" and decision["selected"]:
            decision["reason"] = "explicit_parent_history"
    if parent and cards:
        if previous["id"] not in {record["id"] for record in records}:
            records.append(previous)
        if previous["id"] not in {decision["evidence_id"] for decision in selection["decisions"]}:
            selection["decisions"].append({"evidence_id": previous["id"], "selected": True,
                "rank": None, "reason": "explicit_parent_history_outside_recent_100"})
    answer = "\n".join(c["text"] + "".join(f"[{n}]" for n in c["citations"]) for c in claims)
    if not answer:
        if selection.get("reason") == "unit_cost_comparison_requires_approved_basis":
            answer = "단위원가 비교에는 승인된 비교 근거가 필요합니다. 새 계산은 실행하지 않았습니다."
        else:
            answer = "범위 확인 필요: 지표·대상 또는 이전 질문을 명시해 주세요." if selection["status"] == "ambiguous" else "근거 부족 또는 갱신 필요: BI에서 해당 표를 새로 조회해 주세요. 새 계산은 실행하지 않았습니다."
    if selection["status"] == "unsupported":
        answer = "지원하지 않는 질문입니다. 새 업무 조회·MCP·계산을 실행하지 않았습니다."
    turn_id = reservation["turn_id"] if reservation else str(uuid4())
    payload = {"turn_id": turn_id, "protocol": PROTOCOL, "message": body["message"],
               "intent": intent, "question_state": deepcopy(state), "parent_turn_id": body.get("parent_turn_id"),
               **selection, "cards": cards, "claims": claims, "assistant_message": answer,
               "selected_hashes": {record["id"]: record_hash(record) for record in records if record["id"] in selection["selected"]},
               "language_baseline": language_baseline(records, body["message"]),
               "model_called": False, "new_business_queries": 0, "new_mcp_calls": 0}
    if resolver:
        payload.update(protocol="d3-context-resolver-v1", resolver=resolver,
                       model_called=resolver["model_called"])
        if selection["selected"]:
            final_records = aer.read(app_connect, dashboard, state, evidence_ids=selection["selected"])["records"]
            if (set(selection["selected"]) != {record["id"] for record in final_records}
                or any(record_hash(record) != resolver["candidate_hashes"].get(record["id"]) for record in final_records)):
                raise SourceRejected("evidence_reference_changed")
            primary = next(record for record in final_records if record["id"] == selection["selected"][0])
            if intent["scope"] in {"current", "compare"} and not primary["eligibility"]["within_ttl"]:
                payload.update(status="needs_evidence", selected=[], selected_hashes={}, cards=[], claims=[], reason="server_refresh_required")
                answer = "현재 근거의 조회 기한이 만료됐습니다. BI 표를 갱신해 주세요. 이전 값으로 대신 답하지 않았습니다."
                payload["assistant_message"] = answer
        normalize_resolver_result(payload)
    with app_connect() as connection:
        if find_owned_dashboard(connection, dashboard.session_id, dashboard.workspace_id,
                                dashboard.session_id, dashboard.dashboard_id) != dashboard:
            raise HTTPException(404, "resource not found")
        connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                           (dashboard.session_id + body["idempotency_key"],))
        existing = connection.execute("""SELECT turn_id::text,request_hash,evidence_json FROM chat_evidence_turns
            WHERE session_id=%s AND idempotency_key=%s FOR UPDATE""", (dashboard.session_id, body["idempotency_key"])).fetchone()
        if reservation:
            if (not existing or existing[0] != turn_id or existing[1] != request_hash
                or existing[2].get("status") != "resolving"
                or existing[2]["question_state"] != state):
                raise HTTPException(409, "resolver_reservation_changed")
            verify_resolver_history(app_connect, dashboard, state, resolver)
            if aer.timestamp(existing[2]["resolver"]["deadline"]) <= datetime.now(timezone.utc):
                raise SourceRejected("resolver_deadline_expired")
            if payload["selected"] and intent["scope"] in {"current", "compare"}:
                expiry = aer.timestamp(primary["provenance"].get("expires_at"))
                if expiry is None or expiry <= datetime.now(timezone.utc):
                    answer = "현재 근거의 조회 기한이 만료됐습니다. BI 표를 갱신해 주세요. 이전 값으로 대신 답하지 않았습니다."
                    payload.update(status="needs_evidence", selected=[], selected_hashes={}, cards=[], claims=[],
                                   reason="server_refresh_required", assistant_message=answer)
                    normalize_resolver_result(payload)
            connection.execute("UPDATE chat_evidence_turns SET evidence_json=%s::jsonb WHERE turn_id=%s",
                               (aer.encoded(payload), turn_id))
            connection.execute("UPDATE chat_turns SET assistant_message=%s,agent_json=%s::jsonb WHERE turn_id=%s",
                (answer, aer.encoded(resolver), turn_id))
            return payload
        if existing:
            if existing[1] != request_hash:
                raise HTTPException(409, "evidence_request_conflict")
        else:
            connection.execute("""INSERT INTO chat_turns(turn_id,session_id,superset_dashboard_id,
                user_message,assistant_message,analysis_state,state_revision,agent_json)
                VALUES(%s,%s,%s,%s,%s,%s::jsonb,%s,%s::jsonb)""",
                (turn_id, dashboard.session_id, dashboard.dashboard_id, body["message"], answer,
                 aer.encoded(state), state["revision"], aer.encoded({"model_called": False, "decision": "typed_evidence_retrieval"})))
            connection.execute("""INSERT INTO chat_evidence_turns
                (turn_id,session_id,idempotency_key,request_hash,evidence_json) VALUES(%s,%s,%s,%s,%s::jsonb)""",
                (turn_id, dashboard.session_id, body["idempotency_key"], request_hash, aer.encoded(payload)))
    return get(app_connect, dashboard, state, existing[0]) if existing else payload
