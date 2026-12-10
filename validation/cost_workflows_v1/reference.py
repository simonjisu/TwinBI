"""Independent decimal reference; no runtime/product imports or model calls."""
import json
import sys
from decimal import Decimal
from pathlib import Path


def number(value):
    if value is None:
        return None
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def total(rows):
    return {key: sum((row[key] for row in rows), Decimal(0)) for key in ("quantity", "revenue", "cost")}


def ratio(top, bottom):
    return top / bottom if bottom else None


def scalar_dict(values):
    return {key: number(value) if isinstance(value, Decimal) else value for key, value in values.items()}


def failure_case(rows):
    if any(row["quantity"] < 0 for row in rows):
        return {"status": "unsupported", "reason": "return"}
    if any(row["cost"] is None for row in rows):
        return {"status": "needs_data", "reason": "missing_cost"}
    if not all(row["closed"] for row in rows):
        return {"status": "needs_input", "reason": "period_unclosed"}
    for key in ("company", "currency", "unit", "cost_basis"):
        if len({row[key] for row in rows}) != 1:
            return {"status": "needs_input", "reason": key + "_mismatch"}
    case_id = rows[0]["case_id"]
    if case_id in {"missing_period", "new_product", "zero_baseline"}:
        before = [row for row in rows if row["period"] == "2026-01-01"]
        after = [row for row in rows if row["period"] == "2026-02-01"]
        if not before or not after:
            return {"status": "needs_input", "reason": "missing_period"}
        if {row["product"] for row in before} != {row["product"] for row in after}:
            return {"status": "needs_input", "reason": "product_set_changed"}
        first, last = total(before), total(after)
        u0, u1 = ratio(first["cost"], first["quantity"]), ratio(last["cost"], last["quantity"])
        return scalar_dict({
            "status": "partial",
            "cost_change_pct": ratio(last["cost"] - first["cost"], first["cost"]),
            "unit_cost_change_pct": ratio(u1 - u0, u0),
        })
    result = total(rows)
    margin = ratio(result["revenue"] - result["cost"], result["revenue"])
    unit_cost = ratio(result["cost"], result["quantity"])
    values = {
        "status": "ok" if margin is not None and unit_cost is not None else "partial",
        "margin": margin, "unit_cost": unit_cost,
    }
    if values["status"] == "ok":
        values["cost"] = result["cost"]
    return scalar_dict(values)


def egress(rows, requested_column, allowlisted):
    count = len(rows)
    reason = None
    if requested_column in {"identifier", "sensitive"}:
        reason = requested_column
    elif not allowlisted:
        reason = "not_allowlisted"
    elif count < 5:
        reason = "small_cohort"
    if reason:
        return {"status": "denied", "reason": reason, "contributing_rows": count, "payload": None}
    return {
        "status": "allowed", "contributing_rows": count,
        "payload": {"revenue": number(sum(row["revenue"] for row in rows)), "contributing_rows": count},
    }


