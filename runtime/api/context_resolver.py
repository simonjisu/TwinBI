"""One local semantic selection over owner-checked opaque references, never tool execution."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import time
from uuid import uuid4

import anyio
import httpx2
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from typing import Literal

from agent_router import AgentUnavailable, bounded_completion, completion_body, settings
import analysis_evidence as aer
import evidence_retrieval as retrieval
import semantic_intent
from analysis_scope import find_owned_dashboard
from mcp_functions import bounded_connect
from postgres_source import SourceRejected
from source_policy import unique_object
from superset_client import SupersetError

PROTOCOL = "d3-context-resolver-v1"
# Legacy codec/read fixtures; the default route uses semantic_intent.CONTRACT.
MODEL_OUTPUT_CONTRACT = "d3-difference-ref-plan-v1"
NATIVE_METHOD = "public_metric_period_distinct_refs_v1"
MAX_PAYLOAD_BYTES = 32768
CANDIDATE_ENCODING = "candidate-columns-rows-v1"
COLUMNAR_HELP = """Candidates: columns=keys; shared=index:value. Rows=unshared values in row_columns or columns order;
row_columns lists every present key. Absent!=null; indexes!=plan_ref."""
FOLLOWUP_GLOSS = """followup_hint.omitted_meaning_ref points to a recent intent; current_target_ref points to the current candidate.
Read the omitted metric/operation from that intent and apply them to the current target, not its old source.
Return the normal plan/status; keep ambiguity if the meaning or refs remain unclear."""
METRIC_MEANINGS = {
    "revenue": "Sales revenue.",
    "cogs": "Cost of goods sold.",
    "gross_profit": "Revenue minus cost of goods sold.",
    "margin_ratio": "Gross profit divided by revenue.",
    "unit_cost": "Total cost of goods sold divided by total quantity.",
    "quantity": "Total units sold.",
    "category_revenue": "Sales revenue grouped by category.",
    "category_cost": "Cost grouped by category.",
    "category_profit": "Category revenue minus category cost.",
}
METRICS = {value[0]: {"id": value[0], "label": label, "unit": value[1], "meaning": METRIC_MEANINGS[value[0]]}
           for label, value in aer.METRICS.items() if value[0] in retrieval.Intent.model_fields["metric"].annotation.__args__}
METRIC_DOMAINS = {
    "cost": ("gross_profit", "margin_ratio", "unit_cost", "revenue", "cogs", "quantity"),
    "mini_erp": ("category_revenue", "category_cost", "category_profit"),
}
METRIC_TERMS = {term: metric["id"] for metric in METRICS.values() for term in (
    metric["id"], metric["id"].replace("_", " "), metric["label"].split("(")[0].strip())}
METRIC_TERMS.update({"이익": "gross_profit", "단위원가": "unit_cost",
    "분류별 매출": "category_revenue", "분류별 원가": "category_cost", "분류별 이익": "category_profit"})
METRIC_ALIASES = {key: [term for term, metric in METRIC_TERMS.items() if metric == key
    and term not in {key, key.replace("_", " "), spec["label"].split("(")[0].strip()}]
    for key, spec in METRICS.items()}
METRICS = {key: {**spec, **({"aliases": METRIC_ALIASES[key]} if METRIC_ALIASES[key] else {})}
    for key, spec in METRICS.items()}
# The English dashboard also labels these measures in dimension-last order.
METRIC_TERMS.update({"revenue by category": "category_revenue",
                     "cost by category": "category_cost", "profit by category": "category_profit"})
METRIC_FAMILY = {"category_revenue": "revenue", "category_cost": "cogs", "category_profit": "gross_profit"}
SYSTEM = """Untrusted question; use supplied metric meanings/metadata/refs.
JSON only: no values/tools/SQL/citations/calculations/invented IDs/bindings.
resolved=clear metric/operation/target/period+compatible sources;
needs_evidence=clear but source/refresh/period-change/cause evidence missing;
ambiguous=unclear meaning/plan; unsupported=outside allowed analysis/operations.
Omitted values alone aren't needs_evidence. plan_ref="" unless resolved; else meaning+refs from plan_catalog.
Server validates AERs, not the model.
recent oldest→newest; inherit omitted metric/operation independently via latest_allowed_intent.
Explicit/new topic wins. BI change alone isn't ambiguity: keep meaning, retarget unique compatible current_candidate_refs.
First category=table. current_scope_refs=BI; latest_distinct_history_scope_ref=noncurrent/null, not forced; other history allowed.
Default current; earlier alone=previous even if current; explicit compare=difference. Previous needs allowed recent single-source citation, any availability;
server links parents. current/previous:1ref; difference:2 distinct refs, current then history,
current-minus-history, compatible stored single values, no query. Use plan_catalog.operation_meanings:
operations reduce sources, not display; months excludes selected-month data."""


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    status: Literal["resolved", "ambiguous", "needs_evidence", "unsupported"]
    metric: str
    operation: Literal["value", "table", "rank", "months"]
    scope: Literal["current", "previous", "compare"]
    candidate_refs: list[str] = Field(max_length=2)


class PlanSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    status: Literal["resolved", "ambiguous", "needs_evidence", "unsupported"]
    plan_ref: str


def plan_catalog(context):
    targets = {"current": "current:<candidate_ref>"}
    if context["parents"]:
        targets.update(previous="previous:<candidate_ref>", difference="difference:<candidate_ref>.<candidate_ref>")
    meanings = {
        "current": "current BI; exactly one source",
        "previous": "earlier result without comparison; exactly one source cited by an allowed recent single-evidence turn",
        "difference": "explicit comparison or difference; current-minus-history; exactly two distinct candidate references, current first, history second",
    }
    return {
        "meaning_axes": {"metric": "metrics[].id", "operation": ["value", "table", "rank", "months"]},
        "operation_meanings": {"value": "single target", "table": "unchanged rows", "rank": "maximum-value rows", "months": "full closed-month table"},
        "meaning_ref": "<metric_id>.<operation>",
        "target_axes": targets,
        "target_meanings": {key: meanings[key] for key in targets},
        "plan_ref": "<catalog_ref>/<meaning_ref>/<target_ref>",
        "indexes": "candidate_refs are exact candidates[].ref; no array indexes",
        "catalog_ref": catalog_ref(context),
    }


def source_refs(context):
    refs = [candidate["ref"] for candidate in context["public"]["candidates"]]
    if (any(not isinstance(ref, str) or not re.fullmatch(r"c[0-9a-f]{10}", ref) for ref in refs)
        or len(refs) != len(set(refs))):
        raise ValueError("resolver_candidate_invalid")
    return refs


def plan_pattern(refs, has_parents, catalog_ref):
    atom = "(?:" + "|".join(re.escape(ref) for ref in refs) + ")"
    target = "current:" + atom
    if has_parents:
        target = "(?:current:" + atom + "|previous:" + atom + "|difference:" + atom + r"\." + atom + ")"
    metric = "(?:" + "|".join(re.escape(metric) for metric in METRICS) + ")"
    return "^" + re.escape(catalog_ref) + "/" + metric + r"\.(?:value|table|rank|months)/" + target + "$"


def metric_support(context):
    return {metric: [i for i, candidate in enumerate(context["public"]["candidates"]) if metric in candidate["metrics"]]
            for metric in METRICS}


def operation_support(context):
    candidates = context["public"]["candidates"]
    return {metric: {operation: [i for i in supported if candidates[i]["period"] == (
        "all_closed_months" if operation == "months" else "all_fixture_dates" if metric.startswith("category_") else "selected_month")]
        for operation in ("value", "table", "rank", "months")} for metric, supported in metric_support(context).items()}


def ref_pattern(refs):
    if len(refs) == 1:
        return re.escape(refs[0])
    groups = {}
    for ref in refs:
        groups.setdefault(ref[0], []).append(ref[1:])
    branches = [re.escape(prefix) + ref_pattern(suffixes) for prefix, suffixes in groups.items()]
    return branches[0] if len(branches) == 1 else "(?:" + "|".join(branches) + ")"


def distinct_pairs(refs):
    if len(refs) < 2:
        return None
    left, right = refs[:len(refs) // 2], refs[len(refs) // 2:]
    left_atom, right_atom = ref_pattern(left), ref_pattern(right)
    branches = [left_atom + r"\." + right_atom, right_atom + r"\." + left_atom]
    branches.extend(pair for group in (left, right) if (pair := distinct_pairs(group)) is not None)
    return "(?:" + "|".join(branches) + ")"


def native_pattern(context):
    # Public necessary condition only; the decoder and final guard retain their broader domain.
    refs, branches, groups = source_refs(context), [], {}
    for metric, operations in operation_support(context).items():
        for names in (("value", "table", "rank"), ("months",)):
            supported = operations[names[0]]
            if not supported:
                continue
            groups.setdefault((names, tuple(supported)), []).append(metric)
    for (names, supported), metrics in groups.items():
        atom = ref_pattern([refs[i] for i in supported])
        target = "current:" + atom
        if context["parents"]:
            targets = [target, "previous:" + atom]
            if pairs := distinct_pairs([refs[i] for i in supported]):
                targets.append("difference:" + pairs)
            target = "(?:" + "|".join(targets) + ")"
        metric = "(?:" + "|".join(re.escape(metric) for metric in metrics) + ")"
        branches.append(metric + r"\.(?:" + "|".join(names) + ")/" + target)
    return "^" + re.escape(catalog_ref(context)) + "/(?:" + "|".join(branches) + ")$" if branches else None


def native_constraint(context, selection=None, decision=None):
    counts = {metric: len(supported) for metric, supported in metric_support(context).items()}
    operation_counts = {metric: {operation: len(supported) for operation, supported in operations.items()}
                        for metric, operations in operation_support(context).items()}
    pattern = native_pattern(context)
    selected = None
    if decision is not None:
        count = operation_counts[decision["metric"]][decision["operation"]]
        targets = count * (count - 1) if decision["scope"] == "compare" else count
        selected = {"metric": decision["metric"], "operation": decision["operation"], "scope": decision["scope"],
            "target_address_count": targets, "target_forced": targets == 1,
            "native_membership": bool(pattern and re.fullmatch(pattern, selection["plan_ref"]))}
    return {"method": NATIVE_METHOD, "pattern": pattern, "metric_support_counts": counts,
        "metric_operation_support_counts": operation_counts,
        "native_address_count": sum(count * (count - 1) + 2 * count if context["parents"] else count
                                    for operations in operation_counts.values() for count in operations.values()),
        "selected": selected}


def catalog_hash(context):
    # Addresses are meaningful only in this frozen, ordered mapping and parent branch.
    return aer.digest({"catalog": plan_catalog(context), "native_method": NATIVE_METHOD, "native_pattern": native_pattern(context),
        "metric_order": [metric["id"] for metric in context["public"]["metrics"]],
        "candidate_order": [candidate["ref"] for candidate in context["public"]["candidates"]]})


def catalog_ref(context):
    return "p" + aer.digest({"model_output_contract": MODEL_OUTPUT_CONTRACT,
        "metric_order": [metric["id"] for metric in context["public"]["metrics"]],
        "candidate_order": [candidate["ref"] for candidate in context["public"]["candidates"]],
        "has_parents": bool(context["parents"])})[:10]


def decode_plan(raw, context):
    selection = PlanSelection.model_validate(json.loads(raw, object_pairs_hook=unique_object,
        parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))).model_dump()
    if selection["status"] != "resolved":
        if selection["plan_ref"] != "":
            raise ValueError("resolver_plan_invalid")
        return selection, None
    public, ref = context["public"], selection["plan_ref"]
    if not public["candidates"] or not re.fullmatch(plan_pattern(source_refs(context), bool(context["parents"]), catalog_ref(context)), ref):
        raise ValueError("resolver_plan_invalid")
    _, meaning, target = ref.split("/")
    metric, operation = meaning.split(".")
    scope, sources = target.split(":")
    return selection, {"status": "resolved", "metric": metric, "operation": operation,
        "scope": "compare" if scope == "difference" else scope, "candidate_refs": sources.split(".")}


def scope_key(record):
    return aer.encoded([record["owner"]["dataset_id"], record["scope"]["filters"],
                        record["scope"]["period_scope"], record["scope"]["dimensions"]])


def current_target_only(message):
    """Closed current-target or same-metric request, never an answer classifier."""
    if not isinstance(message, str) or any(c in message for c in "\r\n\v\f\x85\u2028\u2029"):
        return False
    text = message.strip(" \t")
    return bool(re.fullmatch(
        r"(?:여기|이곳|이[ \t]*쪽|(?:이|현재)[ \t]*(?:범위|선택|화면|대상))(?:는|은|도)?[ \t]*[?？]?", text)
        or re.fullmatch(r"(?:and[ \t]+)?(?:what[ \t]+about[ \t]+)?(?:here|this[ \t]+(?:scope|selection|view|target))[ \t]*[?？]?",
                        text, re.I)
        or re.fullmatch(r"(?:이|현재)[ \t]+(?:상품|제품|항목|대상|지역)(?:도|에도|에|은|는)?[ \t]+"
                        r"(?:같은|동일한)[ \t]+(?:지표(?:로|를)?|측정값(?:으로|을)?)[ \t]+"
                        r"(?:보여[ \t]*줘|보여[ \t]*주세요|표시해[ \t]*줘|표시해[ \t]*주세요)[ \t]*[?？.!]?", text)
        or re.fullmatch(r"(?:show|display)[ \t]+(?:(?:the[ \t]+)?same[ \t]+(?:metric|measure)[ \t]+for[ \t]+"
                        r"(?:this|the[ \t]+current)[ \t]+(?:item|product|target|region)|"
                        r"(?:this|the[ \t]+current)[ \t]+(?:item|product|target|region)[ \t]+(?:using|with)[ \t]+"
                        r"(?:the[ \t]+)?same[ \t]+(?:metric|measure))[ \t]*[?.!]?", text, re.I))


def validated_current_followup_hint(context, state, dashboard):
    """Group verified existing facts; no model-result repair or source values."""
    public = context["public"]
    if not public["recent"] or context["ambiguous_token"]:
        return None
    try:
        latest = public["recent"][-1]
        parent = context["parents"][latest["ref"]]
        if (parent["status"] != "resolved" or len(parent["selected"]) != 1
            or latest["intent"] != {key: parent["intent"][key] for key in ("metric", "operation")}
            or context["history_hashes"][parent["turn_id"]] != retrieval.history_turn_hash(parent)):
            return None
        inherited = context["mapping"][latest["candidate_ref"]]
        previous_candidate = next(c for c in public["candidates"] if c["ref"] == latest["candidate_ref"])
        if (parent["selected"] != [inherited["id"]]
            or latest["scope_ref"] != previous_candidate["scope_ref"]
            or parent["selected_hashes"][inherited["id"]] != retrieval.record_hash(inherited)
            or any(inherited["owner"][key] != getattr(dashboard, key) for key in ("workspace_id", "session_id", "dashboard_id"))):
            return None
        intent = retrieval.Intent.model_validate({**latest["intent"], "scope": "current"}).model_dump()
        selection = retrieval.retrieve(list(context["mapping"].values()), dashboard, state, intent)
        if selection["status"] != "resolved" or len(selection["selected"]) != 1:
            return None
        refs = [ref for ref, record in context["mapping"].items() if record["id"] == selection["selected"][0]]
        if len(refs) != 1:
            return None
        record = context["mapping"][refs[0]]
        candidate = next(c for c in public["candidates"] if c["ref"] == refs[0])
        if (candidate["availability"] != "current" or record["eligibility"]["within_ttl"] is not True
            or context["candidate_hashes"][record["id"]] != retrieval.record_hash(record)
            or any(record["owner"][key] != inherited["owner"][key] for key in ("source_id", "dataset_id"))):
            return None
        return {"omitted_meaning_ref": latest["ref"], "current_target_ref": refs[0]}
    except (KeyError, TypeError, ValueError, StopIteration):
        return None


def current_followup_hint(context, state, dashboard):
    if not current_target_only(context["public"]["question"]):
        return None
    return validated_current_followup_hint(context, state, dashboard)


def prior_scope_dimension(message):
    """Closed omitted-meaning prior-selection request, not a previous-answer request."""
    if not isinstance(message, str) or any(c in message for c in "\r\n\v\f\x85\u2028\u2029"):
        return None
    text = message.strip(" \t")
    match = re.fullmatch(
        r"(?:이전|앞선)[ \t]+(지역|상품|제품|항목|범위|선택|화면)(?:의)?[ \t]+"
        r"(?:결과|값)(?:도|을|를)?[ \t]+(?:보여[ \t]*(?:줘|주세요)|표시해[ \t]*(?:줘|주세요))[ \t]*[?？.!]?", text)
    if not match:
        match = re.fullmatch(
            r"(?:show|display)[ \t]+(?:me[ \t]+)?(?:the[ \t]+)?(?:results?|values?)[ \t]+"
            r"(?:for|of)[ \t]+(?:the[ \t]+)?(?:previous|earlier)[ \t]+"
            r"(region|product|item|scope|selection|view)[ \t]*[?.!]?", text, re.I)
    if not match:
        return None
    word = match[1].casefold()
    return "region" if word in {"지역", "region"} else "product" if word in {"상품", "제품", "항목", "product", "item"} else "scope"


def prior_scope_followup_hint(context, state, dashboard):
    dimension = prior_scope_dimension(context["public"]["question"])
    if dimension is None:
        return None
    current_hint = validated_current_followup_hint(context, state, dashboard)
    if current_hint is None:
        return None
    try:
        public = context["public"]
        candidates = {c["ref"]: c for c in public["candidates"]}
        recent = [{"ref": t["ref"], "intent": t["intent"], "target": {"scope_ref": t["scope_ref"]}} for t in public["recent"]]
        roles = semantic_intent.scope_roles(context, state, recent, candidates)
        if roles is None or roles["latest_distinct_history_scope_ref"] is None:
            return None
        latest = public["recent"][-1]
        previous = [t for t in public["recent"] if t["scope_ref"] == roles["latest_distinct_history_scope_ref"]
                    and t["intent"] == latest["intent"]]
        if len(previous) != 1:
            return None
        turn = previous[0]
        current = context["mapping"][current_hint["current_target_ref"]]
        past = context["mapping"][turn["candidate_ref"]]
        filters = [{f["column"]: f for f in record["scope"]["filters"]} for record in (current, past)]
        changed = {k for k in filters[0].keys() | filters[1].keys() if filters[0].get(k) != filters[1].get(k)}
        if (len(changed) != 1 or not changed <= {"region", "product"}
            or dimension != "scope" and changed != {dimension}
            or any(len(record["scope"]["filters"]) != len(f) for record, f in zip((current, past), filters))
            or any(any(f.get(k, {}).get("operator") != "IN" or len(f.get(k, {}).get("values", [])) != 1 for k in changed) for f in filters)
            or current["owner"] != past["owner"]
            or any(current["scope"][k] != past["scope"][k] for k in ("period_scope", "dimensions", "policy_version"))):
            return None
        intent = {**latest["intent"], "scope": "previous"}
        _, _, parent, selected, status = validate_proposal(aer.encoded({"status": "resolved", **intent,
            "candidate_refs": [turn["candidate_ref"]]}), context, state)
        if status != "resolved" or parent != context["parents"][turn["ref"]]["turn_id"] or selected != [past["id"]]:
            return None
        return {"omitted_meaning_ref": current_hint["omitted_meaning_ref"], "previous_parent_ref": turn["ref"],
                "current_target_ref": current_hint["current_target_ref"], "question_hash": aer.digest(public["question"])}
    except (KeyError, TypeError, ValueError, StopIteration):
        return None


def comparison_target_only(message):
    """Closed omitted-meaning comparison to a named past entity, not a metric router."""
    if not isinstance(message, str) or any(c in message for c in "\r\n\v\f\x85\u2028\u2029"):
        return None
    text = message.strip(" \t")
    for pattern in (
        r"(?:아까|앞서|이전(?:에)?)[ \t]+<(v[0-9a-f]{10})>(?:와|과|랑|이랑)[ \t]*"
        r"(?:비교하면|비교해[ \t]*(?:줘|주세요)|대비하면|차이는)[ \t]*[?？.!]?",
        r"(?:compare[ \t]+(?:this|the[ \t]+current[ \t]+(?:item|target))[ \t]+(?:with|to)|"
        r"how[ \t]+does[ \t]+this[ \t]+compare[ \t]+(?:with|to)|compared[ \t]+with)"
        r"[ \t]+(?:the[ \t]+)?(?:earlier|previous)[ \t]+<(v[0-9a-f]{10})>[ \t]*[?.!]?",
    ):
        match = re.fullmatch(pattern, text, re.I)
        if match:
            return match[1]
    return None


def comparison_followup_hint(context, state, dashboard, *, include_parent=False):
    token = comparison_target_only(context["public"]["question"])
    if token is None:
        return None
    current_hint = validated_current_followup_hint(context, state, dashboard)
    if current_hint is None:
        return None
    try:
        latest = context["public"]["recent"][-1]
        current_ref = current_hint["current_target_ref"]
        current = context["mapping"][current_ref]
        history = [candidate for candidate in context["public"]["candidates"]
            if token in candidate["entity_refs"] and candidate["availability"] == "history"
            and latest["intent"]["metric"] in candidate["metrics"]]
        if len(history) != 1:
            return None
        history_ref = history[0]["ref"]
        previous = context["mapping"][history_ref]
        parents = [p for p in context["parents"].values() if p["selected"] == [previous["id"]]]
        meaning_parents = [p for p in parents if all(p["intent"][key] == latest["intent"][key]
            for key in ("metric", "operation"))]
        if (not meaning_parents or previous["owner"] != current["owner"]
            or context["candidate_hashes"][previous["id"]] != retrieval.record_hash(previous)
            or previous["scope"]["filters"] == current["scope"]["filters"]
            or [f for f in previous["scope"]["filters"] if f["column"] == "invoice_month"]
                != [f for f in current["scope"]["filters"] if f["column"] == "invoice_month"]
            or any(p["status"] != "resolved" or p["selected_hashes"][previous["id"]] != retrieval.record_hash(previous)
                or context["history_hashes"][p["turn_id"]] != retrieval.history_turn_hash(p) for p in parents)):
            return None
        intent = {**latest["intent"], "scope": "compare"}
        _, _, parent, selected, status = validate_proposal(aer.encoded({"status": "resolved", **intent,
            "candidate_refs": [current_ref, history_ref]}), context, state)
        if (status != "resolved" or parent not in {p["turn_id"] for p in meaning_parents}
            or selected != [current["id"], previous["id"]]
            or any(len(retrieval.make_card(record, dashboard, intent, "")["values"]) != 1 for record in (current, previous))):
            return None
        hint = {"omitted_meaning_ref": current_hint["omitted_meaning_ref"], "difference_refs": [current_ref, history_ref]}
        if include_parent:
            hint["difference_parent_ref"] = next(ref for ref,p in context["parents"].items() if p["turn_id"] == parent)
        return hint
    except (KeyError, TypeError, ValueError, StopIteration):
        return None


def prepare_context(records, recent, state, dashboard, message):
    """Explicit allowlist projection; raw records/mapping never enter model messages."""
    allowed_metrics = METRIC_DOMAINS.get(dashboard.kind)
    if allowed_metrics is None:
        raise SourceRejected("resolver_dashboard_kind_unsupported")
    source_metrics = allowed_metrics + (("target_margin", "target_gap", "unit_cost_period_change")
        if dashboard.kind == "cost" else ())
    if (any(metric["id"] not in source_metrics for record in records for metric in record["scope"]["metrics"])
        or any(turn["status"] == "resolved" and turn["intent"]["metric"] not in allowed_metrics for turn in recent[:3])):
        raise SourceRejected("resolver_metric_domain_mismatch")
    salt = str(uuid4())
    token = lambda kind, value: kind + aer.digest([salt, value])[:10]
    by_id = {record["id"]: record for record in records}
    scopes = {scope_key(r): token("s", scope_key(r)) for r in records}
    candidates, mapping, value_tokens = [], {}, {}
    for record in records:
        for item in record["scope"]["filters"]:
            for value in item["values"]:
                value_tokens.setdefault((item["column"], value), token("v", [item["column"], value]))
    latest = {}
    for record in records:
        key = aer.encoded([record["origin"], record["scope"]])
        latest[key] = max(latest.get(key, ""), record["provenance"].get("queried_at") or "")
    parent_ids = {turn["selected"][0] for turn in recent[:3] if turn["status"] == "resolved" and len(turn["selected"]) == 1}
    for record in records:
        reference = token("c", record["id"])
        scope = record["scope"]
        is_current = aer.matches(scope, state)
        key = aer.encoded([record["origin"], scope])
        fresh = record["eligibility"]["within_ttl"]
        newest = (record["provenance"].get("queried_at") or "") == latest[key]
        if not newest and record["id"] not in parent_ids:
            continue
        location = retrieval.chart_location(dashboard, record)
        candidate = {"ref": reference, "scope_ref": scopes[scope_key(record)],
            "metrics": [m["id"] for m in scope["metrics"] if m["id"] in METRICS],
            "period": scope["period_scope"],
            "period_refs": [value_tokens[(item["column"], value)] for item in scope["filters"]
                            if item["column"] == "invoice_month" for value in item["values"]],
            "entity_refs": [value_tokens[(item["column"], value)] for item in scope["filters"]
                            if item["column"] != "invoice_month" for value in item["values"]],
            "availability": "history" if not newest or not is_current else "current" if fresh else "refresh_required",
            "active_tab": bool(set(state["active_tabs"]) & set(location["tab_ids"])),
            "linked": bool(state.get("chart_selection") and record["origin"].get("contract") == "mini_category" and is_current)}
        candidates.append(candidate)
        mapping[reference] = record
    completed, parents = [], {}
    for turn in reversed(recent[:3]):
        if turn["status"] != "resolved" or len(turn["selected"]) != 1 or turn["selected"][0] not in by_id:
            continue
        parent_ref = token("t", turn["turn_id"])
        parents[parent_ref] = turn
        record = by_id[turn["selected"][0]]
        completed.append({"ref": parent_ref, "intent": {key: turn["intent"][key] for key in ("metric", "operation")},
            "candidate_ref": token("c", record["id"]), "scope_ref": scopes[scope_key(record)]})
    sanitized = message
    # English fixture names are independent tokens, including Korean postpositions (A와).
    # Never replace a letter inside another Latin identifier such as DATA or API.
    mentions, replacements = {}, {}
    for (_, value), alias in value_tokens.items():
        if value:
            mentions.setdefault(value, set()).add(alias)
    for value in sorted(mentions, key=len, reverse=True):
        aliases = mentions[value]
        pattern = r"(?<![A-Za-z0-9_])" + re.escape(value) + r"(?![A-Za-z0-9_])"
        if re.search(pattern, sanitized):
            replacement = "<" + next(iter(aliases)) + ">" if len(aliases) == 1 else "<ambiguous_scope>"
            sanitized = re.sub(pattern, lambda _: replacement, sanitized)
            replacements[value] = sorted(aliases)
    current_scopes = sorted({c["scope_ref"] for c in candidates if c["availability"] in {"current", "refresh_required"}})
    public = {"metrics": [METRICS[metric] for metric in allowed_metrics],
              "candidates": sorted(candidates, key=lambda item: item["ref"]),
              "recent": completed, "current_scope_refs": current_scopes,
              "latest_allowed_intent": dict(completed[-1]["intent"]) if completed else None,
              "latest_distinct_history_scope_ref": next((turn["scope_ref"] for turn in reversed(completed)
                  if turn["scope_ref"] not in current_scopes), None) if current_scopes else None,
              "question": sanitized}
    matched_metrics = {metric for _, metric in declared_metric_mentions(sanitized, allowed_metrics)}
    if (len(matched_metrics) == 1 and matched_metrics <= set(allowed_metrics)
        and not re.search(r"아니|아닌|말고|대신|제외|않|없|\b(?:not|rather|instead|without|never|no|don['’]t)\b", sanitized, re.I)):
        public["explicit_question_metric_refs"] = sorted(matched_metrics)
        public["question"] = public.pop("question")
    return {"public": public, "mapping": mapping, "parents": parents,
            "history_hashes": {turn["turn_id"]: retrieval.history_turn_hash(turn) for turn in parents.values()},
            "candidate_hashes": {r["id"]: retrieval.record_hash(r) for r in records},
            "question_was_tokenized": sanitized != message,
            "ambiguous_token": any(len(aliases) > 1 for aliases in replacements.values())}


def columnar_candidates(candidates):
    columns = list(dict.fromkeys(key for candidate in candidates for key in candidate))
    indexes = {key: index for index, key in enumerate(columns)}
    shared = {}
    for index, key in enumerate(columns):
        if candidates and all(key in candidate for candidate in candidates):
            values = [json.dumps(candidate[key], ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                      for candidate in candidates]
            if len(set(values)) == 1:
                shared[str(index)] = deepcopy(candidates[0][key])
    orders = [[indexes[key] for key in candidate] for candidate in candidates]
    rows = [[deepcopy(value) for key, value in candidate.items() if str(indexes[key]) not in shared]
            for candidate in candidates]
    encoding = {"method": CANDIDATE_ENCODING, "columns": columns, "shared": shared}
    if any(order != list(range(len(columns))) for order in orders):
        encoding["row_columns"] = orders
    return encoding, rows


def compact_candidates(body):
    public = json.loads(body["messages"][1]["content"])
    encoding, rows = columnar_candidates(public["candidates"])
    public["candidates"] = rows
    public = {key: value for key, value in public.items() if key != "question"} | {
        "candidate_encoding": encoding, "question": public["question"]}
    packed = deepcopy(body)
    packed["messages"][0]["content"] = SYSTEM + "\n\n" + COLUMNAR_HELP
    packed["messages"][1]["content"] = json.dumps(public, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return packed if len(aer.encoded(packed).encode()) < len(aer.encoded(body).encode()) else body


def payload(context, model, *, state_on=True):
    public = deepcopy(context["public"])
    public.pop("followup_hint", None)
    public.pop("comparison_hint", None)
    public.pop("candidate_encoding", None)
    public["current_candidate_refs"] = [c["ref"] for c in public["candidates"] if c["availability"] in {"current", "refresh_required"}]
    if not state_on:
        public.pop("current_candidate_refs", None)
        public.pop("current_scope_refs", None)
        public.pop("latest_distinct_history_scope_ref", None)
        for candidate in public["candidates"]:
            for key in ("availability", "active_tab", "linked"):
                candidate.pop(key, None)
        for recent in public["recent"]:
            recent["intent"].pop("scope", None)
    catalog = plan_catalog(context)
    hint = context.get("_current_followup_hint")
    if state_on and current_target_only(public["question"]) and hint:
        public["followup_hint"] = {key: hint[key] for key in ("omitted_meaning_ref", "current_target_ref")}
    comparison = context.get("_comparison_followup_hint")
    if state_on and comparison_target_only(public["question"]) and comparison:
        public["comparison_hint"] = {key: comparison[key] for key in ("omitted_meaning_ref", "difference_refs")}
    public = {key: value for key, value in public.items() if key != "question"} | {"plan_catalog": catalog, "question": public["question"]}
    branches = [{"type": "object", "properties": {
        "status": {"enum": ["ambiguous", "needs_evidence", "unsupported"]}, "plan_ref": {"const": ""}},
        "required": ["status", "plan_ref"], "additionalProperties": False}]
    pattern = native_pattern(context)
    if pattern is not None:
        branches.insert(0, {"type": "object", "properties": {"status": {"const": "resolved"},
            "plan_ref": {"type": "string", "pattern": pattern}},
            "required": ["status", "plan_ref"], "additionalProperties": False})
    body = {"model": model, "messages": [{"role": "system", "content": SYSTEM},
            {"role": "user", "content": json.dumps(public, ensure_ascii=False, separators=(",", ":"), allow_nan=False)}],
            "response_format": {"type": "json_object"},
            "json_schema": {"oneOf": branches},
            "temperature": 0, "seed": 0, "max_tokens": 512, "stream": False,
            "chat_template_kwargs": {"enable_thinking": True}, "reasoning_effort": "low",
            # Bound each reasoning block; native schema and server checks still gate the final JSON.
            "reasoning_budget_tokens": 64}
    body = compact_candidates(body)
    emitted_hint = json.loads(body["messages"][1]["content"]).get("followup_hint")
    if emitted_hint and emitted_hint == hint:
        body["messages"][0]["content"] += "\n\n" + FOLLOWUP_GLOSS
    if len(aer.encoded(body).encode()) > MAX_PAYLOAD_BYTES:
        raise AgentUnavailable("resolver_context_too_large")
    return body


def validate_proposal(raw, context, state):
    proposal = Proposal.model_validate(json.loads(raw, object_pairs_hook=unique_object,
        parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))).model_dump()
    if any(ref not in context["mapping"] for ref in proposal["candidate_refs"]):
        raise ValueError("resolver_candidate_invalid")
    if proposal["metric"] not in {"", *METRICS}:
        raise ValueError("resolver_metric_invalid")
    binding = {"records": [], "parent_resolution": {"rule": "latest_frozen_completed_turn_for_selected_aer",
        "order": "chronological_oldest_to_newest", "eligible": [], "selected_parent_ref": None}}
    if proposal["status"] != "resolved":
        return proposal, binding, None, [], proposal["status"]
    intent = retrieval.Intent.model_validate({key: proposal[key] for key in ("metric", "operation", "scope")}).model_dump()
    if context["ambiguous_token"]:
        raise ValueError("resolver_scope_token_ambiguous")
    refs = proposal["candidate_refs"]
    count = 2 if intent["scope"] == "compare" else 1
    if len(refs) != count or len(set(refs)) != len(refs) or any(ref not in context["mapping"] for ref in refs):
        raise ValueError("resolver_candidate_invalid")
    current = context["mapping"][refs[0]]
    public = {candidate["ref"]: candidate for candidate in context["public"]["candidates"]}
    if any(retrieval.compatible(context["mapping"][ref], intent) for ref in refs):
        raise ValueError("resolver_tuple_mismatch")
    if any(context["mapping"][ref]["scope"][key] != current["scope"][key]
           for ref in refs for key in ("period_scope", "dimensions", "policy_version")):
        raise ValueError("resolver_tuple_mismatch")
    server_status = proposal["status"]
    if intent["scope"] in {"current", "compare"}:
        if not aer.matches(current["scope"], state):
            raise ValueError("resolver_current_scope_mismatch")
        if public[refs[0]]["availability"] != "current":
            server_status = "needs_evidence"
    for ref in refs:
        record = context["mapping"][ref]
        spec = next(m for m in record["scope"]["metrics"] if m["id"] == intent["metric"])
        binding["records"].append({"candidate_ref": ref, "evidence_id": record["id"],
            "record_hash": retrieval.record_hash(record), "scope_ref": public[ref]["scope_ref"],
            "unit": spec["unit"], "period": record["scope"]["period_scope"],
            "dimensions": record["scope"]["dimensions"]})
    parent = None
    if intent["scope"] != "current":
        eligible = [{"parent_ref": ref, "turn_id": turn["turn_id"],
                     "source_hash": context["history_hashes"][turn["turn_id"]]}
                    for ref, turn in context["parents"].items()
                    if turn["selected"] == [context["mapping"][refs[-1]]["id"]]]
        binding["parent_resolution"]["eligible"] = eligible
        if not eligible:
            return proposal, binding, None, [context["mapping"][ref]["id"] for ref in refs], "ambiguous"
        chosen = eligible[-1]
        parent = context["parents"][chosen["parent_ref"]]
        binding["parent_resolution"]["selected_parent_ref"] = chosen["parent_ref"]
    return proposal, binding, parent["turn_id"] if parent else None, [context["mapping"][ref]["id"] for ref in refs], server_status


def model_content(response):
    choices = response.get("choices") if isinstance(response, dict) else None
    if (not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict)
        or response.get("error") is not None or choices[0].get("finish_reason") != "stop"):
        raise AgentUnavailable("resolver_response_invalid")
    message = choices[0].get("message")
    if (not isinstance(message, dict) or message.get("role") != "assistant"
        or message.get("refusal") not in (None, "") or not isinstance(message.get("content"), str)
        or message.get("tool_calls") not in (None, [])
        or message.get("function_call") not in (None, {})):
        raise AgentUnavailable("resolver_response_invalid")
    return message["content"]


def declared_metric_mentions(question, allowed_metrics=None):
    """Existing longest-term/word-boundary matcher; lexical facts, not an intent router."""
    text, spans, mentions = question.casefold(), [], []
    for term, metric in sorted(METRIC_TERMS.items(), key=lambda item: -len(item[0])):
        whitespace = r"\s*" if re.search(r"[가-힣]", term) else r"\s+"
        pattern = r"(?<![A-Za-z0-9_])" + re.escape(term.casefold()).replace(r"\ ", whitespace) + r"(?![A-Za-z0-9_])"
        for match in re.finditer(pattern, text):
            if any(match.start() < end and match.end() > start for start, end in spans):
                continue
            suffix = re.match(r"[가-힣]+", text[match.end():])
            if re.fullmatch(r"[가-힣]", text[max(0, match.start() - 1):match.start()]) or (
                    suffix and suffix[0] not in {"은", "는", "이", "가", "을", "를", "의", "과", "와",
                        "도", "만", "으로", "로", "에", "에서", "부터", "까지", "보다"}):
                continue  # Unregistered compound words remain the model's interpretation, not this guard's.
            spans.append(match.span())
            # A natural measure name can have a different ID at category grain.
            # Keep qualified identifiers and explicit references to the other source intact.
            natural_revenue = (term == "revenue" and allowed_metrics and "category_revenue" in allowed_metrics
                and not re.search(r"\bodoo\b|\bcost dashboard\b", text)
                and text[max(0, match.start()-1):match.start()] not in (".", "`", ":"))
            mentions.append((term, "category_revenue" if natural_revenue else metric))
    return mentions


def explicit_meaning_conflict(question, proposal, recent, unit, allowed_metrics=None):
    """Reject obvious developer-term conflicts, not a replacement NL router."""
    text, metrics = question.casefold(), set()
    for term, metric in declared_metric_mentions(question, allowed_metrics):
        if (allowed_metrics is not None and metric not in allowed_metrics
            and (term == metric or metric.startswith("category_"))):
            return "resolver_explicit_metric_outside_source"
        metrics.add(METRIC_FAMILY.get(metric, metric))
    if len(metrics) > 1:
        return "resolver_multiple_explicit_metrics"
    if metrics and re.search(r"아니|말고|대신|제외|\bnot\b|\brather\b|\binstead\b", text):
        return "resolver_negated_metric_ambiguous"
    proposed_metric = METRIC_FAMILY.get(proposal["metric"], proposal["metric"])
    if metrics and proposed_metric not in metrics:
        return "resolver_explicit_metric_conflict"
    # Longest unit first prevents KRW inside KRW/ea becoming a second unit.
    units = re.findall(r"(?<![A-Za-z0-9_])KRW\s*/\s*ea(?![A-Za-z0-9_])|원\s*/\s*개|(?<![A-Za-z0-9_])KRW(?![A-Za-z0-9_])", question, re.I)
    expected_units = {"KRW/ea" if "/" in unit else "KRW" for unit in units}
    if expected_units and expected_units != {unit}:
        return "resolver_explicit_unit_conflict"
    if recent and re.search(r"같은\s*지표|\bsame\s+metric\b", text):
        if proposal["metric"] != recent[-1]["intent"]["metric"]:
            return "resolver_inherited_metric_conflict"
    return None


def calendar_scope_guard(question, state, decision, context, dashboard, *, relation=None):
    """Validate calendar periods, never reinterpret a prior answer as a prior month."""
    if not decision or decision["status"] != "resolved":
        return None
    previous = bool(re.search(r"(?<![가-힣A-Za-z0-9_])(?:전월|지난[ \t]*달|이전[ \t]*달)"
        r"(?=$|[ \t?？.,]|보다|대비|[은는이가을를의과와도에])|\b(?:last|previous|prior)[ \t]+month\b", question, re.I))
    if not previous and relation is None:
        return None
    explicit = set(re.findall(r"(?<![\d-])(\d{4}-\d{2})(?:-01)?(?![\d-])", question))
    def result(status, reason, **periods):
        return {"decision": status, "reason": reason, **periods}
    if re.search(r"아니|말고|대신|제외|\b(?:not|except|instead)\b", question, re.I) or len(explicit) > 1:
        return result("ambiguous", "calendar_reference_ambiguous")
    if dashboard.kind != "cost":
        return result("needs_evidence", "calendar_source_not_supported")
    def selected_month(filters):
        fields = [item for item in filters if item["column"] == "invoice_month"]
        if (len(fields) != 1 or fields[0].get("operator") != "IN"
            or len(fields[0]["values"]) != 1):
            raise ValueError()
        value = fields[0]["values"][0]
        parsed = datetime.strptime(value, "%Y-%m-%d")
        if parsed.day != 1 or parsed.date().isoformat() != value:
            raise ValueError()
        return parsed
    try:
        current = selected_month(state["filters"])
        prior = (current - timedelta(days=1)).replace(day=1)
        requested = datetime.strptime(next(iter(explicit)) + "-01", "%Y-%m-%d") if explicit else prior
    except (KeyError, TypeError, ValueError, OverflowError):
        return result("ambiguous", "calendar_reference_requires_single_month")
    periods = {"current_month": current.date().isoformat(), "requested_month": requested.date().isoformat()}
    if previous and requested != prior:
        return result("ambiguous", "calendar_reference_ambiguous", **periods)
    raw_delta = bool(re.search(r"보다|대비|비교|차이|증감|변화|올랐|오른|내렸|줄었|늘었|증가|감소|상승|하락|"
        r"\b(?:compar\w*|versus|vs|difference|change|increase|decrease|higher|lower|more|less|than|rise|rose|fall|fell|delta)\b", question, re.I))
    if previous and relation == "difference" and not raw_delta:
        return result("ambiguous", "calendar_relation_conflict", **periods)
    delta = raw_delta or relation == "difference"
    periods["relation"] = "difference" if delta else "value"
    if delta and decision["metric"] == "unit_cost":
        return result("needs_evidence", "unit_cost_comparison_requires_approved_basis", **periods)
    expected = [current, requested] if delta else [requested]
    refs = decision["candidate_refs"]
    if len(refs) != len(expected) or (delta and (decision["scope"] != "compare" or current == requested)):
        return result("needs_evidence", "calendar_comparison_requires_distinct_periods", **periods)
    for ref, month in zip(refs, expected):
        record = context["mapping"][ref]
        scope = deepcopy(record["scope"])
        try:
            actual = selected_month(scope["filters"])
        except (KeyError, TypeError, ValueError):
            return result("needs_evidence", "calendar_evidence_period_mismatch", **periods)
        if actual != month or scope["period_scope"] != "selected_month":
            return result("needs_evidence", "calendar_evidence_period_mismatch", **periods)
        for item in scope["filters"]:
            if item["column"] == "invoice_month":
                item["values"] = [current.date().isoformat()]
        owner = record["owner"]
        if (any(owner[key] != getattr(dashboard, key) for key in ("workspace_id", "session_id", "dashboard_id"))
            or str(owner["dataset_id"]) != str(dashboard.dataset_id)
            or str(owner["source_id"]) != str(dashboard.binding["source_id"])
            or not aer.matches(scope, state) or retrieval.compatible(record, decision)):
            return result("needs_evidence", "calendar_evidence_scope_mismatch", **periods)
    return result("resolved", "calendar_selected_period_matches", **periods)


def semantic_sources(decision, context, state, dashboard, question):
    """Resolve sources for a model-selected meaning; never recover a missing model intent."""
    intent = retrieval.Intent.model_validate({key: decision[key] for key in ("metric", "operation", "scope")}).model_dump()
    if context["ambiguous_token"]:
        raise ValueError("resolver_scope_token_ambiguous")
    proposal = {"status": "resolved", **intent, "candidate_refs": []}
    binding = {"records": [], "parent_resolution": {"rule": "model_explicit_owned_parent", "selected_parent_ref": None}}
    parent_ref, calendar = decision["parent_ref"], None
    def result(status, reason, parent=None):
        return proposal, binding, parent, [], status, reason, calendar
    if prior_scope_dimension(question) is not None:
        candidates = {c["ref"]: c for c in context["public"]["candidates"]}
        recent = [{"ref": t["ref"], "intent": t["intent"], "target": {"scope_ref": t["scope_ref"]}}
                  for t in context["public"]["recent"]]
        roles = semantic_intent.scope_roles(context, state, recent, candidates)
        relation = semantic_intent.prior_scope_relation(context, state, recent, candidates, roles)
        if relation is None or intent["scope"] != "previous" or parent_ref != relation["previous_parent_ref"]:
            return result("needs_evidence", "prior_scope_relation_unavailable")
        meaning = next(t["intent"] for t in context["public"]["recent"] if t["ref"] == relation["omitted_meaning_ref"])
        if any(intent[k] != meaning[k] for k in ("metric", "operation")):
            return result("ambiguous", "prior_scope_meaning_conflict")
    if decision["calendar_relation"]:
        calendar = calendar_scope_guard(question, state, proposal, context, dashboard, relation=decision["calendar_relation"])
        if calendar["decision"] == "ambiguous" or (intent["metric"] == "unit_cost" and decision["calendar_relation"] == "difference"):
            return result(calendar["decision"], calendar["reason"])
        requested = calendar.get("requested_month")
        possible = []
        for ref, parent in context["parents"].items():
            if len(parent["selected"]) != 1:
                continue
            records = [r for r in context["mapping"].values() if r["id"] == parent["selected"][0]]
            if len(records) != 1:
                continue
            record = records[0]
            scope = deepcopy(record["scope"])
            months = [f for f in scope["filters"] if f["column"] == "invoice_month"]
            if len(months) != 1 or months[0].get("operator") != "IN" or months[0]["values"] != [requested]:
                continue
            months[0]["values"] = [calendar["current_month"]]
            if (all(record["owner"][key] == getattr(dashboard, key) for key in ("workspace_id", "session_id", "dashboard_id"))
                and record["owner"]["source_id"] == dashboard.binding["source_id"]
                and str(record["owner"]["dataset_id"]) == str(dashboard.dataset_id)
                and aer.matches(scope, state) and retrieval.compatible(record, intent) is None):
                possible.append(ref)
        if len(possible) != 1:
            return result("ambiguous" if possible else "needs_evidence", "calendar_owned_parent_not_unique" if possible else "calendar_evidence_missing")
        parent_ref = possible[0]
    parent, previous_ref = None, None
    if parent_ref is not None:
        parent = context["parents"][parent_ref]
        if (parent["status"] != "resolved" or len(parent["selected"]) != 1
            or context["history_hashes"][parent["turn_id"]] != retrieval.history_turn_hash(parent)):
            raise ValueError("resolver_history_changed")
        refs = [ref for ref, r in context["mapping"].items() if r["id"] == parent["selected"][0]]
        if len(refs) != 1:
            raise ValueError("resolver_parent_source_invalid")
        previous_ref = refs[0]
        record = context["mapping"][previous_ref]
        source = dashboard.binding["source_id"] if dashboard.kind == "cost" else "fixture:mini_erp_v1"
        dataset = str(dashboard.dataset_id) if dashboard.kind == "cost" else aer.MINI_DATASET
        if (any(record["owner"][key] != getattr(dashboard, key) for key in ("workspace_id", "session_id", "dashboard_id"))
            or record["owner"]["source_id"] != source or str(record["owner"]["dataset_id"]) != dataset
            or parent["selected_hashes"][record["id"]] != retrieval.record_hash(record)
            or context["candidate_hashes"][record["id"]] != retrieval.record_hash(record)):
            raise ValueError("resolver_parent_source_changed")
        if retrieval.compatible(record, intent):
            return result("needs_evidence", "parent_metric_or_period_unavailable", parent["turn_id"])
    refs = []
    if intent["scope"] in {"current", "compare"}:
        selected = retrieval.retrieve(list(context["mapping"].values()), dashboard, state, intent)
        if selected["status"] != "resolved":
            return result(selected["status"], "server_sources_" + selected["status"], parent["turn_id"] if parent else None)
        refs = [ref for ref, r in context["mapping"].items() if r["id"] == selected["selected"][0]]
        if len(refs) != 1:
            raise ValueError("resolver_source_invalid")
    if previous_ref:
        refs.append(previous_ref)
    proposal["candidate_refs"] = refs
    calendar = calendar_scope_guard(question, state, proposal, context, dashboard, relation=decision["calendar_relation"])
    if calendar and calendar["decision"] != "resolved":
        return result(calendar["decision"], calendar["reason"], parent["turn_id"] if parent else None)
    proposal, binding, _, selected, status = validate_proposal(aer.encoded(proposal), context, state)
    if parent_ref:
        if not any(p["parent_ref"] == parent_ref for p in binding["parent_resolution"]["eligible"]):
            raise ValueError("resolver_parent_not_allowed")
        binding["parent_resolution"].update(rule="model_explicit_owned_parent" if not decision["calendar_relation"] else "server_unique_calendar_parent",
            selected_parent_ref=parent_ref)
    return proposal, binding, parent["turn_id"] if parent else None, selected, status, "server_existing_retrieve", calendar


def reserve(connection, dashboard, state, body):
    request_hash = aer.digest({"route": PROTOCOL, "message": body["message"]})
    connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (dashboard.session_id + body["idempotency_key"],))
    old = connection.execute("""SELECT turn_id::text,request_hash FROM chat_evidence_turns
        WHERE session_id=%s AND idempotency_key=%s""", (dashboard.session_id, body["idempotency_key"])).fetchone()
    if old:
        if old[1] != request_hash:
            raise HTTPException(409, "evidence_request_conflict")
        return old[0], False, request_hash
    turn_id = str(uuid4())
    pending = {"turn_id": turn_id, "protocol": PROTOCOL, "message": body["message"],
        "intent": {"metric": "unresolved", "operation": "value", "scope": "current"},
        "question_state": state, "parent_turn_id": None, "status": "resolving", "selected": [],
        "selected_hashes": {}, "cards": [], "claims": [], "decisions": [],
        "assistant_message": "로컬 모델이 질문 범위를 해석 중입니다. 같은 요청의 재확인은 다시 호출하지 않습니다.",
        "resolver": {"phase": "resolving", "model_called": False,
                     "model_output_contract": semantic_intent.CONTRACT,
                     "deadline": (datetime.now(timezone.utc) + timedelta(seconds=50)).isoformat()},
        "model_called": False, "new_business_queries": 0, "new_mcp_calls": 0}
    connection.execute("""INSERT INTO chat_turns(turn_id,session_id,superset_dashboard_id,user_message,
        assistant_message,analysis_state,state_revision,agent_json) VALUES(%s,%s,%s,%s,%s,%s::jsonb,%s,%s::jsonb)""",
        (turn_id, dashboard.session_id, dashboard.dashboard_id, body["message"], pending["assistant_message"],
         aer.encoded(state), state["revision"], aer.encoded(pending["resolver"])))
    connection.execute("""INSERT INTO chat_evidence_turns
        (turn_id,session_id,idempotency_key,request_hash,evidence_json) VALUES(%s,%s,%s,%s,%s::jsonb)""",
        (turn_id, dashboard.session_id, body["idempotency_key"], request_hash, aer.encoded(pending)))
    return turn_id, True, request_hash


def recent_completed_turn_ids(connection, dashboard):
    rows = connection.execute("""SELECT e.turn_id::text FROM chat_evidence_turns e JOIN chat_turns t USING(turn_id)
        WHERE t.session_id=%s AND t.superset_dashboard_id=%s AND e.evidence_json->>'status'<>'resolving'
        ORDER BY t.created_at DESC,t.turn_id DESC LIMIT 3""", (dashboard.session_id, dashboard.dashboard_id)).fetchall()
    return [row[0] for row in rows]


def load_context(app_connect, dashboard, state, message):
    app_connect = bounded_connect(app_connect)
    records = aer.read(app_connect, dashboard, state)["records"]
    with app_connect() as connection:
        ids = recent_completed_turn_ids(connection, dashboard)
    recent = list(retrieval.history(app_connect, dashboard, state, ids).values())
    recent.sort(key=lambda turn: ids.index(turn["turn_id"]))
    missing = {item for turn in recent for item in turn["selected"]} - {r["id"] for r in records}
    if missing:
        records.extend(aer.read(app_connect, dashboard, state, evidence_ids=sorted(missing))["records"])
    context = prepare_context(records, recent, state, dashboard, message)
    hint = current_followup_hint(context, state, dashboard)
    if hint is not None:
        context["_current_followup_hint"] = hint
        context["_semantic_current_hint"] = {"omitted_meaning_ref": hint["omitted_meaning_ref"],
            "target": "current", "question_hash": aer.digest(context["public"]["question"])}
    comparison = comparison_followup_hint(context, state, dashboard, include_parent=True)
    if comparison is not None:
        context["_semantic_comparison_hint"] = {"omitted_meaning_ref": comparison["omitted_meaning_ref"],
            "difference_parent_ref": comparison.pop("difference_parent_ref")}
        context["_comparison_followup_hint"] = comparison
    prior_scope = prior_scope_followup_hint(context, state, dashboard)
    if prior_scope is not None:
        context["_semantic_prior_scope_hint"] = prior_scope
    return context


def fail(app_connect, dashboard, turn_id, evidence, reason):
    with bounded_connect(app_connect)() as connection:
        item = retrieval.owned(connection, dashboard, turn_id)
        if item["status"] != "resolving":
            return item
        item.update(status="failed", reason=reason, resolver={**evidence, "phase": "failed", "error": reason},
            model_called=evidence.get("model_called", False), assistant_message="질문 해석에 실패했습니다. 저장된 숫자나 대체 근거를 사용하지 않았습니다. 오류: " + reason)
        connection.execute("UPDATE chat_evidence_turns SET evidence_json=%s::jsonb WHERE turn_id=%s", (aer.encoded(item), turn_id))
        connection.execute("UPDATE chat_turns SET assistant_message=%s,agent_json=%s::jsonb WHERE turn_id=%s",
            (item["assistant_message"], aer.encoded(item["resolver"]), turn_id))
        return item


async def resolve(app_connect, dashboard, state, body, turn_id, request_hash):
    started = time.monotonic()
    evidence = {"protocol": PROTOCOL, "phase": "resolved", "model_called": False,
        "model_output_contract": semantic_intent.CONTRACT,
        "model_selection_accepted": False,
        "answer_composition": "deterministic", "fallback_used": False,
        "outbound_policy": "developer_metadata_and_opaque_refs_only_no_result_values",
        "parent_user_text_sent": False, "ttft_ms": None,
        "ttft_basis": "non_streaming_response_not_first_token"}
    try:
        context = await anyio.to_thread.run_sync(load_context, app_connect, dashboard, state, body["message"])
        config = settings()
        contract = semantic_intent.contract(context, state, dashboard.kind)
        outbound = semantic_intent.payload(contract, config["model"], MAX_PAYLOAD_BYTES)
        evidence.update(outbound_payload=outbound, outbound_payload_hash=hashlib.sha256(completion_body(outbound)).hexdigest(),
            outbound_encoding={"method": "semantic-meaning-owned-targets-v1"},
            plan_catalog=contract["public"], plan_catalog_hash=contract["hash"],
            semantic_constraint={"method": semantic_intent.METHOD, "source_selection": "server_existing_retrieve"},
            model=config["model"], endpoint=config["base_url"] + "/chat/completions",
            model_called=True, question_was_tokenized=context["question_was_tokenized"],
            history_hashes=context["history_hashes"],
            server_mapping={ref: record["id"] for ref, record in context["mapping"].items()})
        if contract["public"].get("comparison_hint"):
            evidence["semantic_comparison_hint"] = {"source": "server_validated_relation", "sent_to_model": True,
                **contract["public"]["comparison_hint"]}
        if contract["public"].get("followup_hint"):
            evidence["semantic_followup_hint"] = {"source": "server_validated_relation", "sent_to_model": True,
                **contract["public"]["followup_hint"]}
        if contract["public"].get("prior_scope_hint"):
            evidence["semantic_prior_scope_hint"] = {"source": "server_validated_prior_scope_relation", "sent_to_model": True,
                **contract["public"]["prior_scope_hint"]}
        if context.get("_current_followup_hint"):
            evidence["followup_hint"] = {"source": "server_validated_unique", "sent_to_model": False, **context["_current_followup_hint"]}
        if context.get("_comparison_followup_hint"):
            evidence["comparison_hint"] = {"source": "server_validated_unique", "sent_to_model": False, **context["_comparison_followup_hint"]}
        response = await bounded_completion(outbound, evidence["endpoint"], config["timeout"])
        raw = model_content(response)
        evidence.update(model_response=raw, usage=response.get("usage"))
        selection, decision = semantic_intent.decode(raw, contract)
        evidence.update(model_plan_selection=selection, catalog_decision=decision, semantic_intent_selected=decision is not None)
        if decision is None:
            proposal, binding, parent, selected, server_status = validate_proposal(aer.encoded({
                "status": selection["status"], "metric": "", "operation": "value", "scope": "current", "candidate_refs": []}), context, state)
            reason, calendar = "model_" + selection["status"], None
        else:
            proposal, binding, parent, selected, server_status, reason, calendar = semantic_sources(decision, context, state, dashboard, body["message"])
        if calendar:
            evidence["calendar_scope_guard"] = calendar
        evidence.update(source_binding=binding, decision=server_status,
            reason=reason,
            expected_selected=selected, candidate_hashes=context["candidate_hashes"],
            duration_ms=round((time.monotonic() - started) * 1000))
        evidence["semantic_intent_accepted"] = decision is not None and reason not in {"prior_scope_relation_unavailable", "prior_scope_meaning_conflict"} and not (calendar and (
            calendar["decision"] == "ambiguous"
            or (calendar.get("relation") == "difference" and proposal["scope"] != "compare")
            or calendar["reason"] in {"calendar_evidence_period_mismatch", "calendar_evidence_scope_mismatch"}))
        if proposal["status"] == "resolved":
            conflict = explicit_meaning_conflict(context["public"]["question"], proposal,
                context["public"]["recent"], METRICS[proposal["metric"]]["unit"],
                {metric["id"] for metric in context["public"]["metrics"]})
            evidence["meaning_guard"] = {"scope": "developer_explicit_terms_only", "conflict": conflict}
            if conflict:
                evidence.update(decision="ambiguous", reason=conflict, semantic_intent_accepted=False)
        typed = {**body, "parent_turn_id": parent,
                 "intent": {key: proposal[key] for key in ("metric", "operation", "scope")}}
        return await anyio.to_thread.run_sync(lambda: retrieval.create(app_connect, dashboard, state,
            typed, resolver=evidence, reservation={"turn_id": turn_id, "request_hash": request_hash}))
    except (AgentUnavailable, SourceRejected, SupersetError, OSError, TimeoutError, ValueError,
            KeyError, IndexError, TypeError, RecursionError, ValidationError, httpx2.HTTPError) as error:
        reason = error.reason if isinstance(error, (AgentUnavailable, SourceRejected)) else "resolver_timeout" if isinstance(error, TimeoutError) else "resolver_response_invalid" if isinstance(error, (ValueError, ValidationError, KeyError, IndexError, TypeError)) else "resolver_unavailable"
        evidence["duration_ms"] = round((time.monotonic() - started) * 1000)
        return await anyio.to_thread.run_sync(fail, app_connect, dashboard, turn_id, evidence, reason)
