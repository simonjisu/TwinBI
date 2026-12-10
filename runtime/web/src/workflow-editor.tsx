import { useEffect, useRef, useState } from "react";
import {
  ReactFlow,
  Background,
  Controls,
  Handle,
  Position,
  type Node,
  type NodeProps,
  type Connection,
  applyNodeChanges,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import type { CanonicalState, LocalSession, SourceItem } from "./main";
import {
  blankGraph,
  branches,
  connect,
  hints,
  identifier,
  newNode,
  nodeLabel,
  PORTS,
  predicate,
  references,
  removeNodes,
  textValue,
  TYPES,
  unsupportedGraph,
  type Graph,
  type Predicate,
  type Spec,
  type Value,
} from "./workflow-graph";
import "./workflow-editor.css";

type Request = <T>(url: string, init?: RequestInit) => Promise<T>;
type Definition = {
  definition_id: string;
  draft_revision: number;
  draft_hash: string;
  graph_json: Graph;
  versions?: Version[];
};
type Version = {
  version_id: string;
  version: number;
  graph_hash: string;
  graph_json: Graph;
  test_run_id: string;
  published_at: string;
};
type Activation = {
  activation_id: string;
  definition_id: string;
  version_id: string;
  revision: number;
  active: boolean;
  dataset_id: string;
};
type CatalogFunction = {
  server_id: string;
  tool_name: string;
  revision: string;
  approved: boolean;
  available: boolean;
  eligibility: { eligible: boolean; reason: string };
  descriptor: {
    tool: {
      title?: string;
      description?: string;
      inputSchema: unknown;
      outputSchema: unknown;
    };
    hierarchy: string[];
    aliases: string[];
    semantics: unknown;
  };
};
type Run = {
  run_id: string;
  definition_id: string;
  version_id: string | null;
  activation_id: string | null;
  mode: string;
  graph_hash: string;
  graph_json: Graph;
  scope_json: {
    state: CanonicalState;
    draft_revision?: number;
    approval: unknown;
  };
  inputs_json: Record<string, string>;
  status: string;
  revision: number;
  cursor: string | null;
  segment_in_progress: boolean;
  status_basis: string;
  error: string | null;
  output_json: unknown;
  budget: Record<string, unknown>;
  segment_json: unknown;
  retry_of: string | null;
  nodes: {
    node_id: string;
    status: string;
    input_json: unknown;
    output_json: unknown;
    error: string | null;
    mcp_run_id: string | null;
  }[];
};
type Props = {
  session: LocalSession;
  sources: SourceItem[];
  state: CanonicalState | null;
  request: Request;
  onDirtyChange: (dirty: boolean) => void;
};
type FlowNode = Node<{ spec: Spec }, "workflow">;
const labels: Record<Spec["type"], string> = {
  input: "시작 / Input",
  mcp_call: "MCP 함수",
  condition: "조건 / Condition",
  require_input: "업무 선택 / Require input",
  output: "결과 / Output",
};
const done = (run: Run) =>
  ["succeeded", "failed", "cancelled", "recovery_required"].includes(
    run.status,
  );
const post = (body: unknown): RequestInit => ({
  method: "POST",
  body: JSON.stringify(body),
});
const clone = <T,>(value: T): T => structuredClone(value);
// A confirmed same-page navigation must not ask again after logout has mutated the session.
let exitConfirmed = false;
export function confirmWorkflowExit(confirmed: boolean) {
  exitConfirmed = confirmed;
}
function query(key: string, value: string | null) {
  const url = new URL(location.href);
  if (value) url.searchParams.set(key, value);
  else url.searchParams.delete(key);
  history.replaceState(null, "", url);
}
function errorText(error: unknown): string {
  const status = (error as { status?: number })?.status;
  const message = error instanceof Error ? error.message : "요청 실패";
  if (status === 401 || status === 403)
    return `세션 또는 권한을 확인하세요. 이 화면을 새로 열어 복구하세요. (${message})`;
  if (status === 404)
    return `이 세션에서 해당 항목을 찾을 수 없습니다. 다른 실행으로 자동 전환하지 않았습니다. (${message})`;
  if (status === 409)
    return `다른 요청으로 상태가 변경되었습니다. 저장된 상태를 다시 조회하세요. 덮어쓰지 않았습니다. (${message})`;
  return message;
}
function StateLabel({ state }: { state: CanonicalState | null }) {
  if (!state) return <span>관찰된 상태 없음</span>;
  return (
    <span>
      BI #{state.superset_dashboard_id} · revision {state.revision} ·{" "}
      {state.filters
        .map((filter) => `${filter.column}: ${filter.values.join(", ")}`)
        .join(" / ") || "필터 없음"}{" "}
      · {state.active_tabs.join(", ") || "탭 없음"}
    </span>
  );
}
function Details({ title, value }: { title: string; value: unknown }) {
  return (
    <details>
      <summary>{title}</summary>
      <pre>{JSON.stringify(value, null, 2)}</pre>
    </details>
  );
}
function EvidenceSummary({ value }: { value: unknown }) {
  const names: Record<string, string> = {
    quantity: "수량 (ea)",
    revenue: "매출 (KRW)",
    cogs: "매출원가 (KRW)",
    gross_profit: "매출총이익 (KRW)",
    margin_rate: "마진율 (ratio)",
    unit_cost: "단위원가 (KRW/ea)",
    target_profit: "목표 이익 (KRW)",
    target_gap: "목표 차이 (KRW)",
    profit_gap: "목표 차이 (KRW)",
    margin_gap_percentage_points: "마진 차이 (pp)",
    target_margin: "목표 마진 (ratio)",
    comparison_status: "전월 비교 상태",
    status: "판정",
    value: "판단 / 선택 값",
    products: "상품",
    current_month: "기준 월",
    comparison_month: "비교 월",
    summary_run_id: "사용한 원가 요약 Run",
  };
  if (!value || typeof value !== "object") return null;
  const object = value as Record<string, unknown>;
  const result =
    object.result && typeof object.result === "object"
      ? (object.result as Record<string, unknown>)
      : object;
  const rows = (values: Record<string, unknown>) =>
    Object.entries(values)
      .filter(([key]) => names[key])
      .map(([key, item]) => (
        <div key={key}>
          <dt>{names[key]}</dt>
          <dd>
            {item == null
              ? "계산 불가"
              : Array.isArray(item)
                ? item.join(", ")
                : String(item)}
          </dd>
        </div>
      ));
  return (
    <div className="wf-evidence">
      <dl>{rows(result)}</dl>
      {["current", "comparison"].map((period) =>
        result[period] && typeof result[period] === "object" ? (
          <section key={period}>
            <h4>{period === "current" ? "기준 월" : "전월"}</h4>
            <dl>{rows(result[period] as Record<string, unknown>)}</dl>
          </section>
        ) : null,
      )}
    </div>
  );
}
function FlowCard({ data, selected }: NodeProps<FlowNode>) {
  return (
    <div className={`wf-node ${selected ? "selected" : ""}`}>
      {data.spec.type !== "input" && (
        <Handle type="target" position={Position.Top} id="in" />
      )}
      <strong>{nodeLabel(data.spec)}</strong>
      <small>{data.spec.id}</small>
      {branches(data.spec).map((branch, index, all) => (
        <Handle
          key={branch}
          type="source"
          position={Position.Bottom}
          id={branch}
          style={{ left: `${((index + 1) / (all.length + 1)) * 100}%` }}
          aria-label={`${data.spec.id} ${branch} 연결`}
        >
          <span className="wf-handle-label">{branch}</span>
        </Handle>
      ))}
    </div>
  );
}
const nodeTypes = { workflow: FlowCard };

function ValueField({
  label,
  value,
  onChange,
  graph,
  nodeId,
  expected,
}: {
  label: string;
  value: Value;
  onChange: (value: Value) => void;
  graph: Graph;
  nodeId: string;
  expected?: string;
}) {
  const refs = references(graph, nodeId, expected);
  const refValue =
    "node" in value ? `${value.node}:${value.path.join(".")}` : "";
  const literalTypes = TYPES.filter(
    (type) =>
      type === "text" ||
      type === "bool" ||
      (type.startsWith("decimal:") && !type.endsWith("?")),
  );
  return (
    <fieldset className="wf-value">
      <legend>
        {label}
        {expected ? ` · ${expected}` : ""}
      </legend>
      <label>
        값의 출처
        <select
          aria-label="값의 출처"
          value={"node" in value ? "reference" : "literal"}
          onChange={(event) =>
            onChange(
              event.target.value === "reference"
                ? { node: refs[0]?.node ?? "", path: refs[0]?.path ?? [] }
                : {
                    literal: expected === "bool" ? false : "",
                    type: literalTypes.includes(expected ?? "")
                      ? expected!
                      : "text",
                  },
            )
          }
        >
          <option value="reference">앞선 노드의 출력</option>
          <option value="literal">직접 입력한 상수</option>
        </select>
      </label>
      {"node" in value ? (
        <label>
          출력 참조
          <select
            aria-label="출력 참조"
            value={refValue}
            onChange={(event) => {
              const [node, path] = event.target.value.split(":");
              onChange({ node, path: path ? path.split(".") : [] });
            }}
          >
            <option value="">참조를 선택하세요</option>
            {refValue &&
              !refs.some(
                (ref) => `${ref.node}:${ref.path.join(".")}` === refValue,
              ) && (
                <option value={refValue}>
                  {refValue} · 연결 또는 단위 확인 필요
                </option>
              )}
            {refs.map((ref) => (
              <option
                key={`${ref.node}:${ref.path.join(".")}`}
                value={`${ref.node}:${ref.path.join(".")}`}
              >
                {nodeLabel(graph.nodes.find((node) => node.id === ref.node)!)} [
                {ref.node.slice(-6)}] → {ref.path.join(".")} ({ref.type})
              </option>
            ))}
          </select>
        </label>
      ) : (
        <div className="wf-row">
          <label>
            상수 타입
            <select
              value={value.type}
              onChange={(event) =>
                onChange({
                  literal: event.target.value === "bool" ? false : "",
                  type: event.target.value,
                })
              }
            >
              {literalTypes.map((type) => (
                <option key={type}>{type}</option>
              ))}
            </select>
          </label>
          <label>
            상수 값
            {value.type === "bool" ? (
              <select
                value={String(value.literal)}
                onChange={(event) =>
                  onChange({ ...value, literal: event.target.value === "true" })
                }
              >
                <option>false</option>
                <option>true</option>
              </select>
            ) : (
              <input
                maxLength={256}
                value={String(value.literal)}
                onChange={(event) =>
                  onChange({ ...value, literal: event.target.value })
                }
              />
            )}
          </label>
        </div>
      )}
    </fieldset>
  );
}
function PredicateField({
  value,
  onChange,
  graph,
  nodeId,
  depth = 0,
}: {
  value: Predicate;
  onChange: (value: Predicate) => void;
  graph: Graph;
  nodeId: string;
  depth?: number;
}) {
  return (
    <fieldset className="wf-predicate">
      <legend>조건 {depth + 1}</legend>
      <label>
        연산
        <select
          value={value.op}
          onChange={(event) => {
            const op = event.target.value as Predicate["op"];
            if (op === "and" || op === "or")
              onChange({ op, items: [predicate()] });
            else if (op === "exists")
              onChange({
                op,
                value: "left" in value ? value.left : textValue(),
              });
            else
              onChange({
                op,
                left:
                  "value" in value
                    ? value.value
                    : "left" in value
                      ? value.left
                      : textValue(),
                right: "right" in value ? value.right : textValue(),
              });
          }}
        >
          <option value="exists">exists · 계산 가능한 값이 있는가</option>
          <option value="eq">eq · 같음</option>
          <option value="ne">ne · 다름</option>
          <option value="lt">lt · 미만</option>
          <option value="le">le · 이하</option>
          <option value="gt">gt · 초과</option>
          <option value="ge">ge · 이상</option>
          {depth < 4 && (
            <>
              <option value="and">and · 모두</option>
              <option value="or">or · 하나 이상</option>
            </>
          )}
        </select>
      </label>
      {"items" in value ? (
        <>
          {value.items.map((item, index) => (
            <div key={index}>
              <PredicateField
                value={item}
                graph={graph}
                nodeId={nodeId}
                depth={depth + 1}
                onChange={(next) =>
                  onChange({
                    ...value,
                    items: value.items.map((old, i) =>
                      i === index ? next : old,
                    ),
                  })
                }
              />
              <button
                type="button"
                disabled={value.items.length === 1}
                onClick={() =>
                  onChange({
                    ...value,
                    items: value.items.filter((_, i) => i !== index),
                  })
                }
              >
                조건 {index + 1} 제거
              </button>
            </div>
          ))}
          <button
            type="button"
            disabled={value.items.length >= 4}
            onClick={() =>
              onChange({ ...value, items: [...value.items, predicate()] })
            }
          >
            하위 조건 추가
          </button>
        </>
      ) : "value" in value ? (
        <ValueField
          label="검사할 값"
          value={value.value}
          onChange={(next) => onChange({ ...value, value: next })}
          graph={graph}
          nodeId={nodeId}
        />
      ) : (
        <>
          <ValueField
            label="왼쪽 값"
            value={value.left}
            onChange={(left) => onChange({ ...value, left })}
            graph={graph}
            nodeId={nodeId}
          />
          <ValueField
            label="오른쪽 값"
            value={value.right}
            onChange={(right) => onChange({ ...value, right })}
            graph={graph}
            nodeId={nodeId}
          />
        </>
      )}
      <p className="wf-hint">
        단위가 같은 값만 비교합니다. null 비교는 실패하며 정상(false)으로
        처리하지 않습니다. exists로 계산 불가 분기를 먼저 설계하세요.
      </p>
    </fieldset>
  );
}

function ContractForm({
  graph,
  change,
}: {
  graph: Graph;
  change: (graph: Graph) => void;
}) {
  const [inputName, setInputName] = useState("");
  const [choices, setChoices] = useState("");
  const [outputName, setOutputName] = useState("");
  const [outputType, setOutputType] = useState("decimal:KRW");
  return (
    <details className="wf-panel">
      <summary>1. 목적과 입출력 계약 편집 · {graph.name}</summary>
      <div className="wf-row">
        <label>
          이름
          <input
            value={graph.name}
            onChange={(event) => change({ ...graph, name: event.target.value })}
          />
        </label>
        <label>
          업무 종류
          <select
            value={graph.kind}
            onChange={(event) => {
              const kind = event.target.value as Graph["kind"];
              change({
                ...graph,
                kind,
                policy: kind === "cost" ? "hanbit_cost_v1" : null,
              });
            }}
          >
            <option value="cost">상품 원가</option>
            <option value="region">지역 매출</option>
            <option value="native">도구 없는 업무 분기</option>
          </select>
        </label>
      </div>
      <label>
        목적
        <input
          value={graph.purpose}
          onChange={(event) =>
            change({ ...graph, purpose: event.target.value })
          }
        />
      </label>
      <p>
        정책: {graph.policy ?? "없음"} · 식별자: 영문 소문자로 시작,
        소문자/숫자/밑줄
      </p>
      <details>
        <summary>업무 선택 입력과 최종 출력 편집</summary>
        <h3>업무 선택 입력</h3>
        <p>
          Require input에서 기다릴 선택지입니다. 초기 실행에서는 비워 둘 수
          있습니다.
        </p>
        {Object.entries(graph.inputs).map(([key, values]) => (
          <div className="wf-row" key={key}>
            <label>
              {key} 선택지 (쉼표 구분)
              <input
                value={values.join(",")}
                onChange={(event) =>
                  change({
                    ...graph,
                    inputs: {
                      ...graph.inputs,
                      [key]: event.target.value
                        .split(",")
                        .map((item) => item.trim()),
                    },
                  })
                }
              />
            </label>
            <button
              type="button"
              onClick={() => {
                if (
                  !confirm(
                    `${key} 입력을 삭제합니까? 이를 참조하는 노드를 수정해야 합니다.`,
                  )
                )
                  return;
                const inputs = { ...graph.inputs };
                delete inputs[key];
                change({ ...graph, inputs });
              }}
            >
              입력 삭제
            </button>
          </div>
        ))}
        <div className="wf-row">
          <label>
            새 입력 이름
            <input
              value={inputName}
              onChange={(event) => setInputName(event.target.value)}
              placeholder="review"
            />
          </label>
          <label>
            새 선택지
            <input
              value={choices}
              onChange={(event) => setChoices(event.target.value)}
              placeholder="investigate,accept"
            />
          </label>
          <button
            type="button"
            disabled={!inputName || inputName in graph.inputs || !choices}
            onClick={() => {
              change({
                ...graph,
                inputs: {
                  ...graph.inputs,
                  [inputName]: choices.split(",").map((value) => value.trim()),
                },
              });
              setInputName("");
              setChoices("");
            }}
          >
            입력 추가
          </button>
        </div>
        <h3>최종 출력</h3>
        {Object.entries(graph.outputs).map(([key, type]) => (
          <div className="wf-row" key={key}>
            <label>
              {key}
              <select
                value={type}
                onChange={(event) =>
                  change({
                    ...graph,
                    outputs: { ...graph.outputs, [key]: event.target.value },
                  })
                }
              >
                {TYPES.map((item) => (
                  <option key={item}>{item}</option>
                ))}
              </select>
            </label>
            <button
              type="button"
              onClick={() => {
                if (!confirm(`${key} 출력 선언과 각 Output 값을 삭제합니까?`))
                  return;
                const outputs = { ...graph.outputs };
                delete outputs[key];
                change({
                  ...graph,
                  outputs,
                  nodes: graph.nodes.map((node) => {
                    if (node.type !== "output") return node;
                    const values = { ...node.values };
                    delete values[key];
                    return { ...node, values };
                  }),
                });
              }}
            >
              출력 삭제
            </button>
          </div>
        ))}
        <div className="wf-row">
          <label>
            새 출력 이름
            <input
              value={outputName}
              onChange={(event) => setOutputName(event.target.value)}
              placeholder="gross_profit"
            />
          </label>
          <label>
            새 출력 타입
            <select
              value={outputType}
              onChange={(event) => setOutputType(event.target.value)}
            >
              {TYPES.map((type) => (
                <option key={type}>{type}</option>
              ))}
            </select>
          </label>
          <button
            type="button"
            disabled={!outputName || outputName in graph.outputs}
            onClick={() => {
              change({
                ...graph,
                outputs: { ...graph.outputs, [outputName]: outputType },
              });
              setOutputName("");
            }}
          >
            출력 추가
          </button>
        </div>
      </details>
    </details>
  );
}

export function WorkflowEditor({
  session,
  sources,
  state,
  request,
  onDirtyChange,
}: Props) {
  const base = `/api/workspaces/${session.workspace_id}`;
  const runBase = `${base}/sessions/${session.session_id}/dashboards/${session.dashboard?.superset_dashboard_id}/graph-runs`;
  const [definitions, setDefinitions] = useState<Definition[]>([]);
  const [definition, setDefinition] = useState<Definition | null>(null);
  const [graph, setGraph] = useState<Graph>(blankGraph);
  const [selected, setSelected] = useState<string>("input");
  const [positions, setPositions] = useState<
    Record<string, { x: number; y: number }>
  >({});
  const [measurements, setMeasurements] = useState<
    Record<string, { width?: number; height?: number }>
  >({});
  const [dataset, setDataset] = useState(
    () => new URLSearchParams(location.search).get("dataset") ?? "",
  );
  const [functions, setFunctions] = useState<CatalogFunction[]>([]);
  const [hierarchies, setHierarchies] = useState<string[]>([]);
  const [search, setSearch] = useState("");
  const [category, setCategory] = useState("");
  const [catalogError, setCatalogError] = useState("");
  const [activations, setActivations] = useState<Activation[]>([]);
  const [versionId, setVersionId] = useState("");
  const [historyRuns, setHistoryRuns] = useState<Run[]>([]);
  const [run, setRun] = useState<Run | null>(null);
  const [testRun, setTestRun] = useState<Run | null>(null);
  const [inputs, setInputs] = useState<Record<string, string>>({});
  const [publishedInputs, setPublishedInputs] = useState<
    Record<string, string>
  >({});
  const [resumeChoice, setResumeChoice] = useState("");
  const [runUncertain, setRunUncertain] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [working, setBusy] = useState(false);
  const busy = working || cancelling;
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [uncertain, setUncertain] = useState<{
    path: string;
    body: unknown;
  } | null>(null);
  const inFlight = useRef(false);
  const cancelInFlight = useRef(false);
  const runRequestEpoch = useRef(0);
  const datasetRef = useRef(dataset);
  const activationRead = useRef(0);
  datasetRef.current = dataset;
  const graphDirty = definition
    ? JSON.stringify(graph) !== JSON.stringify(definition.graph_json)
    : JSON.stringify(graph) !== JSON.stringify(blankGraph());
  const dirty = graphDirty || !!uncertain;
  const selectedNode = graph.nodes.find((node) => node.id === selected);
  const selectedVersion = definition?.versions?.find(
    (version) => version.version_id === versionId,
  );
  const active = activations.find(
    (item) =>
      item.active &&
      item.dataset_id === dataset &&
      item.definition_id === definition?.definition_id,
  );
  const activeVersion = definition?.versions?.find(
    (version) => version.version_id === active?.version_id,
  );
  const validTest =
    testRun?.status === "succeeded" &&
    testRun.mode === "draft" &&
    testRun.definition_id === definition?.definition_id &&
    testRun.graph_hash === definition.draft_hash &&
    testRun.scope_json.draft_revision === definition.draft_revision &&
    !graphDirty;
  const change = (next: Graph) => {
    if (busy || uncertain) return;
    setGraph(next);
    setNotice("");
  };
  const updateNode = (node: Spec) =>
    change({
      ...graph,
      nodes: graph.nodes.map((old) => (old.id === node.id ? node : old)),
    });
  const canLeave = () =>
    !dirty ||
    confirm(
      "저장하지 않은 편집 또는 결과 미확인 요청이 있습니다. 버리고 이동합니까?",
    );

  useEffect(() => {
    onDirtyChange(dirty);
    const warn = (event: BeforeUnloadEvent) => {
      if (dirty && !exitConfirmed) {
        event.preventDefault();
        event.returnValue = "";
      }
    };
    window.addEventListener("beforeunload", warn);
    return () => {
      window.removeEventListener("beforeunload", warn);
      onDirtyChange(false);
    };
  }, [dirty, onDirtyChange]);

  const loadDefinitions = async () => {
    const result = await request<{ definitions: Definition[] }>(
      `${base}/workflow-definitions`,
    );
    setDefinitions(result.definitions);
  };
  const loadDefinition = async (id: string) => {
    const next = await request<Definition>(
      `${base}/workflow-definitions/${id}`,
    );
    const unsupported = unsupportedGraph(next.graph_json);
    if (unsupported) throw new Error(unsupported);
    setDefinition(next);
    setGraph(clone(next.graph_json));
    setSelected(next.graph_json.nodes[0]?.id ?? "");
    setPositions({});
    setVersionId("");
    setTestRun(null);
    setInputs({});
    query("definition", id);
  };
  const loadHistory = async () => {
    if (!session.dashboard) return;
    const result = await request<{ runs: Run[] }>(runBase);
    setHistoryRuns(result.runs);
  };
  const loadActivations = async () => {
    const generation = ++activationRead.current;
    if (!dataset) {
      setActivations([]);
      return;
    }
    const result = await request<{ activations: Activation[] }>(
      `${base}/datasets/${dataset}/workflow-version-activations`,
    );
    if (generation === activationRead.current && datasetRef.current === dataset) setActivations(result.activations);
  };
  const selectRun = (next: Run) => {
    setRun(next);
    setResumeChoice("");
    setRunUncertain(false);
    query("run", next.run_id);
    if (next.mode === "draft" && next.status === "succeeded") setTestRun(next);
  };
  async function operation(action: () => Promise<void>) {
    if (inFlight.current || cancelInFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await action();
    } catch (cause) {
      setError(errorText(cause));
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }
  useEffect(() => {
    void operation(async () => {
      await loadDefinitions();
      await loadHistory();
      const queryValues = new URLSearchParams(location.search);
      const definitionId = queryValues.get("definition");
      if (definitionId) await loadDefinition(definitionId);
      const runId = queryValues.get("run");
      if (runId && session.dashboard)
        selectRun(await request<Run>(`${runBase}/${runId}`));
    });
  }, [base, runBase]);
  useEffect(() => {
    setActivations([]);
    void loadActivations().catch((cause) => setError(errorText(cause)));
  }, [dataset]);
  useEffect(() => {
    setPublishedInputs({});
  }, [active?.activation_id, active?.version_id]);
  useEffect(() => {
    let stale = false;
    const timer = window.setTimeout(() => {
      const params = new URLSearchParams({ q: search, category });
      if (dataset) params.set("dataset_id", dataset);
      void request<{ functions: CatalogFunction[] }>(
        `${base}/functions?${params}`,
      )
        .then((result) => {
          if (!stale) {
            setFunctions(result.functions);
            setHierarchies((previous) => [
              ...new Set([
                ...previous,
                ...result.functions.flatMap(
                  (fn) => fn.descriptor.hierarchy ?? [],
                ),
              ]),
            ]);
            setCatalogError("");
          }
        })
        .catch((cause) => {
          if (!stale) {
            setFunctions([]);
            setCatalogError(errorText(cause));
          }
        });
    }, 180);
    return () => {
      stale = true;
      clearTimeout(timer);
    };
  }, [base, dataset, search, category]);

  const addNode = (node: Spec) => {
    change({ ...graph, nodes: [...graph.nodes, node] });
    setSelected(node.id);
  };
  const wire = (from: string, to: string, branch: string) => {
    const previous = graph.edges.find(
      (edge) => edge.from === from && edge.branch === branch,
    );
    if (previous?.to === to) return;
    if (
      previous &&
      !confirm(
        `${from} ${branch}: ${previous.to} 연결을 ${to || "없음"}으로 변경합니까?`,
      )
    )
      return;
    change(
      to
        ? connect(graph, from, to, branch)
        : { ...graph, edges: graph.edges.filter((edge) => edge !== previous) },
    );
  };
  const onConnect = (connection: Connection) => {
    const source = graph.nodes.find((node) => node.id === connection.source);
    if (
      source &&
      connection.target &&
      connection.sourceHandle &&
      branches(source).includes(connection.sourceHandle)
    )
      wire(source.id, connection.target, connection.sourceHandle);
  };
  const flowNodes: FlowNode[] = graph.nodes.map((spec, index) => ({
    id: spec.id,
    type: "workflow",
    data: { spec },
    position: positions[spec.id] ?? {
      x: (index % 3) * 270,
      y: Math.floor(index / 3) * 160,
    },
    measured: measurements[spec.id],
    selected: selected === spec.id,
  }));
  const save = () =>
    operation(async () => {
      let next: Definition;
      try {
        next = await request<Definition>(
          `${base}/workflow-definitions${definition ? `/${definition.definition_id}` : ""}`,
          {
            method: definition ? "PUT" : "POST",
            body: JSON.stringify({
              graph,
              ...(definition
                ? { expected_revision: definition.draft_revision }
                : {}),
            }),
          },
        );
      } catch (cause) {
        setNotice(
          "저장 응답이 실패했거나 유실되었을 수 있습니다. 자동으로 다시 저장하지 않습니다. 목록 새로 조회로 저장된 결과를 확인하세요.",
        );
        throw cause;
      }
      setDefinition({ ...next, versions: definition?.versions ?? [] });
      setGraph(clone(next.graph_json));
      setTestRun(null);
      query("definition", next.definition_id);
      await loadDefinitions();
      setNotice(`서버 검증 및 draft revision ${next.draft_revision} 저장 완료`);
    });
  const start = async (path: string, body: unknown) => {
    setUncertain({ path, body });
    try {
      const next = await request<Run>(path, post(body));
      selectRun(next);
      setUncertain(null);
      await loadHistory();
    } catch (cause) {
      const status = (cause as { status?: number })?.status;
      if (status && status >= 400 && status < 500) setUncertain(null);
      throw cause;
    }
  };
  const runAction = (action: "advance" | "resume" | "cancel") =>
    operation(async () => {
      if (!run) return;
      const epoch = ++runRequestEpoch.current;
      const waiting = run.graph_json.nodes.find(
        (node) => node.id === run.cursor,
      );
      const body = {
        expected_revision: run.revision,
        ...(action === "resume" && waiting?.type === "require_input"
          ? { values: { [waiting.key]: resumeChoice } }
          : {}),
      };
      try {
        const next = await request<Run>(
          `${runBase}/${run.run_id}/${action}`,
          post(body),
        );
        if (epoch === runRequestEpoch.current) {
          selectRun(next);
          setRunUncertain(false);
        }
        await loadHistory();
      } catch (cause) {
        if (epoch === runRequestEpoch.current) {
          setRunUncertain(true);
          setNotice(
            "요청 결과를 확정하지 않았습니다. 실행 상태 조회 후 다음 작업을 선택하세요.",
          );
          throw cause;
        }
      }
    });
  const cancelRun = async () => {
    if (!run || cancelInFlight.current) return;
    cancelInFlight.current = true;
    // Cancellation is independent of the segment HTTP request. Fence its late response.
    const epoch = ++runRequestEpoch.current;
    setCancelling(true);
    setError("");
    try {
      const latest = await request<Run>(`${runBase}/${run.run_id}`);
      if (done(latest)) {
        if (epoch === runRequestEpoch.current) selectRun(latest);
        return;
      }
      const cancelled = await request<Run>(
        `${runBase}/${run.run_id}/cancel`,
        post({ expected_revision: latest.revision }),
      );
      if (epoch === runRequestEpoch.current) selectRun(cancelled);
      await loadHistory();
    } catch (cause) {
      setRunUncertain(true);
      setError(errorText(cause));
    } finally {
      cancelInFlight.current = false;
      setCancelling(false);
    }
  };
  const localHints = hints(graph);

  return (
    <section className="workflow-editor" aria-label="Workflow editor">
      <div className="wf-panel wf-toolbar">
        <label>
          저장된 Workflow
          <select
            aria-label="저장된 Workflow"
            value={definition?.definition_id ?? ""}
            disabled={busy || !!uncertain}
            onChange={(event) => {
              if (!canLeave()) return;
              const id = event.target.value;
              if (id) void operation(() => loadDefinition(id));
              else {
                setDefinition(null);
                setGraph(blankGraph());
                setSelected("input");
                setPositions({});
                setVersionId("");
                setTestRun(null);
                query("definition", null);
              }
            }}
          >
            <option value="">새 Workflow 작성</option>
            {definitions.map((item) => (
              <option key={item.definition_id} value={item.definition_id}>
                {item.graph_json.name} · draft r{item.draft_revision}
              </option>
            ))}
          </select>
        </label>
        <label>
          실행할 Dataset
          <select
            aria-label="실행할 Dataset"
            value={dataset}
            disabled={busy || !!uncertain}
            onChange={(event) => {
              setDataset(event.target.value);
              query("dataset", event.target.value);
              setNotice(
                "Dataset이 바뀌었습니다. 이 BI와의 binding은 서버가 다시 검증합니다. 이전 테스트·실행의 범위는 바뀌지 않습니다.",
              );
            }}
          >
            <option value="">명시적으로 선택하세요</option>
            {dataset &&
              !sources.some(
                (source) => source.dataset?.dataset_id === dataset,
              ) && (
                <option value={dataset}>
                  접근할 수 없는 dataset · 다시 선택 필요
                </option>
              )}
            {sources
              .filter((source) => source.dataset)
              .map((source) => (
                <option
                  key={source.dataset!.dataset_id}
                  value={source.dataset!.dataset_id}
                >
                  {source.name} · {source.dataset!.schema}.
                  {source.dataset!.table}
                </option>
              ))}
          </select>
        </label>
        <strong className={graphDirty ? "bad" : "good"}>
          {graphDirty
            ? "로컬 미저장"
            : definition
              ? `저장됨 · r${definition.draft_revision}`
              : "새 초안"}
        </strong>
        <button
          type="button"
          disabled={busy || !!uncertain}
          onClick={() =>
            void operation(async () => {
              await loadDefinitions();
              await loadHistory();
              await loadActivations();
              setNotice(
                "목록을 조회했습니다. 실행하거나 로컬 편집을 덮어쓰지 않았습니다.",
              );
            })
          }
        >
          목록 새로 조회
        </button>
      </div>
      {error && (
        <p className="wf-error" role="alert">
          {error}
        </p>
      )}
      {notice && (
        <p className="wf-notice" role="status">
          {notice}
        </p>
      )}
      {uncertain && (
        <section className="wf-panel wf-warning">
          <h3>시작 요청의 결과 미확인</h3>
          <p>
            새 실행을 만들지 마세요. 동일 UUID와 본문으로 다시 요청하면 같은
            저장된 실행을 반환합니다. 새로고침 전에 이 요청을 복구하세요.
          </p>
          <Details title="재시도할 요청 식별자" value={uncertain.body} />
          <button
            disabled={busy}
            onClick={() =>
              void operation(() => start(uncertain.path, uncertain.body))
            }
          >
            동일 요청으로 결과 복구
          </button>
        </section>
      )}
      <fieldset className="wf-editing" disabled={busy || !!uncertain}>
        <ContractForm graph={graph} change={change} />
        <div className="wf-workbench">
          <aside className="wf-panel wf-catalog">
            <h2>2. 함수 Pool</h2>
            <p>
              승인·사용 가능 여부와 dataset별 사전 조건입니다. 실행 시의 권한
              검증을 대신하지 않습니다.
            </p>
            <label>
              함수 검색
              <input
                aria-label="함수 검색"
                placeholder="원가, margin, 지역…"
                maxLength={200}
                value={search}
                onChange={(event) => setSearch(event.target.value)}
              />
            </label>
            <label>
              계층 경로
              <input
                value={category}
                maxLength={100}
                placeholder="cost"
                onChange={(event) => setCategory(event.target.value)}
              />
            </label>
            <nav className="wf-actions" aria-label="함수 계층 탐색">
              <button
                type="button"
                aria-pressed={!category}
                onClick={() => setCategory("")}
              >
                전체
              </button>
              {hierarchies.map((item) => (
                <button
                  type="button"
                  key={item}
                  aria-pressed={category === item}
                  onClick={() => setCategory(item)}
                >
                  {item}
                </button>
              ))}
            </nav>
            <button
              type="button"
              onClick={() =>
                void operation(async () => {
                  await request(`${base}/functions/refresh`, {
                    method: "POST",
                  });
                  const params = new URLSearchParams({ q: search, category });
                  if (dataset) params.set("dataset_id", dataset);
                  const result = await request<{
                    functions: CatalogFunction[];
                  }>(`${base}/functions?${params}`);
                  setFunctions(result.functions);
                  setNotice(
                    "함수 목록을 갱신했습니다. 배치한 노드의 revision은 변경하지 않았습니다.",
                  );
                })
              }
            >
              함수 목록 갱신
            </button>
            {catalogError && (
              <p role="alert" className="bad">
                {catalogError}
              </p>
            )}
            {!functions.length && (
              <p>
                검색 결과가 없습니다. 검색/계층을 지우거나 목록을 갱신하세요.
              </p>
            )}
            {functions.map((fn) => (
              <article
                className="wf-function"
                key={`${fn.server_id}:${fn.tool_name}`}
              >
                <small>{fn.descriptor.hierarchy?.join(" › ")}</small>
                <h3>{fn.descriptor.tool.title ?? fn.tool_name}</h3>
                <code>{fn.tool_name}</code>
                <p>{fn.descriptor.tool.description}</p>
                <p className={fn.approved && fn.available ? "good" : "bad"}>
                  {fn.approved ? "승인됨" : "미승인"} ·{" "}
                  {fn.available ? "사용 가능" : "사용 불가"}
                </p>
                <p>사전 조건: {fn.eligibility.reason}</p>
                <Details
                  title="입력 / 출력 schema · 단위 · revision"
                  value={{
                    revision: fn.revision,
                    input: fn.descriptor.tool.inputSchema,
                    output: fn.descriptor.tool.outputSchema,
                    semantics: fn.descriptor.semantics,
                    typed_port_hints: PORTS[fn.tool_name],
                  }}
                />
                <button
                  type="button"
                  disabled={
                    !fn.approved ||
                    !fn.available ||
                    !PORTS[fn.tool_name] ||
                    graph.nodes.length >= 20
                  }
                  onClick={() =>
                    addNode({
                      id: identifier("call"),
                      type: "mcp_call",
                      tool: {
                        server_id: fn.server_id,
                        tool_name: fn.tool_name,
                        revision: fn.revision,
                      },
                      arguments:
                        ["cost.compare_margin_target", "cost.compare_unit_cost_period"].includes(fn.tool_name)
                          ? { summary_run_id: { node: "", path: ["run_id"] } }
                          : {},
                    })
                  }
                >
                  함수 노드 추가
                </button>
              </article>
            ))}
          </aside>
          <section className="wf-panel wf-flow">
            <h2>3. 실행 흐름</h2>
            <p>
              연결점 두 개를 클릭하거나 아래 연결 폼을 사용하세요. 좌표는
              화면에만 존재하며 새로 열면 기본 배치로 돌아갑니다.
            </p>
            <div className="wf-actions">
              {(["input", "condition", "require_input", "output"] as const).map(
                (type) => (
                  <button
                    type="button"
                    key={type}
                    disabled={graph.nodes.length >= 20}
                    onClick={() => addNode(newNode(type))}
                  >
                    {labels[type]} 추가
                  </button>
                ),
              )}
            </div>
            <div className="wf-canvas" data-testid="workflow-canvas">
              <ReactFlow<FlowNode>
                nodes={flowNodes}
                edges={graph.edges.map((edge) => ({
                  id: edge.id,
                  source: edge.from,
                  target: edge.to,
                  sourceHandle: edge.branch,
                  targetHandle: "in",
                  label: edge.branch,
                }))}
                nodeTypes={nodeTypes}
                fitView
                onNodeClick={(_, node) => setSelected(node.id)}
                onConnect={onConnect}
                onNodesChange={(changes) => {
                  const moved = applyNodeChanges(
                    changes.filter(
                      (item) =>
                        item.type !== "remove" &&
                        item.type !== "add" &&
                        item.type !== "replace",
                    ),
                    flowNodes,
                  );
                  if (changes.some((item) => item.type === "position"))
                    setPositions(
                      Object.fromEntries(
                        moved.map((node) => [node.id, node.position]),
                      ),
                    );
                  if (changes.some((item) => item.type === "dimensions"))
                    setMeasurements(
                      Object.fromEntries(
                        moved.map((node) => [node.id, node.measured ?? {}]),
                      ),
                    );
                  const chosen = changes.find(
                    (item) => item.type === "select" && item.selected,
                  );
                  if (chosen && "id" in chosen) setSelected(chosen.id);
                }}
                nodesConnectable={!busy && !uncertain}
                onBeforeDelete={async ({ nodes, edges }) =>
                  !busy && !uncertain && confirm(
                    `${nodes.length}개 노드와 ${edges.length}개 연결을 삭제합니까? 참조하는 값은 직접 수정해야 합니다.`,
                  )
                }
                onDelete={({ nodes, edges }) => {
                  const next = removeNodes(
                    graph,
                    nodes.map((node) => node.id),
                  );
                  change({
                    ...next,
                    edges: next.edges.filter(
                      (edge) =>
                        !edges.some((deleted) => deleted.id === edge.id),
                    ),
                  });
                }}
                deleteKeyCode={busy || uncertain ? null : ["Backspace", "Delete"]}
              >
                <Background />
                <Controls />
              </ReactFlow>
            </div>
            <h3>키보드로 편집할 노드 목록</h3>
            <ol className="wf-node-list">
              {graph.nodes.map((node) => (
                <li key={node.id}>
                  <button
                    type="button"
                    aria-pressed={selected === node.id}
                    onClick={() => setSelected(node.id)}
                  >
                    {nodeLabel(node)} · {node.id.slice(-6)}
                  </button>
                  <button
                    type="button"
                    aria-label={`${node.id} 삭제`}
                    onClick={() => {
                      if (
                        confirm(
                          `${node.id}와 연결을 삭제합니까? 참조하는 값은 직접 수정해야 합니다.`,
                        )
                      )
                        change(removeNodes(graph, [node.id]));
                    }}
                  >
                    삭제
                  </button>
                </li>
              ))}
            </ol>
          </section>
          <aside className="wf-panel wf-inspector">
            <h2>4. 노드 설정</h2>
            {!selectedNode ? (
              <p>노드를 선택하세요.</p>
            ) : (
              <>
                <h3>{labels[selectedNode.type]}</h3>
                <p>
                  <code>{selectedNode.id}</code>
                </p>
                {selectedNode.type === "mcp_call" && (
                  <>
                    <p>{selectedNode.tool.tool_name}</p>
                    <Details
                      title="고정된 함수 revision"
                      value={selectedNode.tool}
                    />
                    {["cost.compare_margin_target", "cost.compare_unit_cost_period"].includes(selectedNode.tool.tool_name) && (
                      <ValueField
                        label="요약 실행 참조"
                        graph={graph}
                        nodeId={selectedNode.id}
                        expected="cost_summary_ref"
                        value={
                          selectedNode.arguments.summary_run_id ?? textValue()
                        }
                        onChange={(value) =>
                          updateNode({
                            ...selectedNode,
                            arguments: { summary_run_id: value },
                          })
                        }
                      />
                    )}
                    <p>
                      함수 revision 변경은 자동 적용하지 않습니다. 새 노드를
                      추가하고 연결·참조를 명시적으로 바꾸세요.
                    </p>
                  </>
                )}
                {selectedNode.type === "input" && (
                  <p>
                    선언한 업무 선택 값을 내보냅니다. 현재 BI 범위는 실행 시작
                    시 서버에서 별도로 고정합니다.
                  </p>
                )}
                {selectedNode.type === "condition" && (
                  <PredicateField
                    value={selectedNode.predicate}
                    onChange={(value) =>
                      updateNode({ ...selectedNode, predicate: value })
                    }
                    graph={graph}
                    nodeId={selectedNode.id}
                  />
                )}
                {selectedNode.type === "require_input" && (
                  <>
                    <label>
                      기다릴 입력
                      <select
                        value={selectedNode.key}
                        onChange={(event) =>
                          updateNode({
                            ...selectedNode,
                            key: event.target.value,
                          })
                        }
                      >
                        <option value="">선택하세요</option>
                        {Object.keys(graph.inputs).map((key) => (
                          <option key={key}>{key}</option>
                        ))}
                      </select>
                    </label>
                    <label>
                      사람에게 할 질문
                      <input
                        value={selectedNode.prompt}
                        onChange={(event) =>
                          updateNode({
                            ...selectedNode,
                            prompt: event.target.value,
                          })
                        }
                      />
                    </label>
                  </>
                )}
                {selectedNode.type === "output" && (
                  <>
                    {Object.entries(graph.outputs).map(([key, type]) => (
                      <ValueField
                        key={key}
                        label={key}
                        expected={type}
                        value={selectedNode.values[key] ?? textValue()}
                        onChange={(value) =>
                          updateNode({
                            ...selectedNode,
                            values: { ...selectedNode.values, [key]: value },
                          })
                        }
                        graph={graph}
                        nodeId={selectedNode.id}
                      />
                    ))}
                    {!Object.keys(graph.outputs).length && (
                      <p>위에서 최종 출력 이름과 타입을 먼저 선언하세요.</p>
                    )}
                  </>
                )}
                {branches(selectedNode).map((branch) => (
                  <label key={branch}>
                    {branch} 다음 노드
                    <select
                      aria-label={`${selectedNode.id} ${branch} 다음 노드`}
                      value={
                        graph.edges.find(
                          (edge) =>
                            edge.from === selectedNode.id &&
                            edge.branch === branch,
                        )?.to ?? ""
                      }
                      onChange={(event) =>
                        wire(selectedNode.id, event.target.value, branch)
                      }
                    >
                      <option value="">연결 없음</option>
                      {graph.nodes
                        .filter((node) => node.id !== selectedNode.id)
                        .map((node) => (
                          <option key={node.id} value={node.id}>
                            {nodeLabel(node)} · {node.id.slice(-6)}
                          </option>
                        ))}
                    </select>
                  </label>
                ))}
              </>
            )}
          </aside>
        </div>
      </fieldset>
      <section className="wf-panel">
        <h2>5. 저장 → 테스트 → 배포</h2>
        <details open={localHints.length > 0}>
          <summary>
            클라이언트 편집 힌트 ({localHints.length}) · 최종 승인은 서버 검증
          </summary>
          <ul>
            {localHints.map((hint) => (
              <li key={hint}>{hint}</li>
            ))}
          </ul>
        </details>
        <div className="wf-actions">
          <button disabled={busy || !!uncertain} onClick={() => void save()}>
            서버 검증 후 Draft 저장
          </button>
          <button
            disabled={busy || !definition || graphDirty || !!uncertain}
            onClick={() =>
              void operation(async () => {
                await request(
                  `${base}/workflow-definitions/${definition!.definition_id}/validate`,
                  { method: "POST" },
                );
                setNotice(
                  "저장된 draft 서버 검증 통과. 실행 테스트는 별도로 필요합니다.",
                );
              })
            }
          >
            저장된 Draft 검증
          </button>
          <button
            disabled={busy || !definition || !!uncertain}
            onClick={() => {
              if (canLeave())
                void operation(() => loadDefinition(definition!.definition_id));
            }}
          >
            서버 Draft 다시 열기
          </button>
        </div>
        <div className="wf-inputs">
          {Object.entries(graph.inputs).map(([key, choices]) => (
            <label key={key}>
              초기 {key}
              <select
                disabled={busy || !!uncertain}
                value={inputs[key] ?? ""}
                onChange={(event) => {
                  const next = { ...inputs };
                  if (event.target.value) next[key] = event.target.value;
                  else delete next[key];
                  setInputs(next);
                }}
              >
                <option value="">아직 답하지 않음</option>
                {choices.map((value) => (
                  <option key={value}>{value}</option>
                ))}
              </select>
            </label>
          ))}
        </div>
        <div className="wf-actions">
          <button
            disabled={
              busy ||
              !definition ||
              graphDirty ||
              !dataset ||
              !session.dashboard ||
              !!uncertain
            }
            onClick={() =>
              void operation(() =>
                start(runBase, {
                  mode: "draft",
                  definition_id: definition!.definition_id,
                  draft_revision: definition!.draft_revision,
                  dataset_id: dataset,
                  inputs,
                  idempotency_key: crypto.randomUUID(),
                }),
              )
            }
          >
            현재 BI로 Draft 테스트 시작
          </button>
          <button
            disabled={busy || !validTest || !!uncertain}
            onClick={() =>
              void operation(async () => {
                const version = await request<Version>(
                  `${base}/workflow-definitions/${definition!.definition_id}/publish`,
                  post({
                    expected_revision: definition!.draft_revision,
                    test_run_id: testRun!.run_id,
                    dashboard_id: session.dashboard!.superset_dashboard_id,
                  }),
                );
                const refreshed = await request<Definition>(
                  `${base}/workflow-definitions/${definition!.definition_id}`,
                );
                setDefinition(refreshed);
                setVersionId(version.version_id);
                setNotice(
                  `성공 테스트 ${testRun!.run_id}로 version ${version.version} 배포 완료. 활성화는 별도 작업입니다.`,
                );
              })
            }
          >
            이 성공 테스트로 Publish
          </button>
        </div>
        <p>
          테스트 시작은 범위와 실행을 생성합니다. 아래에서 계속 진행을 누를
          때마다 최대 MCP 함수 하나를 실행합니다. 성공 테스트:{" "}
          {validTest
            ? testRun!.run_id
            : "현재 저장된 draft에 맞는 성공 결과 없음"}
        </p>
        <Details title="현재 편집 Graph (읽기 전용)" value={graph} />
      </section>
      <section className="wf-panel">
        <h2>6. 배포 버전과 Dataset 활성화</h2>
        <label>
          읽기 전용 배포 버전
          <select
            value={versionId}
            disabled={busy || !!uncertain}
            onChange={(event) => setVersionId(event.target.value)}
          >
            <option value="">버전 선택</option>
            {definition?.versions?.map((version) => (
              <option key={version.version_id} value={version.version_id}>
                v{version.version} · {version.version_id}
              </option>
            ))}
          </select>
        </label>
        {selectedVersion && (
          <>
            <p>
              배포 시각: {selectedVersion.published_at} · 테스트{" "}
              {selectedVersion.test_run_id}
            </p>
            <Details
              title="변경할 수 없는 배포 Graph"
              value={selectedVersion.graph_json}
            />
            <button
              disabled={busy || !!uncertain}
              onClick={() => {
                if (
                  canLeave() &&
                  confirm(
                    `v${selectedVersion.version}를 현재 draft의 로컬 편집으로 복사합니까? 기존 배포 버전은 바뀌지 않습니다.`,
                  )
                )
                  change(clone(selectedVersion.graph_json));
              }}
            >
              이 버전에서 Draft 편집
            </button>
          </>
        )}
        <p>
          선택한 Dataset의 현재 활성 버전:{" "}
          {active
            ? `${active.version_id} · activation ${active.activation_id} · r${active.revision}`
            : "없음"}
        </p>
        {active && !activeVersion && (
          <p className="bad">
            활성 버전의 입력 계약이 현재 조회된 버전 목록에 없습니다. 최신 배포
            버전을 명시적으로 선택해 활성화하거나 기존 실행 이력을 확인하세요.
            현재 draft 입력으로 대신 실행하지 않습니다.
          </p>
        )}
        {activeVersion && (
          <div className="wf-inputs">
            {Object.entries(activeVersion.graph_json.inputs).map(
              ([key, choices]) => (
                <label key={key}>
                  활성 v{activeVersion.version} 초기 {key}
                  <select
                    disabled={busy || !!uncertain}
                    value={publishedInputs[key] ?? ""}
                    onChange={(event) => {
                      const next = { ...publishedInputs };
                      if (event.target.value) next[key] = event.target.value;
                      else delete next[key];
                      setPublishedInputs(next);
                    }}
                  >
                    <option value="">아직 답하지 않음</option>
                    {choices.map((value) => (
                      <option key={value}>{value}</option>
                    ))}
                  </select>
                </label>
              ),
            )}
          </div>
        )}
        <div className="wf-actions">
          <button
            disabled={
              busy ||
              !dataset ||
              !selectedVersion ||
              !session.dashboard ||
              !!uncertain
            }
            onClick={() => {
              if (
                !confirm(
                  `Dataset ${dataset}에 version ${versionId}를 활성화합니까?${active ? ` 기존 activation ${active.activation_id}를 교체합니다.` : ""}`,
                )
              )
                return;
              void operation(async () => {
                await request(
                  `${base}/datasets/${dataset}/workflow-version-activations`,
                  post({
                    version_id: versionId,
                    dashboard_id: session.dashboard!.superset_dashboard_id,
                  }),
                );
                await loadActivations();
                setNotice(
                  "선택한 버전을 활성화했습니다. 이전 실행 증거는 변경하지 않았습니다.",
                );
              });
            }}
          >
            선택한 버전 활성화
          </button>
          <button
            disabled={busy || !active || !!uncertain}
            onClick={() => {
              if (
                !active ||
                !confirm(
                  `activation ${active.activation_id} · r${active.revision}를 비활성화합니까?`,
                )
              )
                return;
              void operation(async () => {
                await request(
                  `${base}/workflow-version-activations/${active.activation_id}/deactivate`,
                  post({ expected_revision: active.revision }),
                );
                await loadActivations();
              });
            }}
          >
            현재 활성화 해제
          </button>
          <button
            disabled={
              busy ||
              !active ||
              !activeVersion ||
              !session.dashboard ||
              !!uncertain
            }
            onClick={() =>
              void operation(() =>
                start(runBase, {
                  mode: "published",
                  activation_id: active!.activation_id,
                  inputs: publishedInputs,
                  idempotency_key: crypto.randomUUID(),
                }),
              )
            }
          >
            활성 버전 실제 실행 시작
          </button>
        </div>
        <p>
          현재 편집 중인 draft와 활성 버전은 다를 수 있습니다. 실제 실행에는
          활성 버전의 저장된 graph가 사용됩니다.
        </p>
      </section>
      <section className="wf-panel wf-runs">
        <h2>7. 실행 이력과 고정된 분석 범위</h2>
        <label>
          이 세션의 실행
          <select
            value={run?.run_id ?? ""}
            disabled={busy || !!uncertain}
            onChange={(event) => {
              if (event.target.value)
                void operation(async () =>
                  selectRun(
                    await request<Run>(`${runBase}/${event.target.value}`),
                  ),
                );
            }}
          >
            <option value="">실행 선택</option>
            {run && !historyRuns.some((item) => item.run_id === run.run_id) && (
              <option value={run.run_id}>{run.run_id}</option>
            )}
            {historyRuns.map((item) => (
              <option key={item.run_id} value={item.run_id}>
                {item.graph_json.name} · {item.mode} · {item.status} ·{" "}
                {item.run_id}
              </option>
            ))}
          </select>
        </label>
        <p>
          다시 들어오거나 이력을 선택해도 조회만 합니다. 자동 진행·자동 재실행은
          없습니다.
        </p>
        {run && (
          <>
            <div className="wf-run-heading">
              <h3>
                {run.graph_json.name} ·{" "}
                {run.mode === "draft" ? "Draft 테스트" : "배포 버전 실행"}
              </h3>
              <strong
                className={run.status === "succeeded" ? "good" : ""}
                data-testid="graph-run-status"
              >
                {run.status}
                {run.segment_in_progress ? " · segment 진행 중" : ""}
              </strong>
            </div>
            <p>
              Run {run.run_id} · revision {run.revision} · version{" "}
              {run.version_id ?? `draft r${run.scope_json.draft_revision}`} ·{" "}
              {run.status_basis}
            </p>
            <div className="wf-scope">
              <div>
                <strong>이 실행에 고정된 BI</strong>
                <StateLabel state={run.scope_json.state} />
              </div>
              <div>
                <strong>지금 BI (참고만)</strong>
                <StateLabel state={state} />
              </div>
            </div>
            <p>
              정책: {run.graph_json.policy ?? "없음"} ·{" "}
              {run.retry_of
                ? `이전 실행 ${run.retry_of}의 명시적 새 실행. 원래 snapshot, 새 query 시각.`
                : "시작 시 snapshot 고정"}
            </p>
            {run.error && (
              <p className="bad" role="alert">
                {run.error}
              </p>
            )}
            {runUncertain && (
              <p className="wf-warning" role="status">
                마지막 실행 요청의 결과가 불확실합니다. 먼저 실행 상태를
                조회하세요. 자동 재실행하지 않습니다.
              </p>
            )}
            <div className="wf-actions">
              <button
                disabled={busy || cancelling}
                onClick={() =>
                  void operation(async () => {
                    selectRun(await request<Run>(`${runBase}/${run.run_id}`));
                    setRunUncertain(false);
                    await loadHistory();
                  })
                }
              >
                실행 상태 조회 (실행 안 함)
              </button>
              <button
                disabled={
                  busy ||
                  cancelling ||
                  runUncertain ||
                  done(run) ||
                  run.status === "waiting_input" ||
                  run.segment_in_progress ||
                  !!uncertain
                }
                onClick={() => void runAction("advance")}
              >
                계속 진행 · 다음 segment
              </button>
              <button
                disabled={cancelling || done(run) || !!uncertain}
                onClick={() => {
                  if (confirm(`실행 ${run.run_id}를 취소합니까?`))
                    void cancelRun();
                }}
              >
                실행 취소
              </button>
              <button
                disabled={
                  busy ||
                  cancelling ||
                  runUncertain ||
                  !["failed", "cancelled"].includes(run.status) ||
                  !!uncertain
                }
                onClick={() => {
                  if (
                    confirm(
                      `원래 snapshot으로 새 실행을 명시적으로 만듭니다. 새 query 결과는 달라질 수 있습니다. 진행합니까?`,
                    )
                  )
                    void operation(() =>
                      start(`${runBase}/${run.run_id}/retry`, {
                        idempotency_key: crypto.randomUUID(),
                      }),
                    );
                }}
              >
                원래 범위로 새 Retry 실행
              </button>
            </div>
            {run.status === "waiting_input" &&
              (() => {
                const node = run.graph_json.nodes.find(
                  (item) => item.id === run.cursor,
                );
                if (node?.type !== "require_input")
                  return (
                    <p className="bad">대기 노드 정보를 다시 조회하세요.</p>
                  );
                return (
                  <div className="wf-warning">
                    <h3>{node.prompt}</h3>
                    <label>
                      {node.key}
                      <select
                        disabled={busy}
                        value={resumeChoice}
                        onChange={(event) =>
                          setResumeChoice(event.target.value)
                        }
                      >
                        <option value="">업무 선택</option>
                        {run.graph_json.inputs[node.key]?.map((value) => (
                          <option key={value}>{value}</option>
                        ))}
                      </select>
                    </label>
                    <button
                      disabled={
                        busy ||
                        cancelling ||
                        runUncertain ||
                        !resumeChoice ||
                        !!uncertain
                      }
                      onClick={() => void runAction("resume")}
                    >
                      고정된 BI 범위로 Resume
                    </button>
                  </div>
                );
              })()}
            {run.output_json != null && (
              <div className="wf-result">
                <h3>최종 결과</h3>
                <dl>
                  {Object.entries(
                    run.output_json as Record<string, unknown>,
                  ).map(([key, value]) => (
                    <div key={key}>
                      <dt>
                        {key} · {run.graph_json.outputs[key]}
                      </dt>
                      <dd>
                        {value == null ? "계산 불가 (null)" : String(value)}
                      </dd>
                    </div>
                  ))}
                </dl>
              </div>
            )}
            <ol className="wf-run-nodes">
              {run.graph_json.nodes.map((spec) => {
                const result = run.nodes.find(
                  (node) => node.node_id === spec.id,
                );
                return (
                  <li key={spec.id}>
                    <h3>
                      {nodeLabel(spec)} · {spec.id.slice(-6)} ·{" "}
                      {result?.status ?? "pending"}
                    </h3>
                    {spec.type === "mcp_call" && (
                      <p>
                        {spec.tool.tool_name} · revision {spec.tool.revision}
                      </p>
                    )}
                    {result?.error && <p className="bad">{result.error}</p>}
                    {spec.type === "condition" && (
                      <p>
                        분기:{" "}
                        {result?.output_json == null
                          ? "아직 평가하지 않음"
                          : String(
                              (result.output_json as { value?: boolean }).value,
                            )}
                      </p>
                    )}
                    <EvidenceSummary value={result?.input_json} />
                    <EvidenceSummary value={result?.output_json} />
                    <Details title="노드 입력" value={result?.input_json} />
                    <Details
                      title="노드 출력 / 근거"
                      value={result?.output_json}
                    />
                  </li>
                );
              })}
            </ol>
            <p>
              시간 기록은 실제 측정 elapsed와 종료 비용 예약을 구별합니다.
              charged는 전부 실제 query 시간이라는 뜻이 아닙니다. 실패·중단 시
              예약을 환급하지 않습니다.
            </p>
            <Details
              title="예산 및 segment 측정 / 예약"
              value={{ budget: run.budget, segment: run.segment_json }}
            />
            <Details
              title="고정된 권한·binding 근거"
              value={run.scope_json.approval}
            />
            <Details title="이 실행의 불변 Graph" value={run.graph_json} />
          </>
        )}
      </section>
    </section>
  );
}
