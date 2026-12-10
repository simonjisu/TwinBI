"""Frozen regression reference from 4f37f35; loaded by the offline resolver checks."""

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
    return {"public": public, "mapping": mapping, "parents": parents,
            "history_hashes": {turn["turn_id"]: retrieval.history_turn_hash(turn) for turn in parents.values()},
            "candidate_hashes": {r["id"]: retrieval.record_hash(r) for r in records},
            "question_was_tokenized": sanitized != message,
            "ambiguous_token": any(len(aliases) > 1 for aliases in replacements.values())}


def explicit_meaning_conflict(question, proposal, recent, unit, allowed_metrics=None):
    """Reject obvious developer-term conflicts, not a replacement NL router."""
    text, spans, metrics = question.casefold(), [], set()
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
