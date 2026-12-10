"""Small payload/tuple checks; independent live model evaluation uses separate inputs."""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import itertools
import json
import math
import random
import re
from uuid import UUID
from unittest.mock import MagicMock, patch

import anyio
import httpx2
import semantic_intent

from agent_router import AgentUnavailable, bounded_completion, completion_body
from analysis_scope import OwnedDashboard
from analysis_evidence import digest, metric_specs
from context_resolver import SYSTEM, COLUMNAR_HELP, MODEL_OUTPUT_CONTRACT, NATIVE_METHOD, PROTOCOL, CANDIDATE_ENCODING, MAX_PAYLOAD_BYTES, columnar_candidates, catalog_hash, catalog_ref, decode_plan, native_constraint, native_pattern, payload, prepare_context, validate_proposal, model_content, explicit_meaning_conflict, recent_completed_turn_ids, reserve, resolve
from evidence_retrieval import claims_for, history as read_history, normalize_resolver_result, retrieve, record_hash, verify_resolver_history
from postgres_source import SourceRejected


def transport_checks(context, state, dashboard):
    """Capture actual transport bytes for both callers without network or storage."""
    from workflow_chat import route

    original = deepcopy(context)
    semantic = semantic_intent.contract(context, state, dashboard.kind)
    body = semantic_intent.payload(semantic, "twinbi-local")
    unchanged_body = deepcopy(body)
    refs = {record["id"]: ref for ref, record in context["mapping"].items()}
    parent_ref = next(ref for ref,p in context["parents"].items() if p["selected"] == ["a"])
    proposal = {"status": "resolved", "metric": "margin_ratio", "operation": "value",
        "scope": "compare", "parent_ref": parent_ref, "calendar_relation": None}
    selection = {"status": "resolved", "plan_ref": f"{semantic['public']['catalog_ref']}/margin_ratio.value/difference:{parent_ref}"}
    captured, clients, deadlines = [], [], []
    mode = "valid"

    def receive(request):
        assert request.method == "POST" and request.url == "http://localhost/v1/chat/completions"
        assert request.headers["accept-encoding"] == "identity"
        raw = request.content
        captured.append(raw)
        if mode == "redirect":
            return httpx2.Response(302, headers={"Location": "http://invalid.test/"})
        if mode == "compressed":
            return httpx2.Response(200, headers={"Content-Encoding": "gzip"}, stream=httpx2.ByteStream(b"unread"))
        if mode == "large":
            return httpx2.Response(200, stream=httpx2.ByteStream(b"x" * 65537))
        outgoing = json.loads(raw)
        content = selection if "oneOf" in outgoing["json_schema"] else {"intent": "profitability"}
        return httpx2.Response(200, stream=httpx2.ByteStream(json.dumps(
            {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(content),
                "reasoning_content": "PRIVATE-REASONING-CANARY"}}]}).encode()))

    real_client, real_deadline = httpx2.AsyncClient, anyio.fail_after

    def client(**kwargs):
        assert kwargs == {"timeout": 20.0, "follow_redirects": False, "trust_env": False}
        clients.append(kwargs)
        return real_client(transport=httpx2.MockTransport(receive), **kwargs)

    def deadline(seconds):
        assert seconds == 20.0
        deadlines.append(seconds)
        return real_deadline(seconds)

    config = {"model": "twinbi-local", "base_url": "http://localhost/v1", "timeout": 60}
    with patch("agent_router.httpx2.AsyncClient", side_effect=client), patch("agent_router.anyio.fail_after", side_effect=deadline):
        with patch("context_resolver.load_context", return_value=context), patch("context_resolver.settings", return_value=config), patch(
                "context_resolver.retrieval.create", side_effect=lambda *args, resolver, **kwargs: resolver):
            evidence = anyio.run(resolve, None, dashboard, state,
                {"message": "아까 A와 비교하면?", "idempotency_key": "unused"}, "unused", "unused")
        assert len(captured) == 1 and evidence["model_plan_selection"] == selection
        assert evidence["catalog_decision"] == proposal and "model_decision" not in evidence
        assert evidence["model_output_contract"] == semantic_intent.CONTRACT
        assert "PRIVATE-REASONING-CANARY" not in json.dumps(evidence)
        assert evidence["plan_catalog_hash"] == semantic["hash"]
        assert evidence["semantic_constraint"] == {"method": semantic_intent.METHOD, "source_selection": "server_existing_retrieve"}
        assert evidence["outbound_payload_hash"] == hashlib.sha256(captured[0]).hexdigest()
        assert captured[0] == completion_body(body) and json.loads(captured[0]) == unchanged_body
        wire = json.loads(captured[0])
        wire_public = decoded_public(wire)
        assert wire["messages"][0] == {"role": "system", "content": semantic_intent.SYSTEM}
        assert wire_public == semantic["public"] and "candidates" not in wire_public
        assert evidence["plan_catalog"] == wire_public
        assert list(json.loads(wire["messages"][1]["content"]))[-1] == "question"
        for branch in wire["json_schema"]["oneOf"]:
            assert list(branch["properties"]) == ["status", "plan_ref"]
        selection = {"status": "ambiguous", "plan_ref": ""}
        with patch("context_resolver.load_context", return_value=context), patch("context_resolver.settings", return_value=config), patch(
                "context_resolver.retrieval.create", side_effect=lambda *args, resolver, **kwargs: resolver):
            unresolved = anyio.run(resolve, None, dashboard, state,
                {"message": "unused", "idempotency_key": "unused"}, "unused", "unused")
        assert len(captured) == 2 and unresolved["model_plan_selection"] == selection
        assert unresolved["catalog_decision"] is None and "model_decision" not in unresolved
        assert not unresolved["semantic_intent_accepted"]
        assert unresolved["decision"] == "ambiguous" and unresolved["expected_selected"] == []
        with patch("workflow_chat.settings", return_value=config):
            intent, workflow_evidence = anyio.run(route, "이 상품 지금 수익성 괜찮아?")
        assert len(captured) == 3 and intent == "profitability" and "error" not in workflow_evidence
        assert workflow_evidence["outbound_payload_hash"] == hashlib.sha256(captured[2]).hexdigest()
        assert captured[2] == completion_body(workflow_evidence["outbound_payload"])
        assert list(json.loads(captured[2])["json_schema"]["properties"]) == ["intent"]
        workflow_wire = json.loads(captured[2])
        assert workflow_wire["max_tokens"] == 512 and workflow_wire["reasoning_budget_tokens"] == 64
        assert workflow_wire["reasoning_effort"] == "low"
        for mode in ("redirect", "compressed", "large"):
            before = len(captured)
            try:
                anyio.run(bounded_completion, body, config["base_url"] + "/chat/completions", 60)
            except AgentUnavailable as error:
                assert error.reason == ("agent_response_too_large" if mode == "large" else "agent_http_error")
            else:
                raise AssertionError("transport guard accepted " + mode)
            assert len(captured) == before + 1
    assert len(clients) == len(deadlines) == len(captured) == 6
    assert context == original and body == unchanged_body


