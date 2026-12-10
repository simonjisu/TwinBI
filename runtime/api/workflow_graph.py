"""Small, typed single-cursor DAG. No expression language or executable schema."""

from decimal import Decimal, InvalidOperation
from graphlib import CycleError, TopologicalSorter
import re

from mcp_contract import APPROVED, SERVER_ID, build_pin, digest, encoded, revision
from postgres_source import SourceRejected

GRAPH_BYTES = 64 * 1024
INPUT_BYTES = 4096
POLICY_ID = "hanbit_cost_v1"
NAME = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
TYPES = {
    "text",
    "choice",
    "bool",
    "decimal:KRW",
    "decimal:ea",
    "decimal:ratio",
    "decimal:KRW/ea",
    "decimal:percentage_points",
    "cost_summary_ref",
    "region_run_ref",
}
TYPES |= {value + "?" for value in TYPES if value.startswith("decimal:")}

# Meaning belongs to trusted implementation metadata, not user-declared graph units.
PORTS = {
    "cost.summarize_product": {
        ("run_id",): "cost_summary_ref",
        ("result", "comparison_status"): "text",
    },
    "cost.compare_margin_target": {
        ("summary_run_id",): "cost_summary_ref",
        ("result", "status"): "text",
        ("result", "margin_gap_percentage_points"): "decimal:percentage_points?",
        ("result", "target_profit"): "decimal:KRW",
        ("result", "profit_gap"): "decimal:KRW",
        ("result", "target_margin"): "decimal:ratio",
    },
    "cost.compare_unit_cost_period": {
        ("summary_run_id",): "cost_summary_ref",
        ("result", "status"): "text",
        ("result", "current_unit_cost"): "decimal:KRW/ea?",
        ("result", "previous_unit_cost"): "decimal:KRW/ea?",
        ("result", "difference"): "decimal:KRW/ea?",
        ("result", "change_ratio"): "decimal:ratio?",
    },
    "region_revenue_ranking": {("run_id",): "region_run_ref"},
}
for period in ("current", "comparison"):
    for field, unit in {
        "quantity": "ea",
        "revenue": "KRW",
        "cogs": "KRW",
        "gross_profit": "KRW",
        "margin_rate": "ratio",
        "unit_cost": "KRW/ea",
        "target_profit": "KRW",
        "target_gap": "KRW",
    }.items():
        nullable = period == "comparison" or field in {"margin_rate", "unit_cost"}
        PORTS["cost.summarize_product"][("result", period, field)] = (
            "decimal:" + unit + ("?" if nullable else "")
        )


def reject(reason="graph_invalid"):
    raise SourceRejected(reason)


def fields(value, required, optional=()):
    if (
        not isinstance(value, dict)
        or set(value) - set(required) - set(optional)
        or not set(required) <= set(value)
    ):
        reject()


def name(value):
    if not isinstance(value, str) or not NAME.fullmatch(value):
        reject()
    return value


def literal(value):
    fields(value, ("literal", "type"))
    kind, item = value["type"], value["literal"]
    if kind == "text" and isinstance(item, str) and len(item) <= 256:
        return kind
    if kind == "bool" and type(item) is bool:
        return kind
    if kind in TYPES and kind.startswith("decimal:") and not kind.endswith("?"):
        try:
            if (
                not isinstance(item, str)
                or len(item) > 50
                or not re.fullmatch(r"-?\d+(?:\.\d+)?", item)
                or not Decimal(item).is_finite()
            ):
                reject()
            return kind
        except InvalidOperation:
            reject()
    reject("graph_literal_invalid")


def value_type(value, nodes, inputs, ancestors):
    if isinstance(value, dict) and "literal" in value:
        return literal(value)
    fields(value, ("node", "path"))
    source, path = value["node"], value["path"]
    if (
        source not in ancestors
        or not isinstance(path, list)
        or not 1 <= len(path) <= 4
        or not all(isinstance(key, str) for key in path)
    ):
        reject("graph_reference_invalid")
    node = nodes[source]
    if node["type"] == "mcp_call":
        kind = PORTS[node["tool"]["tool_name"]].get(tuple(path))
    elif node["type"] == "input":
        kind = "choice" if len(path) == 1 and path[0] in inputs else None
    elif node["type"] == "require_input":
        kind = "choice" if path == ["value"] else None
    elif node["type"] == "condition":
        kind = "bool" if path == ["value"] else None
    else:
        kind = None
    if kind is None:
        reject("graph_reference_invalid")
    return kind


