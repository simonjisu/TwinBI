import assert from "node:assert/strict";
import {
  blankGraph,
  connect,
  hints,
  newNode,
  nodePorts,
  PORTS,
  predicate,
  references,
  removeNodes,
} from "./src/workflow-graph.ts";

if (process.argv.includes("--ports")) {
  process.stdout.write(JSON.stringify(PORTS));
} else {
  const graph = blankGraph();
  const summary = {
    id: "summary",
    type: "mcp_call",
    tool: {
      server_id: "trusted",
      tool_name: "cost.summarize_product",
      revision: "unchanged",
    },
    arguments: {},
  };
  const output = {
    id: "result",
    type: "output",
    values: {
      profit: { node: "summary", path: ["result", "current", "gross_profit"] },
    },
  };
  let authored = {
    ...graph,
    name: "manual_cost",
    purpose: "원가 확인",
    outputs: { profit: "decimal:KRW" },
    nodes: [...graph.nodes, summary, output],
  };
  authored = connect(
    connect(authored, "input", "summary", "next"),
    "summary",
    "result",
    "next",
  );
  assert.deepEqual(hints(authored), []);
  assert(
    references(authored, "result", "decimal:KRW").some(
      (ref) =>
        ref.node === "summary" &&
        ref.path.join(".") === "result.current.gross_profit",
    ),
  );
  assert.equal(
    nodePorts(summary, authored)["result.current.margin_rate"],
    "decimal:ratio?",
  );
  assert.equal(
    nodePorts(summary, authored)["result.current.gross_profit"],
    "decimal:KRW",
  );
  assert.deepEqual(
    JSON.parse(JSON.stringify(authored)),
    authored,
    "semantic graph round trip is lossless",
  );
  assert(
    !JSON.stringify(authored).includes("position"),
    "canvas coordinates never enter execution graph",
  );
  const replaced = connect(authored, "input", "result", "next");
  assert.equal(
    replaced.edges.filter((edge) => edge.from === "input").length,
    1,
  );
  assert.equal(
    replaced.edges.find((edge) => edge.from === "input").to,
    "result",
  );
  const deleted = removeNodes(authored, ["summary"]);
  assert(
    hints(deleted).some((hint) => hint.includes("참조")),
    "deletion retains a visible dangling reference, not a silent rewrite",
  );
  const cyclic = connect(authored, "summary", "input", "next");
  assert(hints(cyclic).some((hint) => hint.includes("순환")));
  assert.deepEqual(
    predicate(),
    { op: "exists", value: { node: "", path: [] } },
    "new conditions are unset, not constant true",
  );
  for (const kind of ["input", "condition", "require_input", "output"])
    assert.equal(newNode(kind).type, kind);
  assert.equal(
    authored.nodes[1].tool.revision,
    "unchanged",
    "editing does not repin tools",
  );
  console.log(
    "W4 editor graph add/connect/replace/delete/reference/nullable/roundtrip/coordinates/pin: PASS",
  );
}
