"""The operator-approved first-party catalog. Descriptions never authorize execution."""

import hashlib
import json
from pathlib import Path

from jsonschema import Draft202012Validator, ValidationError
from mcp.types import Tool
from postgres_source import SourceRejected

SERVER_ID = "twinbi-scoped-functions"
SDK_VERSION = "2.2.0"
PROTOCOL = "2025-11-25"
MAX_BYTES = 1024 * 1024
TIMEOUT_SECONDS = 60


def encoded(value):
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
        default=str,
    )


def digest(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


def build_pin():
    root = Path(__file__).parent
    # This first-party release is one API image: pin its query/permission code too.
    paths = sorted(root.glob("*.py")) + [root / "requirements.lock"]
    return digest(
        {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
    )


def obj(properties, required=None):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties) if required is None else required,
        "additionalProperties": False,
    }


STRING = {"type": "string"}
UUID = {
    "type": "string",
    "pattern": "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
}
DECIMAL = {"type": "string", "pattern": "^-?[0-9]+(?:\\.[0-9]+)?(?:[Ee][+-]?[0-9]+)?$"}
NULLABLE_DECIMAL = {"anyOf": [DECIMAL, {"type": "null"}]}
EVIDENCE = {"type": "object"}
TOTALS = obj(
    {
        name: NULLABLE_DECIMAL
        for name in (
            "quantity",
            "revenue",
            "cogs",
            "gross_profit",
            "margin_rate",
            "unit_cost",
            "target_profit",
            "target_gap",
        )
    }
)
COST_OUTPUT = obj(
    {
        "run_id": UUID,
        "input": obj(
            {
                "products": {
                    "type": "array",
                    "items": {"enum": ["A", "B"]},
                    "minItems": 1,
                    "maxItems": 2,
                },
                "current_month": STRING,
                "comparison_month": STRING,
                "parent_run_id": {"anyOf": [UUID, {"type": "null"}]},
            }
        ),
        "result": obj(
            {
                "workflow": {"const": "invoiced_product_cost_summary"},
                "current": TOTALS,
                "comparison": {"anyOf": [TOTALS, {"type": "null"}]},
                "comparison_status": {"enum": ["ready", "needs_data"]},
            }
        ),
        "evidence": EVIDENCE,
    }
)
COMPARE_OUTPUT = obj(
    {
        "summary_run_id": UUID,
        "input": COST_OUTPUT["properties"]["input"],
        "result": obj(
            {
                "status": {
                    "enum": [
                        "below_target",
                        "at_target",
                        "above_target",
                        "not_computable",
                    ]
                },
                "margin_gap_percentage_points": NULLABLE_DECIMAL,
                "target_profit": DECIMAL,
                "profit_gap": DECIMAL,
                "target_margin": {"const": "0.45"},
            }
        ),
        "evidence": EVIDENCE,
    }
)
PERIOD_OUTPUT = obj({
    "summary_run_id": UUID,
    "input": COST_OUTPUT["properties"]["input"],
    "result": obj({
        "status": {"enum": ["ready", "missing_previous", "missing_current_value", "missing_previous_value", "zero_previous"]},
        "current_unit_cost": NULLABLE_DECIMAL, "previous_unit_cost": NULLABLE_DECIMAL,
        "difference": NULLABLE_DECIMAL, "change_ratio": NULLABLE_DECIMAL,
        "unit": {"const": "KRW/ea"}, "policy_version": {"const": "unit-cost-period-v1"},
        "denominator": {"const": "previous_month_unit_cost"},
    }),
    "evidence": EVIDENCE,
})
RANK_OUTPUT = obj(
    {
        "run_id": UUID,
        "activation": EVIDENCE,
        "input": obj({"regions": {"type": "array", "items": STRING, "maxItems": 100}}),
        "result": obj(
            {
                "workflow": {"const": "region_revenue_ranking"},
                "rows": {
                    "type": "array",
                    "maxItems": 500,
                    "items": obj(
                        {
                            "rank": {"type": "integer", "minimum": 1},
                            "region": {"anyOf": [STRING, {"type": "null"}]},
                            "revenue": DECIMAL,
                            "contributing_rows": {"type": "integer", "minimum": 1},
                        }
                    ),
                },
            }
        ),
        "evidence": EVIDENCE,
    }
)


def descriptor(name, title, description, aliases, hierarchy, inputs, outputs, kind):
    tool = Tool(
        name=name,
        title=title,
        description=description,
        input_schema=inputs,
        output_schema=outputs,
        annotations={
            "read_only_hint": True,
            "destructive_hint": False,
            "open_world_hint": False,
        },
    )
    return {
        "tool": tool.model_dump(mode="json", by_alias=True, exclude_none=True),
        "aliases": aliases,
        "hierarchy": hierarchy,
        "tags": ["read-only", "집계", kind],
        "semantics": {
            "scope": "server-fixed BI snapshot",
            "currency": "KRW" if kind == "cost" else "source measure",
            "unit": "ea" if kind == "cost" else "region",
            "model_egress": "denied",
        },
        "query_budget": {
            "timeout_ms": 5000,
            "relation_max_bytes": 100 * MAX_BYTES,
            "temporary_max_bytes": 32 * MAX_BYTES,
            "result_max_rows": 500,
            "result_max_bytes": MAX_BYTES,
            "source_concurrency": 1,
        },
        "kind": kind,
        "approval": "tracked first-party W2 manifest",
    }


DESCRIPTORS = [
    descriptor(
        "cost.summarize_product",
        "상품 원가 요약",
        "Summarize the approved BI product and closed month, with the prior month and immutable evidence.",
        ["원가", "상품 요약", "cost summary", "margin", "마진", "수익성"],
        ["재무", "원가", "상품 요약"],
        obj({}),
        COST_OUTPUT,
        "cost",
    ),
    descriptor(
        "cost.compare_margin_target",
        "목표 마진 비교",
        "Compare a saved summary with its approved synthetic 45 percent margin policy without reaggregating ERP data.",
        ["목표", "이익 부족", "margin target", "profit gap", "마진 비교"],
        ["재무", "원가", "목표 비교"],
        obj({"summary_run_id": UUID}),
        COMPARE_OUTPUT,
        "cost",
    ),
    descriptor(
        "cost.compare_unit_cost_period",
        "직전달 단위원가 비교",
        "Compare the same products and previous month in one saved approved summary without reaggregating ERP data.",
        ["단위원가", "전월", "기간 비교", "unit cost period"],
        ["재무", "원가", "기간 비교"],
        obj({"summary_run_id": UUID}),
        PERIOD_OUTPUT,
        "cost",
    ),
    descriptor(
        "region_revenue_ranking",
        "지역별 매출 순위",
        "Run the explicitly activated region revenue ranking in the approved BI scope.",
        ["지역", "매출 순위", "region", "revenue ranking", "sales"],
        ["영업", "매출", "지역 순위"],
        obj({}),
        RANK_OUTPUT,
        "region",
    ),
]
APPROVED = {item["tool"]["name"]: item for item in DESCRIPTORS}


def revision(descriptor):
    return digest(descriptor["tool"])


def validate_value(schema, value, reason):
    try:
        if len(encoded(value).encode()) > MAX_BYTES:
            raise ValueError()
        Draft202012Validator(schema).validate(value)
    except (ValidationError, ValueError, TypeError, RecursionError):
        raise SourceRejected(reason) from None