def predicate_types(predicate, resolve, depth=0):
    if depth > 4:
        reject("graph_condition_invalid")
    if not isinstance(predicate, dict):
        reject()
    op = predicate.get("op")
    if op in {"and", "or"}:
        fields(predicate, ("op", "items"))
        if (
            not isinstance(predicate["items"], list)
            or not 1 <= len(predicate["items"]) <= 4
        ):
            reject()
        for item in predicate["items"]:
            predicate_types(item, resolve, depth + 1)
    elif op == "exists":
        fields(predicate, ("op", "value"))
        resolve(predicate["value"])
    elif op in {"eq", "ne", "lt", "le", "gt", "ge"}:
        fields(predicate, ("op", "left", "right"))
        left, right = resolve(predicate["left"]), resolve(predicate["right"])
        if left.rstrip("?") != right.rstrip("?") and {left, right} != {
            "text",
            "choice",
        }:
            reject("graph_type_mismatch")
        if op not in {"eq", "ne"} and not left.startswith("decimal:"):
            reject("graph_type_mismatch")
    else:
        reject("graph_condition_invalid")


def validate_graph(graph):
    try:
        return _validate_graph(graph)
    except (KeyError, TypeError, ValueError, RecursionError, CycleError):
        reject()


def _validate_graph(graph):
    if len(encoded(graph).encode()) > GRAPH_BYTES:
        reject("graph_budget_exceeded")
    fields(
        graph,
        (
            "schema_version",
            "name",
            "purpose",
            "kind",
            "policy",
            "inputs",
            "outputs",
            "nodes",
            "edges",
        ),
    )
    if (
        type(graph["schema_version"]) is not int
        or graph["schema_version"] != 1
        or graph["kind"] not in {"cost", "region", "native"}
    ):
        reject()
    for key in ("name", "purpose"):
        if not isinstance(graph[key], str) or not 1 <= len(graph[key]) <= (
            100 if key == "name" else 1000
        ):
            reject()
    if graph["policy"] != (POLICY_ID if graph["kind"] == "cost" else None):
        reject("graph_policy_invalid")
    inputs, outputs = graph["inputs"], graph["outputs"]
    if (
        not isinstance(inputs, dict)
        or len(inputs) > 8
        or not isinstance(outputs, dict)
        or not 1 <= len(outputs) <= 20
    ):
        reject()
    for key, choices in inputs.items():
        name(key)
        if (
            not isinstance(choices, list)
            or not 1 <= len(choices) <= 16
            or any(
                not isinstance(item, str) or not NAME.fullmatch(item)
                for item in choices
            )
            or len(set(choices)) != len(choices)
        ):
            reject("graph_input_invalid")
    for key, kind in outputs.items():
        name(key)
        if kind not in TYPES:
            reject("graph_type_mismatch")
    if (
        not isinstance(graph["nodes"], list)
        or not 2 <= len(graph["nodes"]) <= 20
        or not isinstance(graph["edges"], list)
        or len(graph["edges"]) > 40
    ):
        reject("graph_budget_exceeded")
    nodes = {}
    pins = []
    for node in graph["nodes"]:
        node_id = name(node["id"])
        if node_id in nodes:
            reject("graph_duplicate_node")
        kind = node["type"]
        extra = {
            "input": (),
            "mcp_call": ("tool", "arguments"),
            "condition": ("predicate",),
            "require_input": ("key", "prompt"),
            "output": ("values",),
        }.get(kind)
        if extra is None:
            reject("graph_node_unsupported")
        fields(node, ("id", "type") + extra)
        nodes[node_id] = node
        if kind == "mcp_call":
            fields(node["tool"], ("server_id", "tool_name", "revision"))
            server, tool, rev = (
                node["tool"][key] for key in ("server_id", "tool_name", "revision")
            )
            if (
                server != SERVER_ID
                or tool not in APPROVED
                or rev != revision(APPROVED[tool])
                or APPROVED[tool]["kind"] != graph["kind"]
            ):
                reject("graph_tool_not_approved")
            pins.append(
                {
                    **node["tool"],
                    "build_pin": build_pin(),
                    "semantics_hash": digest(
                        {"/".join(path): value for path, value in PORTS[tool].items()}
                    ),
                }
            )
        elif kind == "require_input":
            if (
                node["key"] not in inputs
                or not isinstance(node["prompt"], str)
                or not 1 <= len(node["prompt"]) <= 300
            ):
                reject("graph_input_invalid")
    starts = [node_id for node_id, node in nodes.items() if node["type"] == "input"]
    if len(starts) != 1:
        reject("graph_entry_invalid")
    start = starts[0]
    parents = {node_id: set() for node_id in nodes}
    successors = {node_id: {} for node_id in nodes}
    edge_ids = set()
    for edge in graph["edges"]:
        fields(edge, ("id", "from", "to", "branch"))
        edge_id = name(edge["id"])
        source, target, branch = edge["from"], edge["to"], edge["branch"]
        if (
            edge_id in edge_ids
            or source not in nodes
            or target not in nodes
            or branch in successors[source]
        ):
            reject("graph_edge_invalid")
        edge_ids.add(edge_id)
        successors[source][branch] = target
        parents[target].add(source)
    order = list(TopologicalSorter(parents).static_order())
    dominators = {}
    for node_id in order:
        node, previous = nodes[node_id], parents[node_id]
        if node_id != start and not previous or node_id == start and previous:
            reject("graph_unreachable")
        expected = (
            {"true", "false"}
            if node["type"] == "condition"
            else set()
            if node["type"] == "output"
            else {"next"}
        )
        if set(successors[node_id]) != expected:
            reject("graph_edge_invalid")
        guaranteed = (
            set.intersection(*(dominators[parent] | {parent} for parent in previous))
            if previous
            else set()
        )
        dominators[node_id] = guaranteed
        resolve = lambda value: value_type(value, nodes, inputs, guaranteed)
        if node["type"] == "mcp_call":
            expected_args = (
                {"summary_run_id"}
                if node["tool"]["tool_name"] in {"cost.compare_margin_target", "cost.compare_unit_cost_period"}
                else set()
            )
            if (
                not isinstance(node["arguments"], dict)
                or set(node["arguments"]) != expected_args
            ):
                reject("graph_argument_invalid")
            if (
                expected_args
                and resolve(node["arguments"]["summary_run_id"]) != "cost_summary_ref"
            ):
                reject("graph_type_mismatch")
            if expected_args:
                reference = node["arguments"]["summary_run_id"]
                if (
                    reference.get("path") != ["run_id"]
                    or nodes[reference["node"]].get("tool", {}).get("tool_name")
                    != "cost.summarize_product"
                ):
                    reject("graph_summary_reference_invalid")
        elif node["type"] == "condition":
            predicate_types(node["predicate"], resolve)
        elif node["type"] == "output":
            if not isinstance(node["values"], dict) or set(node["values"]) != set(
                outputs
            ):
                reject("graph_output_invalid")
            for key, value in node["values"].items():
                if resolve(value) != outputs[key]:
                    reject("graph_type_mismatch")
    return {
        "hash": digest(graph),
        "start": start,
        "nodes": nodes,
        "next": successors,
        "tool_pins": pins,
    }