def codec_checks(context, state):
    # Parser/domain coverage still exercises all registered metrics, independently of source projection.
    from context_resolver import METRICS
    context = deepcopy(context)
    context["public"]["metrics"] = deepcopy(list(METRICS.values()))
    original = deepcopy(context)
    assert MODEL_OUTPUT_CONTRACT == "d3-difference-ref-plan-v1" and NATIVE_METHOD == "public_metric_period_distinct_refs_v1"
    metrics = ["revenue", "cogs", "gross_profit", "margin_ratio", "unit_cost", "quantity",
               "category_revenue", "category_cost", "category_profit"]
    operations = ["value", "table", "rank", "months"]
    assert [m["id"] for m in context["public"]["metrics"]] == metrics
    assert hashlib.sha256(SYSTEM.encode()).hexdigest() == "c5722ee5585634459d5d24a3b468bf1242d7bbe148da5e24b582747278024ee6"
    assert len(SYSTEM.split()) == 118

    def rejected(raw, current):
        try:
            decode_plan(raw, current)
        except (ValueError, TypeError, KeyError):
            return
        raise AssertionError("invalid plan selection admitted")

    def rejected_replay(raw, current):
        rejected(raw, current)
        for branch in payload(current, "twinbi-local")["json_schema"]["oneOf"]:
            if branch["properties"]["status"] == {"const": "resolved"}:
                assert not re.fullmatch(branch["properties"]["plan_ref"]["pattern"], json.loads(raw)["plan_ref"])

    for n, parents in itertools.product((0, 1, 2, 5), (False, True)):
        current = deepcopy(context)
        current["public"]["candidates"] = [{**context["public"]["candidates"][0], "ref": f"c{i:010x}",
            "metrics": [metrics[(i + 2) % 9], metrics[(i + 3) % 9]]} for i in range(n)]
        if not parents:
            current["parents"], current["public"]["recent"] = {}, []
        body = payload(current, "twinbi-local")
        supplied = decoded_public(body)
        assert {key: value for key, value in supplied.items() if key not in {"plan_catalog", "current_candidate_refs"}} == current["public"]
        sources = [candidate["ref"] for candidate in current["public"]["candidates"]]
        tag = supplied["plan_catalog"]["catalog_ref"]
        binding = {"model_output_contract": MODEL_OUTPUT_CONTRACT, "metric_order": metrics,
                   "candidate_order": sources, "has_parents": parents}
        assert tag == "p" + hashlib.sha256(json.dumps(binding, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:10]
        legacy_binding = {key: value for key, value in binding.items() if key != "model_output_contract"}
        legacy_tag = "p" + hashlib.sha256(json.dumps(legacy_binding, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:10]
        assert tag != legacy_tag
        assert supplied["plan_catalog"]["target_axes"] == ({"current": "current:<candidate_ref>",
            "previous": "previous:<candidate_ref>", "difference": "difference:<candidate_ref>.<candidate_ref>"}
            if parents else {"current": "current:<candidate_ref>"})
        actual_pattern = body["json_schema"]["oneOf"][0]["properties"]["plan_ref"].get("pattern")
        final_binding = {"catalog": supplied["plan_catalog"], "metric_order": metrics, "candidate_order": sources,
                         "native_method": "public_metric_period_distinct_refs_v1", "native_pattern": actual_pattern}
        assert catalog_hash(current) == hashlib.sha256(json.dumps(final_binding, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        targets = [(f"current:{ref}", "current", [ref]) for ref in sources]
        if parents:
            targets += [(f"previous:{ref}", "previous", [ref]) for ref in sources]
            targets += [(f"difference:{left}.{right}", "compare", [left, right]) for left, right in itertools.product(sources, repeat=2)]
        seen, legacy_seen, native_count = set(), set(), 0
        for m, o, (target, scope, refs) in itertools.product(range(9), range(4), targets):
            raw = {"status": "resolved", "plan_ref": f"{tag}/{metrics[m]}.{operations[o]}/{target}"}
            selection, decision = decode_plan(json.dumps(raw), current)
            assert selection == raw
            assert decision == {"status": "resolved", "metric": metrics[m], "operation": operations[o], "scope": scope, "candidate_refs": refs}
            legacy_target = ("compare:" + ".".join(refs)) if scope == "compare" else (scope + ":" + refs[0])
            legacy_ref = f"{legacy_tag}/{metrics[m]}.{operations[o]}/{legacy_target}"
            legacy_seen.add(legacy_ref)
            assert legacy_target.replace("compare:", "difference:") == target
            rejected_replay(json.dumps({"status": "resolved", "plan_ref": legacy_ref}), current)
            period = "all_closed_months" if operations[o] == "months" else "all_fixture_dates" if metrics[m].startswith("category_") else "selected_month"
            supported = all(metrics[m] in current["public"]["candidates"][sources.index(source)]["metrics"]
                and current["public"]["candidates"][sources.index(source)]["period"] == period for source in refs)
            in_native = bool(actual_pattern and re.fullmatch(actual_pattern, raw["plan_ref"]))
            assert in_native == (supported and (scope != "compare" or len(set(refs)) == 2))
            native_count += in_native
            statistics = native_constraint(current, raw, decision)
            k = sum(metrics[m] in candidate["metrics"] and candidate["period"] == period for candidate in current["public"]["candidates"])
            target_count = k * (k - 1) if scope == "compare" else k
            assert statistics["selected"] == {"metric": metrics[m], "operation": operations[o], "scope": scope,
                "target_address_count": target_count, "target_forced": target_count == 1, "native_membership": in_native}
            seen.add((decision["metric"], decision["operation"], scope, tuple(refs)))
        assert len(seen) == 36 * (n * n + 2 * n if parents else n)
        assert len(legacy_seen) == len(seen)
        statistics = native_constraint(current)
        counts = {metric: sum(metric in candidate["metrics"] for candidate in current["public"]["candidates"]) for metric in metrics}
        assert statistics["metric_support_counts"] == counts and statistics["native_address_count"] == native_count
        operation_counts = {metric: {operation: sum(metric in c["metrics"] and c["period"] == (
            "all_closed_months" if operation == "months" else "all_fixture_dates" if metric.startswith("category_") else "selected_month")
            for c in current["public"]["candidates"]) for operation in operations} for metric in metrics}
        assert statistics["metric_operation_support_counts"] == operation_counts
        assert native_count == sum(k * (k - 1) + 2 * k if parents else k for ops in operation_counts.values() for k in ops.values())
        assert native_count <= 4 * sum(k * (k - 1) + 2 * k if parents else k for k in counts.values())
        assert statistics["selected"] is None
        first = sources[0] if sources else "c0000000000"
        for status in ("ambiguous", "needs_evidence", "unsupported"):
            raw = {"status": status, "plan_ref": ""}
            assert decode_plan(json.dumps(raw), current) == (raw, None)
            rejected(json.dumps({**raw, "plan_ref": tag + "/revenue.value/current:" + first}), current)
        for ref in ("", "i0.0/c0", "revenue.value/c0", "revenue.value/p0", "revenue.value/x0.0",
                    f"unknown.value/current:{first}", f"revenue.unknown/current:{first}", f"revenue.value/current:c{n:010x}",
                    f"revenueXvalue/current:{first}", f"revenue\\value/current:{first}", "revenue.value/current:c000000000",
                    f"revenue.value/current:{first}\n", f" revenue.value/current:{first}", f"Revenue.value/current:{first}",
                    f"revenue.Value/current:{first}", f"revenue.value.extra/current:{first}", f"revenue.value/current:{first.upper()}",
                    "revenue.value/current:", f"revenue.value/difference:{first}.", f"revenue.value/difference:.{first}",
                    f"revenue.value/difference:{first}", f"revenue.value/difference:{first}.{first}.{first}",
                    f"revenue.value/difference:{first}.c{n:010x}", f"revenue.value/compare:{first}.{first}",
                    "revenue.value/current:s0000000000"):
            rejected(json.dumps({"status": "resolved", "plan_ref": tag + "/" + ref}), current)
        if not parents:
            for ref in (f"revenue.value/previous:{first}", f"revenue.value/difference:{first}.{first}"):
                rejected(json.dumps({"status": "resolved", "plan_ref": tag + "/" + ref}), current)
        if not n:
            rejected(json.dumps({"status": "resolved", "plan_ref": tag + "/revenue.value/current:" + first}), current)
        valid = json.dumps({"status": "resolved", "plan_ref": tag + "/gross_profit.value/current:" + first})
        rejected(valid[:-1] + ',"plan_ref":"' + tag + '/revenue.value/current:' + first + '"}', current)
        rejected('{"status":"resolved","plan_ref":"revenue.value/c0"}', current)
        for raw in ('null', '[]', '{}', '{"status":"resolved","plan_ref":0}',
                    '{"status":"resolved","plan_ref":"revenue.value/c0","extra":true}',
                    '{"status":"resolved","plan_ref":"revenue.value/c0","plan_ref":"revenue.value/c0"}',
                    '{"status":"resolved","plan_ref":NaN}', '{"status":"resolved","plan_ref":Infinity}'):
            rejected(raw, current)
        changed = deepcopy(current)
        changed["public"].update(question="changed", current_scope_refs=["changed"], latest_distinct_history_scope_ref="changed")
        for candidate in changed["public"]["candidates"]:
            candidate.update(availability="refresh_required", active_tab=False, linked=False)
        for record in changed["mapping"].values():
            record.update(result={"rows": []}, eligibility={"within_ttl": False})
        assert catalog_hash(current) == catalog_hash(changed)
        assert supplied["plan_catalog"] == json.loads(payload(changed, "twinbi-local")["messages"][1]["content"])["plan_catalog"]
        changed["public"]["question"] = current["public"]["question"]
        assert completion_body(payload(current, "twinbi-local", state_on=False)) == completion_body(payload(changed, "twinbi-local", state_on=False))
        changed = deepcopy(current)
        for candidate in changed["public"]["candidates"]:
            candidate["metrics"] *= 2
        assert native_pattern(current) == native_pattern(changed) and catalog_hash(current) == catalog_hash(changed)
        if n > 1:
            changed["public"]["candidates"].reverse()
            assert catalog_hash(current) != catalog_hash(changed)
            rejected_replay(valid, changed)
        if n:
            changed = deepcopy(current)
            changed["public"]["candidates"][0]["metrics"] = ["category_profit"]
            assert catalog_ref(current) == catalog_ref(changed)
            assert native_pattern(current) != native_pattern(changed) and catalog_hash(current) != catalog_hash(changed)
            changed = deepcopy(current)
            changed["public"]["candidates"][0]["ref"] = "cfffffffffe"
            rejected_replay(valid, changed)
            changed = deepcopy(current)
            changed["public"]["metrics"].reverse()
            rejected_replay(valid, changed)
        changed = deepcopy(current)
        changed["parents"] = {} if parents else {"parent": {}}
        assert catalog_hash(current) != catalog_hash(changed)
        rejected_replay(valid, changed)
    changed = deepcopy(context)
    changed["public"]["metrics"].reverse()
    assert catalog_hash(context) != catalog_hash(changed)
    refs_by_id = {record["id"]: candidate["ref"] for candidate in context["public"]["candidates"]
                  for record in [context["mapping"][candidate["ref"]]]}
    # Native names do not route questions or repair an erroneous difference selection.
    difference_ref = f"{catalog_ref(context)}/margin_ratio.value/difference:{refs_by_id['b']}.{refs_by_id['a']}"
    selection, decision = decode_plan(json.dumps({"status": "resolved", "plan_ref": difference_ref}), context)
    assert selection["plan_ref"] == difference_ref and decision["scope"] == "compare"
    original_pattern, original_hash = native_pattern(context), catalog_hash(context)
    for question in ("두 결과를 함께 보여줘", "아까 결과만 다시 보여줘", "현재와 과거의 차이를 계산해줘",
                     "비교하지 말고 예전 것을 보여줘", "이전 기간의 결과", "앞서 본 지역 결과", "직전 상품 결과"):
        changed = deepcopy(context)
        changed["public"]["question"] = question
        assert native_pattern(changed) == original_pattern and catalog_hash(changed) == original_hash
        assert decode_plan(json.dumps(selection), changed)[1] == decision
        assert explicit_meaning_conflict(question, decision, [], "ratio") is None
    # Address validity does not excuse duplicate sources, wrong current scope or wrong metric.
    for ref in (f"margin_ratio.value/difference:{refs_by_id['b']}.{refs_by_id['b']}", f"margin_ratio.value/current:{refs_by_id['a']}", f"unit_cost.value/current:{refs_by_id['b']}"):
        selection, decision = decode_plan(json.dumps({"status": "resolved", "plan_ref": catalog_ref(context) + "/" + ref}), context)
        assert selection["plan_ref"] == catalog_ref(context) + "/" + ref
        try:
            validate_proposal(json.dumps(decision), context, state)
        except ValueError:
            pass
        else:
            raise AssertionError("catalog address bypassed original semantic guard")
    assert context == original
    for bad in (context["public"]["candidates"][1]["ref"], "c123", "s0000000000", "C0000000000", {}, None):
        changed = deepcopy(context)
        changed["public"]["candidates"][0]["ref"] = bad
        try:
            payload(changed, "twinbi-local")
        except ValueError:
            pass
        else:
            raise AssertionError("duplicate or malformed source ref registry admitted")


def admissibility_checks(context, state, dashboard):
    metrics = ["revenue", "cogs", "gross_profit", "margin_ratio", "unit_cost", "quantity", "category_revenue", "category_cost", "category_profit"]
    candidates = context["public"]["candidates"]
    tag, pattern = catalog_ref(context), native_pattern(context)
    targets = [(f"current:{candidate['ref']}", "current", [candidate["ref"]]) for candidate in candidates]
    targets += [(f"previous:{candidate['ref']}", "previous", [candidate["ref"]]) for candidate in candidates]
    targets += [(f"difference:{left['ref']}.{right['ref']}", "compare", [left["ref"], right["ref"]])
                for left in candidates for right in candidates]
    accepted = 0
    for metric, operation, (target, scope, refs) in itertools.product(metrics, ("value", "table", "rank", "months"), targets):
        proposal = {"status": "resolved", "metric": metric, "operation": operation, "scope": scope, "candidate_refs": refs}
        try:
            _, _, _, _, status = validate_proposal(json.dumps(proposal), context, state)
        except ValueError:
            continue
        if status == "resolved":
            accepted += 1
            assert re.fullmatch(pattern, f"{tag}/{metric}.{operation}/{target}")
    assert accepted == 18  # Two stored metrics × three non-months operations × current/previous/compare.
    unsupported = deepcopy(context)
    for candidate in unsupported["public"]["candidates"]:
        candidate["metrics"] = []
    assert unsupported["public"]["candidates"] and native_pattern(unsupported) is None
    assert len(payload(unsupported, "twinbi-local")["json_schema"]["oneOf"]) == 1
    assert native_constraint(unsupported)["native_address_count"] == 0
    wide = deepcopy(context)
    wide["public"]["candidates"] = [{**candidates[0], "ref": f"c{i:010x}", "metrics": ["margin_ratio"] if i in {1, 10} else []} for i in range(12)]
    wide_pattern = native_pattern(wide)
    for target in ("current:c0000000001", "current:c000000000a", "previous:c000000000a", "difference:c0000000001.c000000000a", "difference:c000000000a.c0000000001"):
        assert re.fullmatch(wide_pattern, f"{catalog_ref(wide)}/margin_ratio.value/{target}")
    for target in ("c1", "c10", "x1.10", "current:c0000000000", "current:c000000000b", "difference:c0000000001.c0000000000", "difference:c000000000a.c000000000a", "current:c000000000"):
        assert not re.fullmatch(wide_pattern, f"{catalog_ref(wide)}/margin_ratio.value/{target}")
    assert native_constraint(wide)["native_address_count"] == 18
    with patch("context_resolver.retrieval.compatible", side_effect=AssertionError("private compatibility used by builder")):
        assert native_pattern(context) == pattern
        payload(context, "twinbi-local")
        catalog_hash(context)
    refs_by_id = {context["mapping"][candidate["ref"]]["id"]: candidate["ref"] for candidate in candidates}
    for change in ("self", "current", "months", "unit", "period", "cardinality", "duplicate_metric"):
        changed = deepcopy(context)
        target = f"current:{refs_by_id['b']}"
        operation = "value"
        if change == "self":
            target = f"difference:{refs_by_id['b']}.{refs_by_id['b']}"
        elif change == "current":
            target = f"current:{refs_by_id['a']}"
        elif change == "months":
            operation = "months"
        else:
            record = next(r for r in changed["mapping"].values() if r["id"] == "b")
            if change == "unit":
                record["scope"]["metrics"][1]["unit"] = "KRW"
            elif change == "period":
                record["scope"]["period_scope"] = "all_closed_months"
            elif change == "cardinality":
                record["result"]["rows"] *= 2
            else:
                record["scope"]["metrics"].append(deepcopy(record["scope"]["metrics"][1]))
        raw = {"status": "resolved", "plan_ref": f"{tag}/margin_ratio.{operation}/{target}"}
        assert bool(re.fullmatch(native_pattern(changed), raw["plan_ref"])) == (change not in {"self", "months"})
        _, decision = decode_plan(json.dumps(raw), changed)
        try:
            validate_proposal(json.dumps(decision), changed, state)
        except ValueError:
            pass
        else:
            raise AssertionError("native necessity mistaken for server acceptance: " + change)
    for scope, expected in (("previous", "ambiguous"), ("current", "needs_evidence")):
        changed = deepcopy(context)
        if scope == "current":
            next(candidate for candidate in changed["public"]["candidates"] if candidate["ref"] == refs_by_id["b"])["availability"] = "refresh_required"
        ref = f"{tag}/margin_ratio.value/{scope}:{refs_by_id['b']}"
        assert re.fullmatch(native_pattern(changed), ref)
        _, decision = decode_plan(json.dumps({"status": "resolved", "plan_ref": ref}), changed)
        assert validate_proposal(json.dumps(decision), changed, state)[-1] == expected
    bad = {"status": "resolved", "plan_ref": f"{tag}/unit_cost.value/current:{refs_by_id['b']}"}
    assert not re.fullmatch(pattern, bad["plan_ref"])
    assert decode_plan(json.dumps(bad), context)[1]["metric"] == "unit_cost"
    semantic = semantic_intent.contract(context, state, dashboard.kind)
    bad_semantic = {"status": "resolved", "plan_ref": semantic["public"]["catalog_ref"] + "/unregistered_metric.value/current"}
    response = {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(bad_semantic)}}]}
    with patch("context_resolver.load_context", return_value=context), patch("context_resolver.settings", return_value={
            "model": "twinbi-local", "base_url": "http://localhost/v1", "timeout": 20}), patch(
            "context_resolver.bounded_completion", return_value=response), patch("context_resolver.fail",
            side_effect=lambda _, __, ___, evidence, reason: {"resolver": evidence, "reason": reason}), patch(
            "context_resolver.retrieval.create") as create:
        failed = anyio.run(resolve, None, dashboard, state, {"message": "unused"}, "unused", "unused")
    assert failed["reason"] == "resolver_response_invalid"
    assert failed["resolver"]["model_response"] == json.dumps(bad_semantic)
    assert not failed["resolver"].get("semantic_intent_accepted")
    assert not failed["resolver"]["model_selection_accepted"]
    create.assert_not_called()


def period_support_checks(context):
    from context_resolver import METRICS
    context = deepcopy(context)
    context["public"]["metrics"] = deepcopy(list(METRICS.values()))
    original = deepcopy(context)
    periods = ["selected_month", "all_closed_months", "all_fixture_dates", "unknown", "selected_month"]
    metrics = [m["id"] for m in context["public"]["metrics"]]
    changed = deepcopy(context)
    changed["public"]["candidates"] = [dict(context["public"]["candidates"][0], ref=f"c{i:010x}",
        metrics=metrics, period=period) for i, period in enumerate(periods)]
    pattern, tag = native_pattern(changed), catalog_ref(changed)
    counts = native_constraint(changed)
    assert counts["metric_support_counts"] == dict.fromkeys(metrics, 5)
    assert counts["selected"] is None
    native_count = 0
    for metric, operation in itertools.product(metrics, ("value", "table", "rank", "months")):
        expected_period = "all_closed_months" if operation == "months" else "all_fixture_dates" if metric.startswith("category_") else "selected_month"
        supported = {f"c{i:010x}" for i, period in enumerate(periods) if period == expected_period}
        assert counts["metric_operation_support_counts"][metric][operation] == len(supported)
        for role, sources in [(role, (f"c{i:010x}",)) for role in ("current", "previous") for i in range(5)] + [
                ("difference", (f"c{i:010x}", f"c{j:010x}")) for i in range(5) for j in range(5)]:
            selection = {"status": "resolved", "plan_ref": f"{tag}/{metric}.{operation}/{role}:" + ".".join(sources)}
            expected = all(source in supported for source in sources) and (role != "difference" or len(set(sources)) == 2)
            assert bool(re.fullmatch(pattern, selection["plan_ref"])) == expected
            _, decision = decode_plan(json.dumps(selection), changed)  # Broad decoder still preserves provider proposals.
            selected = native_constraint(changed, selection, decision)["selected"]
            expected_count = len(supported) * (len(supported) - 1) if role == "difference" else len(supported)
            assert selected["target_address_count"] == expected_count and selected["target_forced"] == (expected_count == 1)
            assert selected["native_membership"] == expected
            native_count += expected
    assert counts["native_address_count"] == native_count
    assert counts["metric_operation_support_counts"]["category_revenue"]["months"] == 1
    untrusted = deepcopy(changed)
    untrusted["public"]["question"] = "different metric, operation, entity, month and gold"
    for candidate in untrusted["public"]["candidates"]:
        candidate.update(availability="history", active_tab=False, linked=False)
    for record in untrusted["mapping"].values():
        record.update(result={"rows": []}, eligibility={"within_ttl": False})
        record["scope"].update(dimensions=["private"], policy_version="private")
        record["scope"]["metrics"][0]["unit"] = "private"
    assert native_pattern(untrusted) == pattern and native_constraint(untrusted) == counts
    untrusted["public"]["question"] = changed["public"]["question"]
    assert completion_body(payload(untrusted, "twinbi-local", state_on=False)) == completion_body(payload(changed, "twinbi-local", state_on=False))
    for candidate in changed["public"]["candidates"]:
        candidate["period"] = "unknown"
    assert native_pattern(changed) is None and len(payload(changed, "twinbi-local")["json_schema"]["oneOf"]) == 1
    assert native_constraint(changed)["native_address_count"] == 0
    assert context == original


def current_candidate_checks(context):
    original = deepcopy(context)
    baseline = payload(context, "twinbi-local", state_on=False)
    meanings = {"value": "single target", "table": "unchanged rows", "rank": "maximum-value rows", "months": "full closed-month table"}
    for labels in ([], ["history"], ["current"], ["refresh_required"],
                   ["current", "history", "current", "refresh_required", "history"]):
        current = deepcopy(context)
        current["public"]["candidates"] = [dict(context["public"]["candidates"][0],
            ref=f"c{i:010x}", availability=label,
            metrics=["revenue" if i % 2 else "category_cost"],
            period="selected_month" if i % 2 else "all_fixture_dates") for i, label in enumerate(labels)]
        # Same scope includes both current and historical parents; preserve given order.
        current["public"]["candidates"].reverse()
        current["public"]["current_candidate_refs"] = ["caller-supplied-not-a-fact"]
        unchanged = deepcopy(current)
        body = payload(current, "twinbi-local")
        supplied = decoded_public(body)
        assert supplied["plan_catalog"]["operation_meanings"] == meanings
        assert list(supplied["plan_catalog"]["operation_meanings"]) == supplied["plan_catalog"]["meaning_axes"]["operation"]
        assert "plan_catalog.operation_meanings" in SYSTEM
        expected = [f"c{i:010x}" for i in reversed(range(len(labels))) if labels[i] != "history"]
        assert supplied["current_candidate_refs"] == expected
        assert supplied["candidates"] == current["public"]["candidates"] and current == unchanged
        stripped = deepcopy(body)
        projected = json.loads(stripped["messages"][1]["content"])
        projected.pop("current_candidate_refs")
        stripped["messages"][1]["content"] = json.dumps(projected, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        assert hashlib.sha256(completion_body(body)).digest() != hashlib.sha256(completion_body(stripped)).digest()
        changed = deepcopy(current)
        changed["public"].update(question="different question", latest_allowed_intent={"metric": "unit_cost", "operation": "months"})
        changed["mapping"] = {}  # Original values/records cannot influence this public projection.
        changed_public = json.loads(payload(changed, "twinbi-local")["messages"][1]["content"])
        assert changed_public["plan_catalog"]["operation_meanings"] == meanings
        untrusted = deepcopy(current)
        untrusted["public"]["plan_catalog"] = {"operation_meanings": {"table": "rank"}, "catalog_ref": "caller"}
        for record in untrusted["mapping"].values():
            record.update(result={"rows": [{"private": "PRIVATE-VALUE-CANARY"}]}, eligibility={"within_ttl": False})
        untrusted_before = deepcopy(untrusted)
        for state_on in (True, False):
            trusted_body = payload(untrusted, "twinbi-local", state_on=state_on)
            trusted = json.loads(trusted_body["messages"][1]["content"])
            assert trusted["plan_catalog"] == supplied["plan_catalog"]
            assert trusted_body["json_schema"] == body["json_schema"]
            assert "PRIVATE-VALUE-CANARY" not in trusted_body["messages"][1]["content"]
            assert native_constraint(untrusted) == native_constraint(current)
        assert untrusted == untrusted_before
        assert changed_public["current_candidate_refs"] == expected
        assert payload(changed, "twinbi-local")["json_schema"] == body["json_schema"]
        assert catalog_hash(changed) == catalog_hash(current)
        switched = deepcopy(current)
        switched["public"].update(current_scope_refs=["other"], latest_distinct_history_scope_ref="other",
                                   current_candidate_refs=["other"])
        for candidate in switched["public"]["candidates"]:
            candidate.update(availability="history", active_tab=False, linked=False)
        assert completion_body(payload(current, "twinbi-local", state_on=False)) == completion_body(
            payload(switched, "twinbi-local", state_on=False))
        assert "current_candidate_refs" not in json.loads(payload(current, "twinbi-local", state_on=False)["messages"][1]["content"])
        assert native_pattern(switched) == native_pattern(current) and catalog_hash(switched) == catalog_hash(current)
    assert context == original and payload(context, "twinbi-local", state_on=False) == baseline


def decoded_public(body):
    public = json.loads(body["messages"][1]["content"])
    if "candidate_encoding" in public:
        public["candidates"] = columnar_roundtrip(public.pop("candidate_encoding"), public["candidates"])
    return public


def columnar_roundtrip(encoding, rows):
    """Independent decode oracle: presence/order is separate from JSON values."""
    columns, shared = encoding["columns"], encoding["shared"]
    orders = encoding.get("row_columns", [list(range(len(columns))) for _ in rows])
    restored = []
    for order, row in zip(orders, rows, strict=True):
        values, result = iter(row), {}
        for index in order:
            result[columns[index]] = deepcopy(shared[str(index)]) if str(index) in shared else next(values)
        try:
            next(values)
        except StopIteration:
            pass
        else:
            raise AssertionError("extra encoded candidate value")
        restored.append(result)
    return restored


def distinct_encoding_checks(context):
    rng = random.Random(0)
    strings = ["", "missing", "null", "row_columns", "shared", "\x00\n\"\\", "한글🌱", "1", "01"]
    def value(depth):
        if depth == 0:
            return rng.choice([None, False, True, 0, 1, -1, 0.0, -0.0, 1.5, *strings])
        if rng.choice([False, True]):
            return [value(depth - 1) for _ in range(rng.randrange(4))]
        return {key: value(depth - 1) for key in rng.sample(strings, rng.randrange(5))}
    cases = [[], [{}], [{"a": None}, {}], [{"a": True}, {"a": 1}], [{"a": 0}, {"a": 0.0}],
             [{"a": None, "b": {"shared": [None, "missing"]}}, {"b": {"shared": [None, "missing"]}, "a": None}]]
    cases.extend([{key: value(2) for key in rng.sample(strings, rng.randrange(5))}
                  for _ in range(rng.randrange(8))] for _ in range(100))
    for candidates in cases:
        before = deepcopy(candidates)
        encoding, rows = columnar_candidates(candidates)
        assert encoding["method"] == CANDIDATE_ENCODING
        restored = columnar_roundtrip(encoding, rows)
        assert json.dumps(restored, ensure_ascii=False) == json.dumps(candidates, ensure_ascii=False)
        assert candidates == before
    for n in (0, 1, 2, 5, 12, 32, 64, 103):
        current = deepcopy(context)
        refs = ["c" + hashlib.sha256(f"synthetic-{i}".encode()).hexdigest()[:10] for i in range(n)]
        current["public"]["candidates"] = [dict(context["public"]["candidates"][0], ref=ref,
            metrics=["margin_ratio"], period="selected_month", scope_ref="s" + ref[1:]) for ref in refs]
        for parents in (False, True):
            current["parents"] = context["parents"] if parents else {}
            pattern, tag = native_pattern(current), catalog_ref(current)
            if not n:
                assert pattern is None
                continue
            # Balanced partitions avoid a full quadratic pair listing.
            assert len(pattern) <= 18 * (24*n*(math.ceil(math.log2(n)) + 1) + 25*n + 200) + 64
            assert not any(token in pattern for token in ("(?=", "(?!", "(?<", r"\1"))
            for left, right in itertools.product(refs, repeat=2):
                address = f"{tag}/margin_ratio.value/difference:{left}.{right}"
                assert bool(re.fullmatch(pattern, address)) == (parents and left != right)
            for operation in ("value", "table", "rank"):
                for ref in refs:
                    assert re.fullmatch(pattern, f"{tag}/margin_ratio.{operation}/current:{ref}")
                    assert bool(re.fullmatch(pattern, f"{tag}/margin_ratio.{operation}/previous:{ref}")) == parents
        if n == 103:
            before = deepcopy(current)
            body = payload(current, "twinbi-local")
            public = json.loads(body["messages"][1]["content"])
            if "candidate_encoding" in public:
                assert columnar_roundtrip(public["candidate_encoding"], public["candidates"]) == current["public"]["candidates"]
            assert len(completion_body(body)) <= MAX_PAYLOAD_BYTES and current == before
    too_large = deepcopy(context)
    too_large["public"]["question"] = "oversized " * MAX_PAYLOAD_BYTES
    try:
        payload(too_large, "twinbi-local")
    except AgentUnavailable as error:
        assert error.reason == "resolver_context_too_large"
    else:
        raise AssertionError("columnar path bypassed the payload limit")


def target_meaning_checks(context, state):
    original = deepcopy(context)
    meanings = {
        "current": "current BI; exactly one source",
        "previous": "earlier result without comparison; exactly one source cited by an allowed recent single-evidence turn",
        "difference": "explicit comparison or difference; current-minus-history; exactly two distinct candidate references, current first, history second",
    }
    for has_parents, state_on in itertools.product((False, True), (False, True)):
        current = deepcopy(context)
        if not has_parents:
            current["parents"], current["public"]["recent"] = {}, []
        body = payload(current, "twinbi-local", state_on=state_on)
        supplied = decoded_public(body)
        catalog = supplied["plan_catalog"]
        keys = ["current", "previous", "difference"] if has_parents else ["current"]
        assert list(catalog["target_meanings"]) == list(catalog["target_axes"]) == keys
        assert catalog["target_meanings"] == {key: meanings[key] for key in keys}
        assert list(catalog).index("target_meanings") == list(catalog).index("target_axes") + 1
        # Literal 0f7abf7 catalog: removing only the new metadata restores its exact wire bytes.
        baseline_catalog = {
            "meaning_axes": {"metric": "metrics[].id", "operation": ["value", "table", "rank", "months"]},
            "operation_meanings": {"value": "single target", "table": "unchanged rows", "rank": "maximum-value rows", "months": "full closed-month table"},
            "meaning_ref": "<metric_id>.<operation>",
            "target_axes": {"current": "current:<candidate_ref>", **({"previous": "previous:<candidate_ref>",
                "difference": "difference:<candidate_ref>.<candidate_ref>"} if has_parents else {})},
            "plan_ref": "<catalog_ref>/<meaning_ref>/<target_ref>",
            "indexes": "candidate_refs are exact candidates[].ref; no array indexes",
            "catalog_ref": catalog_ref(current),
        }
        constraint = native_constraint(current)
        with patch("context_resolver.plan_catalog", return_value=baseline_catalog):
            baseline = payload(current, "twinbi-local", state_on=state_on)
            baseline_hash = catalog_hash(current)
            assert native_constraint(current) == constraint
        stripped = deepcopy(body)
        stripped_public = deepcopy(supplied)
        stripped_public["plan_catalog"].pop("target_meanings")
        stripped["messages"][1]["content"] = json.dumps(stripped_public, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        assert stripped_public == decoded_public(baseline)
        assert {key: value for key, value in stripped.items() if key != "messages"} == {
            key: value for key, value in baseline.items() if key != "messages"}
        assert completion_body(body) != completion_body(baseline) and catalog_hash(current) != baseline_hash
        assert body["json_schema"] == baseline["json_schema"]
        injected = deepcopy(current)
        injected["public"]["plan_catalog"] = {"target_meanings": {"previous": "compare"}, "catalog_ref": "caller"}
        trusted = payload(injected, "twinbi-local", state_on=state_on)
        assert json.loads(trusted["messages"][1]["content"]) == json.loads(body["messages"][1]["content"])
        assert trusted["json_schema"] == body["json_schema"]
        changed = deepcopy(current)
        changed["public"].update(question="different question", latest_allowed_intent={"metric": "quantity", "operation": "months"})
        for turn in changed["public"]["recent"]:
            turn["intent"] = {"metric": "quantity", "operation": "months"}
        for turn in changed["parents"].values():
            turn.update(message="PRIVATE-QUESTION", assistant_message="PRIVATE-ANSWER")
        for record in changed["mapping"].values():
            record.update(result={"rows": [{"private": "PRIVATE-VALUE"}]}, eligibility={"within_ttl": False})
        changed_body = payload(changed, "twinbi-local", state_on=state_on)
        assert json.loads(changed_body["messages"][1]["content"])["plan_catalog"] == catalog
        assert changed_body["json_schema"] == body["json_schema"] and catalog_hash(changed) == catalog_hash(current)
        assert "PRIVATE-" not in completion_body(changed_body).decode()
    refs = {record["id"]: ref for ref, record in context["mapping"].items()}
    for question in ("현재와 과거의 차이를 계산해줘", "비교하지 말고 예전 결과만 다시 보여줘"):
        current = deepcopy(context)
        current["public"]["question"] = question
        for target, expected_scope, expected_selected in (
                (f"previous:{refs['a']}", "previous", ["a"]),
                (f"difference:{refs['b']}.{refs['a']}", "compare", ["b", "a"])):
            raw = {"status": "resolved", "plan_ref": f"{catalog_ref(current)}/margin_ratio.value/{target}"}
            assert re.fullmatch(native_pattern(current), raw["plan_ref"])
            selection, decision = decode_plan(json.dumps(raw), current)
            assert selection == raw and decision["scope"] == expected_scope
            _, _, parent, selected, status = validate_proposal(json.dumps(decision), current, state)
            assert parent == "old-a" and selected == expected_selected and status == "resolved"
    assert context == original


def metric_meaning_checks(context):
    from context_resolver import METRICS, METRIC_MEANINGS
    assert set(METRIC_MEANINGS) == set(METRICS) == {
        "revenue", "cogs", "gross_profit", "margin_ratio", "unit_cost", "quantity",
        "category_revenue", "category_cost", "category_profit"}
    supplied = deepcopy(context)
    supplied["public"]["metrics"] = deepcopy(list(METRICS.values()))
    legacy = deepcopy(supplied)
    for metric in legacy["public"]["metrics"]:
        meaning = metric.pop("meaning")
        assert meaning == METRIC_MEANINGS[metric["id"]] and meaning.isascii()
        assert not any(char.isdigit() for char in meaning)
    body, old_body = payload(supplied, "twinbi-local"), payload(legacy, "twinbi-local")
    public, old_public = decoded_public(body), decoded_public(old_body)
    for metric in public["metrics"]:
        metric.pop("meaning")
    assert public == old_public
    assert {k: v for k, v in body.items() if k != "messages"} == {
        k: v for k, v in old_body.items() if k != "messages"}
    assert body["messages"][0] == old_body["messages"][0]
    assert catalog_hash(supplied) == catalog_hash(legacy)


def supplemental_metric_checks(dashboard, state, original):
    from analysis_evidence import METRICS as EVIDENCE_METRICS
    from context_resolver import METRIC_DOMAINS
    full = deepcopy(original)
    full["scope"]["metrics"] = metric_specs([label for label, spec in EVIDENCE_METRICS.items()
        if spec[0] in (*METRIC_DOMAINS["cost"], "target_margin", "target_gap")])
    assert len(full["scope"]["metrics"]) == 8
    gap = deepcopy(full); gap["id"] = "supplemental-gap"
    gap["origin"] = {"kind": "workflow", "run_kind": "graph_node", "tool_name": "cost.target_gap"}
    gap["scope"]["metrics"] = metric_specs(["목표 대비 이익 (KRW)"])
    period = deepcopy(gap); period["id"] = "supplemental-period"
    period["origin"]["tool_name"] = "cost.compare_unit_cost_period"
    period["scope"].update(metrics=[{"id": "unit_cost_period_change", "label": "승인된 직전달 단위원가 변화", "unit": "KRW/ea"}],
        dimensions=[], period_scope="approved_month_pair", policy_version="unit-cost-period-v1",
        periods={"current": "2026-02-01", "previous": "2026-01-01"})
    records = [full, gap, period]; before = deepcopy(records)
    context = prepare_context(records, [], state, dashboard, "generic metric")
    assert records == before
    assert context["candidate_hashes"] == {record["id"]: record_hash(record) for record in before}
    assert [m["id"] for m in context["public"]["metrics"]] == list(METRIC_DOMAINS["cost"])
    by_id = {context["mapping"][c["ref"]]["id"]: c["metrics"] for c in context["public"]["candidates"]}
    assert set(by_id[full["id"]]) == set(METRIC_DOMAINS["cost"])
    assert by_id[gap["id"]] == by_id[period["id"]] == []
    assert all(metric not in json.dumps(payload(context, "twinbi-local"))
        for metric in ("target_margin", "target_gap", "unit_cost_period_change"))


def pure_checks():
    dashboard = OwnedDashboard("session", "user_alpha", "ws_alpha", 2, None, None, "cost",
        UUID("11111111-1111-1111-1111-111111111111"), {"source_id": "source", "position": {
            "TAB-profit": {"type": "TAB", "meta": {"text": "PRIVATE-TAB-NAME"}},
            "CHART-2": {"parents": ["TAB-profit"], "meta": {"chartId": 2, "sliceName": "PRIVATE-CHART-NAME"}},
        }})
    state = {"filters": [{"column": "product", "values": ["B"]},
                          {"column": "invoice_month", "values": ["2026-02-01"]}],
             "chart_selection": None, "active_tabs": ["TAB-profit"], "revision": 2}
    def record(identifier, product, profit):
        return {"id": identifier, "owner": {"session_id": "session", "workspace_id": "ws_alpha",
            "dashboard_id": 2, "source_id": "source", "dataset_id": str(dashboard.dataset_id)},
            "origin": {"kind": "chart", "chart_id": 2, "contract": "cost_profit"},
            "scope": {"metrics": metric_specs(["매출총이익 (KRW)", "마진율"]), "dimensions": ["product"],
                "period_scope": "selected_month", "policy_version": "w1-v1", "filters": [
                    {"column": "product", "values": [product], "operator": "IN"},
                    {"column": "invoice_month", "values": ["2026-02-01"], "operator": "IN"}]},
            "result": {"rows": [{"product": product, "gross_profit": profit, "margin_ratio": "0.4"}]},
            "provenance": {"queried_at": datetime.now(timezone.utc).isoformat(), "raw_sql": "PRIVATE-SQL"},
            "eligibility": {"within_ttl": True}}
    a, b = record("a", "A", "6400"), record("b", "B", "6300")
    supplemental_metric_checks(dashboard, state, a)
    # Link relevance follows the current scope, independently of freshness or parent eligibility.
    mini_dashboard = replace(dashboard, kind="mini_erp")
    mini_state = {"filters": [], "chart_selection": {"values": ["Busan"]},
                  "active_tabs": ["TAB-category"], "revision": 2}
    def mini_record(identifier, region, *, fresh=True, contract="mini_category"):
        item = deepcopy(a)
        item.update(id=identifier, origin={"kind": "chart", "chart_id": 2, "contract": contract},
                    eligibility={"within_ttl": fresh})
        item["scope"].update(metrics=metric_specs(["sum_revenue"]), dimensions=["category"], result_limit=100,
            period_scope="all_fixture_dates", policy_version="mini_erp_v1",
            filters=[{"column": "region", "operator": "IN", "values": [region]}] if region else [])
        item["result"] = {"rows": [{"category": "Software", "category_revenue": "500"}]}
        return item
    current = mini_record("busan", "Busan")
    old_current = mini_record("old-busan", "Busan", fresh=False)
    old_current["provenance"]["queried_at"] = "2020-01-01T00:00:00+00:00"
    mini_records = [mini_record("seoul", "Seoul"), current, mini_record("all", None),
                    old_current, {**deepcopy(current), "id": "tied-busan"},
                    mini_record("unregistered", "Busan", contract="unknown")]
    mini_recent = [{"turn_id": "past-" + item["id"], "status": "resolved", "selected": [item["id"]],
        "selected_hashes": {item["id"]: record_hash(item)},
        "intent": {"metric": "category_revenue", "operation": "rank", "scope": "current"}}
        for item in (old_current, mini_records[0])]
    with patch("context_resolver.uuid4", return_value="fixed-link-salt"):
        linked = prepare_context(mini_records, mini_recent, mini_state, mini_dashboard, "여기는?")
        other = prepare_context(mini_records, mini_recent, mini_state, mini_dashboard, "이전 것은?")
        cleared = prepare_context(mini_records, mini_recent, {**mini_state, "chart_selection": None}, mini_dashboard, "여기는?")
        conflict = prepare_context(mini_records, mini_recent, {**mini_state,
            "filters": [{"column": "region", "values": ["Seoul"]}]}, mini_dashboard, "여기는?")
    linked_by_id = {linked["mapping"][item["ref"]]["id"]: item for item in linked["public"]["candidates"]}
    assert {name for name, item in linked_by_id.items() if item["linked"]} == {"busan", "old-busan", "tied-busan"}
    assert set(linked_by_id) == {item["id"] for item in mini_records}
    assert linked_by_id["old-busan"]["availability"] == "history" and old_current["eligibility"]["within_ttl"] is False
    linked_public = decoded_public(payload(linked, "twinbi-local"))
    assert linked_public["current_candidate_refs"] == [c["ref"] for c in linked_public["candidates"]
        if linked["mapping"][c["ref"]]["id"] in {"busan", "tied-busan", "unregistered"}]
    assert all(not item["linked"] for context_ in (cleared, conflict) for item in context_["public"]["candidates"])
    assert {key: value for key, value in linked["public"].items() if key != "question"} == {
        key: value for key, value in other["public"].items() if key != "question"}
    legacy_linked = deepcopy(linked)
    for item in legacy_linked["public"]["candidates"]:
        item["linked"] = linked["mapping"][item["ref"]]["origin"]["contract"] == "mini_category"
    assert completion_body(payload(linked, "twinbi-local", state_on=False)) == completion_body(
        payload(legacy_linked, "twinbi-local", state_on=False))
    seoul_ref = next(ref for ref, item in linked["mapping"].items() if item["id"] == "seoul")
    past_proposal = {"status": "resolved", "metric": "category_revenue", "operation": "rank",
                     "scope": "previous", "candidate_refs": [seoul_ref]}
    parsed_past, _, parent_past, selected_past, status_past = validate_proposal(json.dumps(past_proposal), linked, mini_state)
    assert parsed_past == past_proposal and parent_past == "past-seoul" and selected_past == ["seoul"] and status_past == "resolved"
    previous = {"turn_id": "old-a", "selected": ["a"], "status": "resolved",
        "selected_hashes": {"a": record_hash(a)},
        "message": "PRIVATE-PAST-USER-TEXT", "assistant_message": "PRIVATE-ANSWER-6400",
        "intent": {"metric": "margin_ratio", "operation": "value", "scope": "current"}}
    # Fixed test aliases cannot randomly contain a forbidden result-number substring.
    with patch("context_resolver.uuid4", return_value="fixed-transport-salt"):
        context = prepare_context([a, b], [previous], state, dashboard, "아까 A와 비교하면? DATA API")
    metric_meaning_checks(context)
    body = payload(context, "twinbi-local")
    public = decoded_public(body)
    raw = json.dumps(body, ensure_ascii=False)
    for denied in ["6400", "6300", "0.4", "PRIVATE-", "2026-02-01", '"product"', '"A"', '"B"']:
        assert denied not in raw, denied
    assert "DATA API" in public["question"] and " A와" not in public["question"]
    assert list(public)[-1] == "question"
    outer_wire = json.dumps(body, sort_keys=True)
    assert list(json.loads(json.loads(outer_wire)["messages"][1]["content"]))[-1] == "question"
    assert len(public["candidates"]) == 2 and len(public["recent"]) == 1
    assert public["recent"][0]["intent"] == {"metric": "margin_ratio", "operation": "value"}
    assert public["latest_allowed_intent"] == public["recent"][-1]["intent"]
    assert public["latest_distinct_history_scope_ref"] == public["recent"][-1]["scope_ref"]
    assert previous["intent"]["scope"] == "current" and public["recent"][0]["scope_ref"]
    branches = body["json_schema"]["oneOf"]
    assert "properties" not in body["json_schema"] and len(branches) == 2
    for branch in branches:
        assert branch["required"] == list(branch["properties"]) == ["status", "plan_ref"] and not branch["additionalProperties"]
    assert branches[0]["properties"]["status"] == {"const": "resolved"}
    codec_checks(context, state)
    period_support_checks(context)
    distinct_encoding_checks(context)
    current_candidate_checks(context)
    target_meaning_checks(context, state)
    admissibility_checks(context, state, dashboard)
    connection = MagicMock()
    connection.__enter__.return_value = connection
    for contract, raw_field, raw in [("d3-source-selection-v1", "model_decision", {"status": "resolved", "metric": "margin_ratio"}),
                                     ("d3-source-selection-v2", "model_decision", {"status": "resolved", "metric": "margin_ratio"}),
                                     ("d3-factored-plan-v1", "model_plan_selection", {"status": "resolved", "plan_ref": "old-tag/i3.0/c0"}),
                                     ("d3-semantic-plan-v1", "model_plan_selection", {"status": "resolved", "plan_ref": "old-tag/margin_ratio.value/c0"}),
                                     ("d3-admissible-plan-v1", "model_plan_selection", {"status": "resolved", "plan_ref": "old-tag/margin_ratio.value/c0"}),
                                     ("d3-direct-ref-plan-v1", "model_plan_selection", {"status": "resolved", "plan_ref": "old-tag/margin_ratio.value/compare:c0000000000.c0000000001"}),
                                     (MODEL_OUTPUT_CONTRACT, "model_plan_selection", {"status": "resolved", "plan_ref": "new-tag/margin_ratio.value/current:c0000000000"})]:
        stored = {"turn_id": "stored", "status": "resolved", "selected": ["a"], "selected_hashes": {"a": record_hash(a)},
                  "resolver": {"model_output_contract": contract, raw_field: raw}}
        unchanged = deepcopy(stored)
        connection.execute.return_value.fetchall.return_value = [("stored", stored)]
        with patch("evidence_retrieval.bounded_connect", return_value=lambda: connection), patch(
                "evidence_retrieval.aer.read", return_value={"records": [a]}):
            assert read_history(None, dashboard, state, ["stored"]) == {"stored": unchanged}
        assert stored == unchanged
        with patch("evidence_retrieval.bounded_connect", return_value=lambda: connection), patch(
                "evidence_retrieval.aer.read", side_effect=SourceRejected("evidence_binding_changed")):
            try:
                read_history(None, dashboard, state, ["stored"])
            except SourceRejected as error:
                assert error.reason == "evidence_binding_changed"
            else:
                raise AssertionError("legacy/new stored selection bypassed current permission check")
    request = {"message": "unchanged", "idempotency_key": "same-key"}
    expected_hash = digest({"route": PROTOCOL, "message": request["message"]})
    connection.reset_mock()
    connection.execute.return_value.fetchone.return_value = ("legacy-turn", expected_hash)
    assert reserve(connection, dashboard, state, request) == ("legacy-turn", False, expected_hash)
    assert connection.execute.call_count == 2  # Lock and lookup only; no new reservation/model call.
    assert body["max_tokens"] == 512 and body["reasoning_budget_tokens"] == 64
    assert body["max_tokens"] - body["reasoning_budget_tokens"] == 448  # Nominal remainder, not a JSON completion guarantee.
    assert body["chat_template_kwargs"] == {"enable_thinking": True} and body["reasoning_effort"] == "low"
    transport_checks(context, state, dashboard)
    assert branches[-1]["properties"]["status"]["enum"] == ["ambiguous", "needs_evidence", "unsupported"]
    other_question = deepcopy(context)
    other_question["public"]["question"] = "이전과 비교하거나 현재 값을 보여줘"
    assert payload(other_question, "twinbi-local")["json_schema"] == body["json_schema"]
    masked = payload(context, "twinbi-local", state_on=False)
    hidden = decoded_public(masked)
    assert "current_scope_refs" not in hidden
    assert "current_candidate_refs" not in hidden
    assert "latest_distinct_history_scope_ref" not in hidden
    assert hidden["latest_allowed_intent"] == public["latest_allowed_intent"]
    masked_wire = json.dumps(masked, sort_keys=True)
    assert "latest_distinct_history_scope_ref" not in json.loads(masked_wire)["messages"][1]["content"]
    assert all(not set(candidate) & {"active_tab", "availability", "linked"} for candidate in hidden["candidates"])
    assert [c["ref"] for c in hidden["candidates"]] == [c["ref"] for c in public["candidates"]]
    assert list(hidden)[-1] == "question" and hidden["recent"] == public["recent"]
    ref_a, ref_b = [next(ref for ref, item in context["mapping"].items() if item["id"] == name) for name in ("a", "b")]
    candidate_b = next(c for c in public["candidates"] if c["ref"] == ref_b)
    parent = next(iter(context["parents"]))
    proposal = {"status": "resolved", "metric": "margin_ratio", "operation": "value", "scope": "compare",
        "candidate_refs": [ref_b, ref_a]}
    parsed, binding, turn, selected, decision = validate_proposal(json.dumps(proposal), context, state)
    assert turn == "old-a" and selected == ["b", "a"] and decision == "resolved"
    assert parsed == proposal and [r["evidence_id"] for r in binding["records"]] == ["b", "a"]
    assert binding["records"][0]["unit"] == "ratio" and binding["records"][0]["period"] == "selected_month"
    assert binding["records"][0]["scope_ref"] == candidate_b["scope_ref"]
    assert binding["parent_resolution"]["selected_parent_ref"] == parent and len(binding["parent_resolution"]["eligible"]) == 1
    newest_parent = {**previous, "turn_id": "new-a", "intent": {"metric": "gross_profit", "operation": "table", "scope": "current"}}
    duplicate_context = prepare_context([a, b], [newest_parent, previous], state, dashboard, "같은 원본 비교")
    duplicate_refs = {r["id"]: ref for ref, r in duplicate_context["mapping"].items()}
    duplicate_proposal = {**proposal, "candidate_refs": [duplicate_refs["b"], duplicate_refs["a"]]}
    duplicate_raw, duplicate_binding, duplicate_turn, _, _ = validate_proposal(json.dumps(duplicate_proposal), duplicate_context, state)
    assert duplicate_raw == duplicate_proposal and duplicate_turn == "new-a"  # Parent intent is not copied.
    assert [t["turn_id"] for t in duplicate_binding["parent_resolution"]["eligible"]] == ["old-a", "new-a"]
    no_parent = deepcopy(context)
    no_parent["parents"], no_parent["history_hashes"], no_parent["public"]["recent"] = {}, {}, []
    no_parent_raw, _, no_parent_turn, no_parent_selected, no_parent_status = validate_proposal(json.dumps(proposal), no_parent, state)
    assert no_parent_raw == proposal and no_parent_turn is None and no_parent_selected == ["b", "a"] and no_parent_status == "ambiguous"
    resolver_history = {"history_hashes": context["history_hashes"]}
    with patch("evidence_retrieval.history", return_value={"old-a": previous}):
        verify_resolver_history(None, dashboard, state, resolver_history)
    for key in ["intent", "selected_hashes", "ownership"]:
        changed = deepcopy(previous)
        if key != "ownership":
            changed[key] = {**changed[key], "operation": "table"} if key == "intent" else {"a": "changed"}
        with patch("evidence_retrieval.history", return_value={} if key == "ownership" else {"old-a": changed}):
            try:
                verify_resolver_history(None, dashboard, state, resolver_history)
            except SourceRejected as error:
                assert error.reason == "resolver_history_changed"
            else:
                raise AssertionError("mutated or unowned frozen history accepted")
    with patch("evidence_retrieval.history", side_effect=SourceRejected("evidence_binding_changed")):
        try:
            verify_resolver_history(None, dashboard, state, resolver_history)
        except SourceRejected as error:
            assert error.reason == "evidence_binding_changed"
        else:
            raise AssertionError("revoked frozen history accepted")
    unresolved = {"status": "ambiguous", "metric": "", "operation": "value", "scope": "current", "candidate_refs": []}
    parsed_empty, _, _, selected_empty, status_empty = validate_proposal(json.dumps(unresolved), context, state)
    empty_intent = {key: parsed_empty[key] for key in ("metric", "operation", "scope")}
    assert empty_intent["metric"] == "" and selected_empty == [] and status_empty == "ambiguous"
    assert retrieve([a, b], dashboard, state, empty_intent)["selected"] == []
    for status in ("ambiguous", "needs_evidence", "unsupported"):
        raw_padding = {**unresolved, "status": status}
        parsed_padding, _, parent_padding, selected_padding, decision_padding = validate_proposal(json.dumps(raw_padding), context, state)
        assert parsed_padding == raw_padding and parent_padding is None and selected_padding == [] and decision_padding == status
    wrong_metric = {**proposal, "metric": "gross_profit"}
    for question, reason in [("단위원가는 원/개로 보여줘", "resolver_explicit_metric_conflict"),
        ("마진율은?", "resolver_explicit_metric_conflict"), ("매출과 이익은?", "resolver_multiple_explicit_metrics"),
        ("이익 말고", "resolver_negated_metric_ambiguous"), ("이익률은?", None),
        ("원/개로 보여줘", "resolver_explicit_unit_conflict"), ("매출총이익은?", None)]:
        assert explicit_meaning_conflict(question, wrong_metric, [], "KRW") == reason
    assert explicit_meaning_conflict("같은 지표로", wrong_metric, [previous], "KRW") == "resolver_inherited_metric_conflict"
    for question, metric in [("분류별 매출은?", "category_revenue"), ("분류별매출은?", "category_revenue"),
                             ("매출은?", "category_revenue"), ("이익은?", "category_profit")]:
        assert explicit_meaning_conflict(question, {**proposal, "metric": metric}, [], "KRW") is None
    named_profit = record("named-profit", "이익", "999999")
    named_context = prepare_context([named_profit], [], state, dashboard, "상품 이익의 매출은?")
    assert explicit_meaning_conflict(named_context["public"]["question"], {**proposal, "metric": "revenue"}, [], "KRW") is None
    # Same-scope superseded queries are not choices unless a recent parent actually cites one.
    old_b, new_a = deepcopy(b), deepcopy(a)
    old_b["id"], old_b["provenance"]["queried_at"] = "b-superseded", "2000-01-01T00:00:00+00:00"
    new_a["id"], new_a["provenance"]["queried_at"] = "a-refreshed", "2099-01-01T00:00:00+00:00"
    refreshed = prepare_context([old_b, b, a, new_a], [previous], state, dashboard, "같은 지표로")
    assert {r["id"] for r in refreshed["mapping"].values()} == {"a", "b", "a-refreshed"}
    by_record = {refreshed["mapping"][c["ref"]]["id"]: c for c in refreshed["public"]["candidates"]}
    assert by_record["b"]["availability"] == "current" and by_record["a"]["availability"] == "history"
    assert len(refreshed["parents"]) == 1 and by_record["a"]["scope_ref"] != by_record["b"]["scope_ref"]
    historical_b = prepare_context([old_b, b, a], [{**previous, "selected": [old_b["id"]]}], state, dashboard, "아까 것은?")
    old_ref = next(ref for ref, r in historical_b["mapping"].items() if r["id"] == old_b["id"])
    assert next(c for c in historical_b["public"]["candidates"] if c["ref"] == old_ref)["availability"] == "history"
    # Different results at the same original query time remain visible for D2 ambiguity checks.
    tied_b = deepcopy(b)
    tied_b["id"], tied_b["result"]["rows"][0]["gross_profit"] = "b-tied", "6401"
    tied = prepare_context([b, tied_b, a], [previous], state, dashboard, "이 상품의 이익은?")
    assert {r["id"] for r in tied["mapping"].values()} == {"a", "b", "b-tied"}
    assert sum(c["availability"] == "current" for c in tied["public"]["candidates"]) == 2
    assert retrieve([b, tied_b, a], dashboard, state, {"metric": "gross_profit", "operation": "value", "scope": "current"})["status"] == "ambiguous"
    for i, candidate in enumerate(tied["public"]["candidates"]):
        if candidate["availability"] == "current":
            assert re.fullmatch(native_pattern(tied), f"{catalog_ref(tied)}/gross_profit.value/current:{candidate['ref']}")
    envelope = {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": json.dumps(proposal)}}]}
    assert model_content(envelope) == json.dumps(proposal)
    for refusal in (None, ""):
        allowed = deepcopy(envelope)
        allowed["error"] = None
        allowed["choices"][0]["message"].update(refusal=refusal, tool_calls=[], function_call={})
        assert model_content(allowed) == json.dumps(proposal)
    invalid_envelopes = [
        {"choices": envelope["choices"] * 2},
        {"choices": []},
    ]
    for key, values, target in [
        ("finish_reason", ("length", "content_filter", "tool_calls", None, ""), "choice"),
        ("role", ("user", "system", "tool", None, ""), "message"),
        ("refusal", ("refused", {}, [], False), "message"),
        ("error", ({"message": "provider error"}, {}, [], "", False), "response"),
        ("tool_calls", ([{"id": "unapproved-tool"}],), "message"),
        ("function_call", ({"name": "unapproved-tool"},), "message"),
    ]:
        for value in values:
            altered = deepcopy(envelope)
            holder = altered if target == "response" else altered["choices"][0] if target == "choice" else altered["choices"][0]["message"]
            holder[key] = value
            invalid_envelopes.append(altered)
    for target, key in [("choice", "finish_reason"), ("message", "role")]:
        altered = deepcopy(envelope)
        holder = altered["choices"][0] if target == "choice" else altered["choices"][0]["message"]
        holder.pop(key)
        invalid_envelopes.append(altered)
    for altered in invalid_envelopes:
        try:
            model_content(altered)
        except AgentUnavailable as error:
            assert error.reason == "resolver_response_invalid"
        else:
            raise AssertionError("incomplete, refused, erroneous, tool-bearing or multi-choice envelope admitted")
        connection = MagicMock()
        connection.__enter__.return_value = connection
        pending = {"status": "resolving", "selected": [], "selected_hashes": {}, "cards": [], "claims": []}
        with patch("context_resolver.load_context", return_value=context), patch("context_resolver.settings", return_value={
                "model": "twinbi-local", "base_url": "http://localhost/v1", "timeout": 20}), patch(
                "context_resolver.bounded_completion", return_value=altered), patch(
                "context_resolver.bounded_connect", return_value=lambda: connection), patch(
                "context_resolver.retrieval.owned", return_value=pending), patch("context_resolver.retrieval.create") as create:
            failed = anyio.run(resolve, None, dashboard, state, {"message": "같은 지표로"}, "unused", "unused")
        assert failed["status"] == "failed" and failed["reason"] == "resolver_response_invalid"
        assert all(failed[key] == [] for key in ("selected", "cards", "claims")) and failed["selected_hashes"] == {}
        assert failed["resolver"]["model_called"] and not failed["resolver"]["model_selection_accepted"]
        create.assert_not_called()
        assert connection.execute.call_count == 2
        assert json.loads(connection.execute.call_args_list[0].args[1][0]) == failed
    def rejected(value):
        try:
            validate_proposal(value, context, state)
        except (ValueError, TypeError, KeyError):
            return
        raise AssertionError("invalid resolver tuple admitted")
    for key, value in [("unit", "USD"), ("period", "all_closed_months"), ("scope_ref", "invented"),
                       ("parent_ref", "unowned"), ("candidate_refs", [ref_a, ref_b]),
                       ("candidate_refs", ["tool-read-everything", ref_a]), ("tool", "execute")]:
        rejected(json.dumps({**proposal, key: value}))
    rejected(json.dumps(proposal)[:-1] + ',"metric":"margin_ratio"}')
    rejected(json.dumps({key: value for key, value in proposal.items() if key != "candidate_refs"}))
    rejected('null')
    rejected('[]')
    rejected(json.dumps({**proposal, "metric": "unit_cost"}))
    rejected(json.dumps({**proposal, "candidate_refs": [ref_b, ref_b]}))
    rejected(json.dumps({**proposal, "scope": "current", "candidate_refs": [ref_a]}))
    for key, value in [("period_scope", "all_closed_months"), ("dimensions", []), ("policy_version", "wrong")]:
        changed = deepcopy(context)
        changed["mapping"][ref_b]["scope"][key] = value
        try:
            validate_proposal(json.dumps(proposal), changed, state)
        except ValueError:
            pass
        else:
            raise AssertionError("incompatible source period/grain/policy accepted")
    changed_unit = deepcopy(context)
    changed_unit["mapping"][ref_b]["scope"]["metrics"][1]["unit"] = "KRW"
    try:
        validate_proposal(json.dumps(proposal), changed_unit, state)
    except ValueError:
        pass
    else:
        raise AssertionError("incompatible source metric unit accepted")
    expired = deepcopy(context)
    next(c for c in expired["public"]["candidates"] if c["ref"] == ref_b)["availability"] = "refresh_required"
    parsed, _, _, _, decision = validate_proposal(json.dumps(proposal), expired, state)
    assert parsed["status"] == "resolved" and decision == "needs_evidence"  # Pure model vs server result remain separate.
    multi = {**previous, "selected": ["a", "b"]}
    short = prepare_context([a, b], [multi], state, dashboard, "이전 것은?")
    assert short["public"]["recent"] == [] and short["parents"] == {}
    assert len(payload(short, "twinbi-local")["json_schema"]["oneOf"]) == 2  # No empty parent enum/fictional parents.
    empty = prepare_context([], [], state, dashboard, "아까 것은?")
    assert len(payload(empty, "twinbi-local")["json_schema"]["oneOf"]) == 1
    # Only the three fixed recent turns are projected, never an older fourth anchor.
    context3 = prepare_context([a, b], [multi, multi, multi, previous], state, dashboard, "이전 것은?")
    assert context3["parents"] == {}
    blocked = [{**previous, "turn_id": status, "status": status, "selected": []}
               for status in ("ambiguous", "needs_evidence", "failed")]
    assert prepare_context([a, b], blocked + [previous], state, dashboard, "이전 것은?")["parents"] == {}
    latest = {**previous, "turn_id": "latest", "intent": {"metric": "margin_ratio", "operation": "rank", "scope": "current"}}
    earlier = {**previous, "turn_id": "earlier", "intent": {"metric": "gross_profit", "operation": "table", "scope": "previous"}}
    inputs = [latest, multi, earlier, {**previous, "turn_id": "outside-three"}]
    unchanged = deepcopy(inputs)
    ordered = prepare_context([a, b], inputs, state, dashboard, "같은 지표로")
    history = ordered["public"]["recent"]
    assert inputs == unchanged and [ordered["parents"][t["ref"]]["turn_id"] for t in history] == ["earlier", "latest"]
    assert [t["intent"]["operation"] for t in history] == ["table", "rank"] and all("scope" not in t["intent"] for t in history)
    assert explicit_meaning_conflict("같은 지표로", wrong_metric, history, "KRW") == "resolver_inherited_metric_conflict"
    # Summaries describe the fixed history, never preselect an answer or narrow the pool.
    c = record("c-history", "C", "6100")
    recent_three = [{**previous, "turn_id": identifier, "selected": [evidence],
                     "selected_hashes": {evidence: record_hash(source)}}
                    for identifier, evidence, source in [("latest-b", "b", b), ("middle-c", c["id"], c), ("oldest-a", "a", a)]]
    original_records, original_recent = deepcopy([a, b, c]), deepcopy(recent_three)
    with patch("context_resolver.uuid4", return_value="fixed-summary-salt"):
        summaries = [prepare_context([a, b, c], recent_three, state, dashboard, question)
                     for question in ("이전 대상은?", "현재 매출은?")]
        no_history = prepare_context([a, b], [], state, dashboard, "무엇이든")
        no_current = prepare_context([a], [previous], state, dashboard, "무엇이든")
        current_only = prepare_context([b], recent_three[:1], state, dashboard, "무엇이든")
        switched_state = {**state, "filters": [{**item, "values": ["A"]} if item["column"] == "product" else item
                                              for item in state["filters"]]}
        switched = prepare_context([a, b, c], recent_three, switched_state, dashboard, "이전 대상은?")
    first, second = [item["public"] for item in summaries]
    assert payload(summaries[0], "twinbi-local", state_on=False) == payload(switched, "twinbi-local", state_on=False)
    assert "explicit_question_metric_refs" not in first and second["explicit_question_metric_refs"] == ["revenue"]
    assert {key: value for key, value in first.items() if key not in {"question", "explicit_question_metric_refs"}} == {
        key: value for key, value in second.items() if key not in {"question", "explicit_question_metric_refs"}}
    assert [a, b, c] == original_records and recent_three == original_recent
    assert first["latest_allowed_intent"] == first["recent"][-1]["intent"]
    assert first["latest_distinct_history_scope_ref"] == first["recent"][-2]["scope_ref"]
    assert len(first["candidates"]) == 3 and len(first["recent"]) == 3 and list(first)[-1] == "question"
    assert no_history["public"]["latest_allowed_intent"] is None
    for item in (no_history, no_current, current_only):
        assert item["public"]["latest_distinct_history_scope_ref"] is None
    assert no_current["public"]["current_scope_refs"] == [] and no_current["public"]["latest_allowed_intent"]
    older_ref = next(ref for ref, item in summaries[0]["mapping"].items() if item["id"] == "a")
    older_proposal = {**proposal, "scope": "previous", "candidate_refs": [older_ref]}
    older_raw, older_binding, older_turn, older_selected, older_status = validate_proposal(json.dumps(older_proposal), summaries[0], state)
    assert older_raw == older_proposal and older_selected == ["a"] and older_turn == "oldest-a" and older_status == "resolved"
    assert older_binding["records"][0]["scope_ref"] != first["latest_distinct_history_scope_ref"]
    hostile = record("c", "PRIVATE-ENTITY", "999999")
    hostile["scope"]["metrics"][0]["label"] = "PRIVATE-INJECTED-CHART-LABEL"
    safe = payload(prepare_context([hostile], [], state, dashboard, "이것은?"), "twinbi-local")
    assert "PRIVATE-" not in json.dumps(safe)
    huge = deepcopy(context)
    huge["public"]["question"] = "x" * 32768
    try:
        payload(huge, "twinbi-local")
    except AgentUnavailable as error:
        assert error.reason == "resolver_context_too_large"
    else:
        raise AssertionError("oversized context accepted")
    null_cards = [{"evidence_id": name, "role": "test", "provenance": "차트 결과",
        "metric": {"label": "마진율", "unit": "ratio"},
        "values": [{"dimensions": {}, "value": value, "path": "rows.0.margin_ratio"}]}
        for name, value in [("a", None), ("b", "0.4")]]
    assert claims_for(null_cards, {"scope": "compare"}) == []
    for metadata in [{"decision": "resolved", "model_decision": {"status": "resolved"}},
                     {"decision": "resolved", "model_output_contract": "d3-source-selection-v1", "model_decision": {"status": "resolved"}},
                     {"decision": "resolved", "model_output_contract": "d3-source-selection-v2", "model_decision": {"status": "resolved"}},
                     {"decision": "resolved", "model_output_contract": "d3-factored-plan-v1",
                      "model_plan_selection": {"status": "resolved", "plan_ref": "old-tag/i0.0/c0"},
                      "catalog_decision": {"status": "resolved"}},
                     {"decision": "resolved", "model_output_contract": "d3-semantic-plan-v1",
                      "model_plan_selection": {"status": "resolved", "plan_ref": "old-tag/revenue.value/c0"},
                      "catalog_decision": {"status": "resolved"}},
                     {"decision": "resolved", "model_output_contract": "d3-admissible-plan-v1",
                      "model_plan_selection": {"status": "resolved", "plan_ref": "old-tag/revenue.value/c0"},
                      "catalog_decision": {"status": "resolved"}},
                     {"decision": "resolved", "model_output_contract": "d3-direct-ref-plan-v1",
                      "model_plan_selection": {"status": "resolved", "plan_ref": "old-tag/revenue.value/compare:c0000000000.c0000000001"},
                      "catalog_decision": {"status": "resolved"}},
                     {"decision": "resolved", "model_output_contract": MODEL_OUTPUT_CONTRACT,
                      "model_plan_selection": {"status": "resolved", "plan_ref": "new-tag/revenue.value/current:c0000000000"},
                      "catalog_decision": {"status": "resolved"}}]:
        original_metadata = deepcopy(metadata)
        for status in ("resolved", "needs_evidence", "ambiguous", "unsupported", "failed"):
            normalized = {"status": status, "selected": ["a", "b"], "selected_hashes": {"a": "hash"},
                "cards": deepcopy(null_cards), "claims": [], "decisions": [{"selected": True}, {"selected": True}], "resolver": metadata}
            normalize_resolver_result(normalized)
            assert metadata["model_selection_accepted"] == (status == "resolved") and metadata["final_status"] == status
            assert {key: metadata[key] for key in original_metadata} == original_metadata
            if status != "resolved":
                assert all(normalized[key] == [] for key in ("selected", "cards", "claims"))
                assert normalized["selected_hashes"] == {} and not any(d["selected"] for d in normalized["decisions"])
    print("D3 pure: direct refs/public-metric domain/accepted subset/forced statistics/strict source refs/unchanged guard/all legacy history/transport/envelope/window/TTL/JSON/size passed")


def history_window_checks():
    """Run the actual window SQL against transaction-local PostgreSQL tables; no product rows/model calls."""
    from types import SimpleNamespace
    from uuid import uuid4
    from app import connect
    dashboard = SimpleNamespace(session_id=str(uuid4()), dashboard_id=2)
    ids = [str(uuid4()) for _ in range(6)]
    with connect() as connection:
        connection.execute("CREATE TEMP TABLE chat_turns(turn_id uuid,session_id uuid,superset_dashboard_id bigint,created_at timestamptz) ON COMMIT DROP")
        connection.execute("CREATE TEMP TABLE chat_evidence_turns(turn_id uuid,evidence_json jsonb) ON COMMIT DROP")
        for index, status in enumerate(("resolved", "ambiguous", "needs_evidence", "unsupported", "failed", "resolving")):
            connection.execute("INSERT INTO chat_turns VALUES(%s,%s,%s,%s)",
                (ids[index], dashboard.session_id, dashboard.dashboard_id, datetime(2000, 1, index + 1, tzinfo=timezone.utc)))
            connection.execute("INSERT INTO chat_evidence_turns VALUES(%s,%s::jsonb)", (ids[index], json.dumps({"status": status})))
        assert recent_completed_turn_ids(connection, dashboard) == [ids[4], ids[3], ids[2]]
        connection.execute("DELETE FROM chat_evidence_turns WHERE turn_id=%s", (ids[4],))
        assert recent_completed_turn_ids(connection, dashboard) == [ids[3], ids[2], ids[1]]
    print("D3 DB window: nonresolved completions occupy latest three; pending excluded; fourth resolved not recovered")


def public_checks():
    from uuid import uuid4
    from decimal import Decimal
    from app import connect
    from validate_m2_2 import client, request, require
    from validate_m3_4 import relay_request
    history_window_checks()
    alpha, other = client("user_alpha", "ws_alpha"), client("user_alpha", "ws_alpha")
    _, session = request(alpha, "GET", "/api/session")
    _, csrf = request(alpha, "GET", "/api/v1/security/csrf_token/")
    dashboard = next(d["superset_dashboard_id"] for d in session["dashboards"] if d["kind"] == "cost")
    base = f"/api/workspaces/ws_alpha/sessions/{session['session_id']}/dashboards/{dashboard}"
    with connect() as connection:
        binding = connection.execute("SELECT binding_json FROM workspace_dashboards WHERE superset_dashboard_id=%s", (dashboard,)).fetchone()[0]
        before = [connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                  for table in ("mcp_function_runs", "cost_runs", "workflow_graph_runs")]
    # Two actual scopes reach the model; no single gold candidate is preselected.
    for product in ["B", "A"]:
        mask = {f"NATIVE_FILTER-cost-{key}": {"id": f"NATIVE_FILTER-cost-{key}",
            "extraFormData": {"filters": [{"col": column, "op": "IN", "val": values}]},
            "filterState": {"value": values}} for key, column, values in [
                ("product", "product", [product]), ("month", "invoice_month", ["2026-02-01"]) ]}
        require(relay_request(alpha, "POST", f"/api/v1/dashboard/{dashboard}/filter_state?tab_id=d3",
            {"value": json.dumps(mask)}, csrf["result"])[0] == 201, "D3 filter setup")
        for chart_id, definition in binding["charts"].items():
            if definition["params"]["viz_type"] != "table" or definition["params"]["groupby"] != ["product"]:
                continue
            query = deepcopy(definition["query_context"])
            filters = [{"col": "product", "op": "IN", "val": [product]}, {"col": "invoice_month", "op": "IN", "val": ["2026-02-01"]}]
            query["force"] = True
            query["queries"][0]["filters"] = filters
            query["form_data"] = {**definition["params"], "slice_id": int(chart_id), "dashboardId": dashboard, "extra_form_data": {"filters": filters}}
            require(relay_request(alpha, "POST", f"/api/v1/chart/data?dashboard_id={dashboard}", query, csrf["result"])[0] == 200, "D3 chart setup")
    body = {"message": "이 상품의 이익은?", "idempotency_key": str(uuid4())}
    status, turn = request(alpha, "POST", base + "/chat/context-turns", body)
    require(status == 200 and turn["status"] == "resolved", f"D3 live model failed: {status} {turn.get('reason')}")
    require(turn["resolver"]["model_selection_accepted"] and not turn["resolver"]["fallback_used"], "D3 server fallback counted as model success")
    require(Decimal(turn["cards"][0]["values"][0]["value"]) == Decimal("6400"), "D3 public literal/scope")
    outbound = turn["resolver"]["outbound_payload"]
    # Exact bytes/hash are checked at transport capture above; JSONB does not retain key order.
    require(len(json.loads(outbound["messages"][1]["content"])["candidates"]) >= 2, "D3 gold-only model context")
    require(request(alpha, "POST", base + "/chat/context-turns", body) == (200, turn), "D3 idempotent model rerun")
    require(request(other, "GET", base + "/chat/evidence-turns/" + turn["turn_id"])[0] == 404, "D3 owner leak")
    require(request(alpha, "POST", base + "/chat/context-turns", {**body, "idempotency_key": str(uuid4()), "intent": "profit"})[0] == 422, "D3 client intent injection")
    with connect() as connection:
        after = [connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                 for table in ("mcp_function_runs", "cost_runs", "workflow_graph_runs")]
    require(after == before, "D3 started a business query/workflow")
    print("D3 public: actual model selection, metadata-only outbound, owned immutable turn, no business/MCP passed")


if __name__ == "__main__":
    import sys
    pure_checks()
    if "--history-window" in sys.argv:
        history_window_checks()
    elif "--pure" not in sys.argv:
        public_checks()