def evaluate(data):
    facts = data["cost_facts"]
    base = [row for row in facts if row["case_id"] == "base"]
    groups = {}
    for row in base:
        groups.setdefault(row["product"] + "/" + row["period"][:7], []).append(row)
    monthly = {}
    for key, rows in groups.items():
        result = total(rows)
        result.update(unit_cost=result["cost"] / result["quantity"], gross_profit=result["revenue"] - result["cost"])
        monthly[key] = result
    a0, a1 = monthly["A/2026-01"], monthly["A/2026-02"]
    b0, b1 = monthly["B/2026-01"], monthly["B/2026-02"]
    target = next(row["target"] for row in data["policy_cases"] if row["case_id"] == "approved")
    margin = a1["gross_profit"] / a1["revenue"]
    easy = scalar_dict({
        "gross_profit": a1["gross_profit"], "margin": margin, "target": target,
        "margin_gap_pp": (target - margin) * 100,
        "target_profit": a1["revenue"] * target,
        "profit_shortfall": a1["revenue"] * target - a1["gross_profit"],
        "unit_cost": a1["unit_cost"],
        "unweighted_unit_cost": sum(row["cost"] / row["quantity"] for row in groups["A/2026-02"]) / len(groups["A/2026-02"]),
        "decision": "below_target" if margin < target else "meets_target",
        "cause": "needs_data",
    })
    volume = (a1["quantity"] - a0["quantity"]) * a0["unit_cost"]
    unit = a1["quantity"] * (a1["unit_cost"] - a0["unit_cost"])
    medium = scalar_dict({
        "cost_change": a1["cost"] - a0["cost"],
        "cost_change_pct": (a1["cost"] / a0["cost"] - 1) * 100,
        "unit_cost_change": a1["unit_cost"] - a0["unit_cost"],
        "unit_cost_change_pct": (a1["unit_cost"] / a0["unit_cost"] - 1) * 100,
        "quantity_before": a0["quantity"], "quantity_after": a1["quantity"],
        "volume_effect": volume, "unit_cost_effect": unit, "effect_sum": volume + unit,
        "cause": "needs_data",
    })
    q0, q1 = a0["quantity"] + b0["quantity"], a1["quantity"] + b1["quantity"]
    c0, c1 = a0["cost"] + b0["cost"], a1["cost"] + b1["cost"]
    r0, r1 = a0["revenue"] + b0["revenue"], a1["revenue"] + b1["revenue"]
    volume = (q1 - q0) * c0 / q0
    mix = a1["quantity"] * a0["unit_cost"] + b1["quantity"] * b0["unit_cost"] - q1 * c0 / q0
    a_effect = a1["quantity"] * (a1["unit_cost"] - a0["unit_cost"])
    b_effect = b1["quantity"] * (b1["unit_cost"] - b0["unit_cost"])
    hard = scalar_dict({
        "quantity_before": q0, "quantity_after": q1,
        "cost_before": c0, "cost_after": c1, "cost_change": c1 - c0,
        "revenue_before": r0, "revenue_after": r1, "revenue_change": r1 - r0,
        "profit_before": r0 - c0, "profit_after": r1 - c1,
        "profit_change": (r1 - c1) - (r0 - c0),
        "volume_effect": volume, "mix_effect": mix,
        "unit_cost_effect": a_effect + b_effect,
        "A_unit_cost_effect": a_effect, "B_unit_cost_effect": b_effect,
        "effect_sum": volume + mix + a_effect + b_effect,
        "what_if_cost": c1 - a_effect, "what_if_profit": r1 - (c1 - a_effect),
        "what_if_cost_change": -a_effect, "what_if_kind": "assumption",
        "cause": "needs_data",
    })
    cases = {
        case: failure_case([row for row in facts if row["case_id"] == case])
        for case in sorted({row["case_id"] for row in facts} - {"base"})
    }
    policy = {}
    for row in data["policy_cases"]:
        target_status = "needs_input" if row["target"] is None else "ok" if row["authority"] == "published" else "assumption"
        policy[row["case_id"]] = {
            "target_status": target_status,
            "comparison_status": "ok" if row["comparison"] else "needs_input",
            "cause": "available" if row["evidence_available"] else "needs_data",
            "target": number(row["target"]), "authority": row["authority"],
        }
    outbound = {}
    for request in data["egress_requests"]:
        rows = [
            row for row in data["egress_facts"]
            if row["cohort"] == request["cohort"]
            and (request["segment"] is None or row["segment"] == request["segment"])
        ]
        outbound[request["case_id"]] = egress(rows, request["requested_column"], request["allowlisted"])
    outbound["arithmetic_A_feb"] = egress(groups["A/2026-02"], "revenue", True)
    return {
        "monthly": {key: scalar_dict(value) for key, value in monthly.items()},
        "easy": easy, "medium": medium, "hard": hard,
        "cases": cases, "policy": policy, "egress": outbound,
    }


if __name__ == "__main__":
    observed = evaluate(json.loads(Path(sys.argv[1]).read_text(), parse_float=Decimal, parse_int=Decimal))
    expected = json.loads(Path(sys.argv[2]).read_text())
    if observed != expected:
        print("Expected:", json.dumps(expected, ensure_ascii=False, sort_keys=True))
        print("Observed:", json.dumps(observed, ensure_ascii=False, sort_keys=True))
        raise SystemExit("FAIL: independent oracle mismatch")
    print(json.dumps(observed, ensure_ascii=False, sort_keys=True))