def validate_inputs(graph, values):
    if (
        not isinstance(values, dict)
        or len(encoded(values).encode()) > INPUT_BYTES
        or set(values) - set(graph["inputs"])
    ):
        reject("graph_input_invalid")
    for key, value in values.items():
        if value not in graph["inputs"][key]:
            reject("graph_input_invalid")


def resolve_value(value, results):
    if "literal" in value:
        return value["literal"]
    current = results.get(value["node"])
    for key in value["path"]:
        if current is None:
            return None
        if not isinstance(current, dict) or key not in current:
            reject("graph_reference_unavailable")
        current = current[key]
    return current


def validate_output(graph, output):
    for key, kind in graph["outputs"].items():
        value = output[key]
        if value is None:
            if kind.endswith("?"):
                continue
            reject("graph_output_not_computable")
        kind = kind.rstrip("?")
        if kind == "bool":
            valid = type(value) is bool
        elif kind.startswith("decimal:"):
            try:
                valid = (
                    isinstance(value, str)
                    and len(value) <= 100
                    and Decimal(value).is_finite()
                )
            except InvalidOperation:
                valid = False
        else:
            valid = isinstance(value, str) and len(value) <= 256
        if not valid:
            reject("graph_output_invalid")


def evaluate(predicate, results, resolve_type):
    op = predicate["op"]
    if op == "and":
        return all(evaluate(item, results, resolve_type) for item in predicate["items"])
    if op == "or":
        return any(evaluate(item, results, resolve_type) for item in predicate["items"])
    if op == "exists":
        return resolve_value(predicate["value"], results) is not None
    left, right = (
        resolve_value(predicate["left"], results),
        resolve_value(predicate["right"], results),
    )
    if left is None or right is None:
        reject("graph_condition_not_computable")
    if resolve_type(predicate["left"]).startswith("decimal:"):
        left, right = Decimal(left), Decimal(right)
    return {
        "eq": lambda: left == right,
        "ne": lambda: left != right,
        "lt": lambda: left < right,
        "le": lambda: left <= right,
        "gt": lambda: left > right,
        "ge": lambda: left >= right,
    }[op]()
