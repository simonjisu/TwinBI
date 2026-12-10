// Editor hints only. The server validates pins, scope, types and execution paths.
export type Value =
  | { node: string; path: string[] }
  | { literal: string | boolean; type: string };
export type Predicate =
  | { op: "and" | "or"; items: Predicate[] }
  | { op: "exists"; value: Value }
  | { op: "eq" | "ne" | "lt" | "le" | "gt" | "ge"; left: Value; right: Value };
export type Spec = { id: string } & (
  | { type: "input" }
  | {
      type: "mcp_call";
      tool: { server_id: string; tool_name: string; revision: string };
      arguments: Record<string, Value>;
    }
  | { type: "condition"; predicate: Predicate }
  | { type: "require_input"; key: string; prompt: string }
  | { type: "output"; values: Record<string, Value> }
);
export type Link = { id: string; from: string; to: string; branch: string };
export type Graph = {
  schema_version: 1;
  name: string;
  purpose: string;
  kind: "cost" | "region" | "native";
  policy: string | null;
  inputs: Record<string, string[]>;
  outputs: Record<string, string>;
  nodes: Spec[];
  edges: Link[];
};
export const TYPES = [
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
  "decimal:KRW?",
  "decimal:ea?",
  "decimal:ratio?",
  "decimal:KRW/ea?",
  "decimal:percentage_points?",
];
export const PORTS: Record<string, Record<string, string>> = {
  "cost.summarize_product": {
    run_id: "cost_summary_ref",
    "result.comparison_status": "text",
  },
  "cost.compare_margin_target": {
    summary_run_id: "cost_summary_ref",
    "result.status": "text",
    "result.margin_gap_percentage_points": "decimal:percentage_points?",
    "result.target_profit": "decimal:KRW",
    "result.profit_gap": "decimal:KRW",
    "result.target_margin": "decimal:ratio",
  },
  "cost.compare_unit_cost_period": {
    summary_run_id: "cost_summary_ref",
    "result.status": "text",
    "result.current_unit_cost": "decimal:KRW/ea?",
    "result.previous_unit_cost": "decimal:KRW/ea?",
    "result.difference": "decimal:KRW/ea?",
    "result.change_ratio": "decimal:ratio?",
  },
  region_revenue_ranking: { run_id: "region_run_ref" },
};
for (const period of ["current", "comparison"]) {
  for (const [field, unit] of Object.entries({
    quantity: "ea",
    revenue: "KRW",
    cogs: "KRW",
    gross_profit: "KRW",
    margin_rate: "ratio",
    unit_cost: "KRW/ea",
    target_profit: "KRW",
    target_gap: "KRW",
  })) {
    PORTS["cost.summarize_product"][`result.${period}.${field}`] =
      `decimal:${unit}${period === "comparison" || ["margin_rate", "unit_cost"].includes(field) ? "?" : ""}`;
  }
}
export const textValue = (): Value => ({ literal: "", type: "text" });
export const predicate = (): Predicate => ({
  op: "exists",
  value: { node: "", path: [] },
});
export function nodeLabel(node: Spec): string {
  if (node.type === "mcp_call")
    return (
      (
        {
          "cost.summarize_product": "상품 원가 요약",
          "cost.compare_margin_target": "목표 마진 비교",
          "cost.compare_unit_cost_period": "직전달 단위원가 비교",
          region_revenue_ranking: "지역 매출 순위",
        } as Record<string, string>
      )[node.tool.tool_name] ?? node.tool.tool_name
    );
  return {
    input: "시작",
    condition: "조건 판단",
    require_input: "업무 선택 대기",
    output: "최종 결과",
  }[node.type];
}
export function blankGraph(): Graph {
  return {
    schema_version: 1,
    name: "new_workflow",
    purpose: "",
    kind: "cost",
    policy: "hanbit_cost_v1",
    inputs: {},
    outputs: {},
    nodes: [{ id: "input", type: "input" }],
    edges: [],
  };
}
export const identifier = (prefix: string) =>
  `${prefix}_${crypto.randomUUID().replaceAll("-", "").slice(0, 12)}`;
export function newNode(type: Spec["type"]): Spec {
  const id = identifier(type);
  if (type === "condition") return { id, type, predicate: predicate() };
  if (type === "require_input") return { id, type, key: "", prompt: "" };
  if (type === "output") return { id, type, values: {} };
  if (type === "mcp_call")
    return {
      id,
      type,
      tool: { server_id: "", tool_name: "", revision: "" },
      arguments: {},
    };
  return { id, type };
}
export const branches = (node: Spec) =>
  node.type === "output"
    ? []
    : node.type === "condition"
      ? ["true", "false"]
      : ["next"];
export function nodePorts(node: Spec, graph: Graph): Record<string, string> {
  if (node.type === "mcp_call") return PORTS[node.tool.tool_name] ?? {};
  if (node.type === "input")
    return Object.fromEntries(
      Object.keys(graph.inputs).map((key) => [key, "choice"]),
    );
  if (node.type === "condition") return { value: "bool" };
  if (node.type === "require_input") return { value: "choice" };
  return {};
}
export function references(graph: Graph, target: string, kind?: string) {
  // Reachability is a convenience hint, not the server's dominator/type proof.
  const ancestors = new Set<string>();
  const visit = (id: string) =>
    graph.edges
      .filter((edge) => edge.to === id)
      .forEach((edge) => {
        if (!ancestors.has(edge.from)) {
          ancestors.add(edge.from);
          visit(edge.from);
        }
      });
  visit(target);
  const consumer = graph.nodes.find((node) => node.id === target);
  const directSummary =
    consumer?.type === "mcp_call" &&
    ["cost.compare_margin_target", "cost.compare_unit_cost_period"].includes(consumer.tool.tool_name);
  return graph.nodes
    .filter((node) => node.id !== target && ancestors.has(node.id))
    .flatMap((node) =>
      Object.entries(nodePorts(node, graph))
        .filter(([, type]) => !kind || kind === type)
        .filter(
          ([path]) =>
            !directSummary ||
            (node.type === "mcp_call" &&
              node.tool.tool_name === "cost.summarize_product" &&
              path === "run_id"),
        )
        .map(([path, type]) => ({
          node: node.id,
          path: path.split("."),
          type,
        })),
    );
}
export function unsupportedGraph(graph: Graph): string | null {
  if (
    graph.schema_version !== 1 ||
    !["cost", "region", "native"].includes(graph.kind)
  )
    return "이 graph 버전 또는 업무 종류는 editor에서 지원하지 않습니다.";
  if (
    graph.nodes.some(
      (node) =>
        !["input", "mcp_call", "condition", "require_input", "output"].includes(
          node.type,
        ),
    )
  )
    return "지원하지 않는 노드 종류가 있습니다. 저장된 graph를 변경하지 않았습니다.";
  if (
    graph.nodes.some(
      (node) => node.type === "mcp_call" && !PORTS[node.tool.tool_name],
    )
  )
    return "지원하지 않는 MCP 함수의 typed port가 있습니다. 원래 graph를 변경하지 않았습니다.";
  if (Object.values(graph.outputs).some((type) => !TYPES.includes(type)))
    return "지원하지 않는 출력 타입이 있습니다. 원래 graph를 변경하지 않았습니다.";
  return null;
}
export function connect(
  graph: Graph,
  from: string,
  to: string,
  branch: string,
): Graph {
  return {
    ...graph,
    edges: [
      ...graph.edges.filter(
        (edge) => !(edge.from === from && edge.branch === branch),
      ),
      { id: identifier("edge"), from, to, branch },
    ],
  };
}
export function removeNodes(graph: Graph, ids: string[]): Graph {
  return {
    ...graph,
    nodes: graph.nodes.filter((node) => !ids.includes(node.id)),
    edges: graph.edges.filter(
      (edge) => !ids.includes(edge.from) && !ids.includes(edge.to),
    ),
  };
}
export function hints(graph: Graph): string[] {
  const issues: string[] = [];
  if (!graph.name || !graph.purpose) issues.push("이름과 목적을 입력하세요.");
  if (graph.nodes.filter((node) => node.type === "input").length !== 1)
    issues.push("Input 노드는 정확히 하나여야 합니다.");
  if (!graph.nodes.some((node) => node.type === "output"))
    issues.push("Output 노드를 추가하세요.");
  if (!Object.keys(graph.outputs).length)
    issues.push("최종 출력 이름과 단위를 선언하세요.");
  const ids = new Set(graph.nodes.map((node) => node.id));
  if (ids.size !== graph.nodes.length) issues.push("노드 ID가 중복됩니다.");
  if (graph.edges.some((edge) => !ids.has(edge.from) || !ids.has(edge.to)))
    issues.push("연결의 대상 노드가 없습니다.");
  for (const node of graph.nodes) {
    for (const branch of branches(node)) {
      if (
        graph.edges.filter(
          (edge) => edge.from === node.id && edge.branch === branch,
        ).length !== 1
      )
        issues.push(`${node.id}: ${branch} 연결이 필요합니다.`);
    }
    if (
      node.type === "output" &&
      Object.keys(graph.outputs).some((key) => !node.values[key])
    )
      issues.push(`${node.id}: 최종 출력 값을 지정하세요.`);
    if (node.type === "require_input" && !graph.inputs[node.key])
      issues.push(`${node.id}: 업무 선택 입력을 지정하세요.`);
  }
  const active = new Set<string>(),
    done = new Set<string>();
  const cycle = (id: string): boolean => {
    if (active.has(id)) return true;
    if (done.has(id)) return false;
    active.add(id);
    if (
      graph.edges
        .filter((edge) => edge.from === id)
        .some((edge) => cycle(edge.to))
    )
      return true;
    active.delete(id);
    done.add(id);
    return false;
  };
  if (graph.nodes.some((node) => cycle(node.id)))
    issues.push("순환 연결은 실행할 수 없습니다.");
  const walk = (item: unknown) => {
    if (!item || typeof item !== "object") return;
    const value = item as Record<string, unknown>;
    if (typeof value.node === "string" && Array.isArray(value.path)) {
      const source = graph.nodes.find((node) => node.id === value.node);
      if (!source || !nodePorts(source, graph)[value.path.join(".")])
        issues.push(
          `${value.node}.${value.path.join(".")}: 참조 또는 출력 단위를 확인하세요.`,
        );
    }
    Object.values(value).forEach(walk);
  };
  graph.nodes.forEach(walk);
  return [...new Set(issues)];
}
