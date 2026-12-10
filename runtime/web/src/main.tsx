import { ChatInput, ChatProgress } from "./chat-input";
import { FormEvent, useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { WorkflowEditor, confirmWorkflowExit } from "./workflow-editor";
import { WorkflowChat } from "./workflow-chat";
import { englishLabel } from "./evidence-language";
import { LanguageProvider, LanguageSwitch, useLanguage, type Translate } from "./language";
import "./analysis-workspace.css";
import { EvidenceChat, EvidenceAnswer } from "./evidence-chat";
import type { EvidenceTurn } from "./evidence-chat";

type NativeFilter = {
  scope: "native";
  native_filter_id: string;
  column: "region" | "product" | "invoice_month";
  operator: "IN";
  values: string[];
};

type ChartSelection = {
  kind: "cross_filter";
  chart_id: number;
  chart_name: "Revenue by region";
  column: "region";
  operator: "IN";
  values: string[];
  source: "superset_cross_filter";
};

export type CanonicalState = {
  normalization_version: 2 | 3;
  workspace_id: string;
  session_id: string;
  superset_dashboard_id: number;
  superset_filter_state_key: string | null;
  active_tabs: string[];
  filters: NativeFilter[];
  chart_selection: ChartSelection | null;
  revision: number;
  observed_at: string;
};

export type LocalSession = {
  user_id: string;
  display_name: string;
  workspace_id: string;
  session_id: string;
  csrf_token: string;
  dashboard: null | { superset_dashboard_id: number; kind?: string; name?: string };
  dashboards: Array<{ superset_dashboard_id: number; kind: string; name: string }>;
};

type CostRun = {
  run_id: string;
  input: { products: string[]; current_month: string; comparison_month: string };
  result: { current: Record<string, string | null>; comparison: Record<string, string | null> | null; comparison_status: string };
  evidence: { analysis_state: CanonicalState; comparison_chart_scope: string; model_called: false };
};

type ChatTurn = {
  turn_id: string;
  user_message: string;
  assistant_message: string;
  analysis_state: CanonicalState;
  state_revision: number;
  workflow_run_id: string | null;
  agent: null | {
    agent_contract_version: "m3.3-v1";
    provider: "llama.cpp";
    model: string;
    local: boolean;
    model_called: boolean;
    decision: string;
  };
  created_at: string;
  evidence?: EvidenceTurn | null;
};

type AgentStatus = {
  status: "starting" | "ready" | "unavailable";
  provider: "llama.cpp";
  protocol: "openai-compatible";
  model: string;
  local: true;
};

type StateEvent = {
  source: "snapshot" | "filter" | "tab" | "selection";
  state: CanonicalState;
};

export type SourceItem = {
  source_id: string;
  kind: "postgresql" | "managed" | "odoo19";
  name: string;
  host: string;
  username: string;
  status: "ready" | "catalog_only" | "error";
  dataset: null | {
    dataset_id: string;
    superset_dataset_id: number;
    schema: string;
    table: string;
    estimated_rows: number;
    relation_bytes: number;
    column_count: number;
  };
  mapping: null | {
    mapping_id: "monthly_net_invoiced_revenue_v1" | "invoiced_product_cost_v1";
    status: "validated" | "catalog_only";
    reasons: string[];
    company_id: number;
    company_name: string;
    scope_proof: "database_rls";
    schema_hash: string;
    module_hash: string | null;
    view_equivalent: boolean;
    visible_scope: { companies: number[]; moves: number[]; lines: number[] };
  };
};

type Catalog = {
  dataset_id: string;
  schema: string;
  table: string;
  estimated_rows: number;
  relation_bytes: number;
  schema_fingerprint: string;
  columns: Array<{ name: string; type: string; role: string }>;
  latest_profile: null | {
    method: "exact" | "approximate";
    verified_row_count: number;
    profile_fingerprint: string;
    sample: { rows: number; ratio_percent: number };
  };
};

type WorkflowDiscovery = {
  candidate_contract_version: "m3.1-v1";
  dataset_id: string;
  role_mapping_fingerprint: string;
  columns: Array<{
    name: string;
    type: string;
    role: "identifier" | "time" | "measure" | "dimension";
    model_egress: {
      classification: string;
      administrator_allowed: boolean;
      allowed: boolean;
      reason_code: string;
      reason: string;
    };
  }>;
  candidates: Array<{
    candidate_id: string;
    operation: "grouped_measure_ranking";
    label: string;
    answers: string;
    status: "eligible" | "rejected";
    reason_codes: string[];
    reasons: Array<{ reason_code: string; reason: string }>;
    required_columns: Array<{ slot: string; name: string; role: string }>;
  }>;
  rejections: Array<{ reason_code: string; reason: string }>;
  summary: { eligible: number; rejected: number };
  data_plane_evidence: {
    principal: string;
    row_count: number;
    row_set_equivalent: boolean;
    query_shape: string;
  };
};

type WorkflowActivation = {
  activation_id: string;
  workspace_id: string;
  dataset_id: string;
  candidate_id: string;
  operation: "grouped_measure_ranking";
  dimension_column: "region";
  measure_column: "revenue";
  active: boolean;
};

type WorkflowRun = {
  run_id: string;
  input: { regions: string[] };
  result: {
    workflow: "region_revenue_ranking";
    rows: Array<{
      rank: number;
      region: string | null;
      revenue: string;
      contributing_rows: number;
    }>;
  };
  evidence: {
    workflow_contract_version: "m3.2-v1";
    principal: string;
    analysis_state: CanonicalState;
    query: {
      read_only: boolean;
      explained: boolean;
      values_bound: boolean;
    };
  };
  created_at?: string;
};

type DatabaseDraft = {
  name: string;
  host: string;
  port: string;
  database: string;
  username: string;
  password: string;
  schema_name: string;
  table_name: string;
  sslmode: "disable" | "require" | "verify-full";
};

type OdooDraft = Omit<DatabaseDraft, "schema_name" | "table_name"> & {
  mapping_id: "monthly_net_invoiced_revenue_v1" | "invoiced_product_cost_v1";
  company_id: string;
  company_name: string;
};

let csrfToken: string | null = null;

class RequestError extends Error {
  constructor(message: string, readonly status: number) {
    super(message);
  }
}

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const method = (init?.method ?? "GET").toUpperCase();
  const response = await fetch(url, {
    ...init,
    credentials: "include",
    headers: {
      ...(typeof init?.body === "string" ? { "content-type": "application/json" } : {}),
      ...(csrfToken && !["GET", "HEAD", "OPTIONS"].includes(method)
        ? { "x-twinbi-csrf": csrfToken }
        : {}),
      ...init?.headers,
    },
  });
  const text = await response.text();
  if (!response.ok) {
    let detail = `request failed (${response.status})`;
    try {
      detail = JSON.parse(text).detail ?? detail;
    } catch { /* keep the status */ }
    throw new RequestError(detail, response.status);
  }
  return (text ? JSON.parse(text) : undefined) as T;
}

function regionOf(state: CanonicalState | null) {
  return state?.filters.find(
    (item) => item.native_filter_id === "NATIVE_FILTER-region",
  )?.values.join(", ") || "all";
}

function tabLabel(state: CanonicalState | null, t: Translate) {
  const labels: Record<string, string> = {
    "TAB-region": "Region ranking",
    "TAB-category": "Category margin",
    "TAB-cost-profit": t("상품 수익성", "Product profitability"),
    "TAB-cost-comparison": t("전월 비교", "Previous-month comparison"),
    "TAB-cost-portfolio": t("상품군 분석", "Product portfolio"),
  };
  const tabs = state?.active_tabs ?? [];
  return tabs.length
    ? tabs.map((tab) => labels[tab] ?? tab).join(", ")
    : state?.normalization_version === 3
      ? t("탭 선택 아직 관찰되지 않음 (초기 탭은 추측하지 않음)", "No tab selection observed yet")
      : "No tab observed";
}

function filterLabel(state: CanonicalState | null, t: Translate) {
  if (state?.normalization_version === 3) {
    return `${t("상품", "Product")} ${state.filters.find((item) => item.column === "product")?.values.join(", ") || t("전체 A/B", "All A/B")} · ${t("기준 월", "Month")} ${state.filters.find((item) => item.column === "invoice_month")?.values.join(", ") || t("선택 필요", "Select a month")}`;
  }
  const region = regionOf(state);
  return region === "all" ? "All regions (no region filter)" : `Region is ${region}`;
}

function selectionLabel(state: CanonicalState | null, t: Translate) {
  const selection = state?.chart_selection;
  return selection
    ? `${t(selection.chart_name, englishLabel(selection.chart_name))}: ${selection.values.join(", ")}`
    : "No chart selection";
}

function sourceLabel(source: StateEvent["source"] | "starting") {
  return {
    starting: "Waiting for the first state",
    snapshot: "Current server snapshot",
    filter: "Native filter change detected in BI",
    tab: "Dashboard tab change detected in BI",
    selection: "Chart selection change detected in BI",
  }[source];
}

function observedLabel(state: CanonicalState | null) {
  if (!state) return "Not observed yet";
  return new Intl.DateTimeFormat(undefined, {
    dateStyle: "medium",
    timeStyle: "medium",
  }).format(new Date(state.observed_at));
}

function costNumber(key: string, value: string | null) {
  if (value === null) return "계산 불가";
  const number = key === "margin_rate" ? Number(value) * 100 : Number(value);
  return number.toLocaleString(undefined, { maximumFractionDigits: 2 }) + (key === "margin_rate" ? "%" : "");
}

function App() {
  const { t } = useLanguage();
  const sourceView = location.pathname === "/sources" || location.pathname.startsWith("/sources/");
  const workflowView = location.pathname === "/workflows" || location.pathname.startsWith("/workflows/");
  const [workflowDirty, setWorkflowDirty] = useState(false);
  const [chatMode, setChatMode] = useState(["evidence", "resolver"].includes(new URLSearchParams(location.search).get("chat_mode") ?? "") ? new URLSearchParams(location.search).get("chat_mode")! : "legacy");
  const [inspectedTurn, setInspectedTurn] = useState<EvidenceTurn | null>(null);
  const [periodEvidence, setPeriodEvidence] = useState<EvidenceTurn | null>(null);
  const chatUrl = `/chat/${location.search}`;
  const sourcesUrl = `/sources/${location.search}`;
  const workflowsUrl = `/workflows/${location.search}`;
  const [session, setSession] = useState<LocalSession | null>(null);
  const [authLoading, setAuthLoading] = useState(true);
  const [authRequired, setAuthRequired] = useState(false);
  const [state, setState] = useState<CanonicalState | null>(null);
  const [source, setSource] = useState<StateEvent["source"] | "starting">("starting");
  const [turns, setTurns] = useState<ChatTurn[]>([]);
  const [message, setMessage] = useState("");
  const [sending, setSending] = useState<string | null>(null);
  const legacyLog = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (legacyLog.current) legacyLog.current.scrollTop = legacyLog.current.scrollHeight;
  }, [sending, turns]);
  const [agentStatus, setAgentStatus] = useState<AgentStatus>({
    status: "starting",
    provider: "llama.cpp",
    protocol: "openai-compatible",
    model: "twinbi-local",
    local: true,
  });
  const [syncError, setSyncError] = useState<string | null>(null);
  const [chatError, setChatError] = useState<string | null>(null);
  const [sources, setSources] = useState<SourceItem[]>([]);
  const [catalogs, setCatalogs] = useState<Record<string, Catalog>>({});
  const [discoveries, setDiscoveries] = useState<Record<string, WorkflowDiscovery>>({});
  const [activation, setActivation] = useState<WorkflowActivation | null>(null);
  const [workflowRuns, setWorkflowRuns] = useState<WorkflowRun[]>([]);
  const [costRuns, setCostRuns] = useState<CostRun[]>([]);
  const [costBusy, setCostBusy] = useState(false);
  const [costError, setCostError] = useState<string | null>(null);
  const [sourceError, setSourceError] = useState<string | null>(null);
  const [sourceBusy, setSourceBusy] = useState(false);
  const [uploadFile, setUploadFile] = useState<File | null>(null);
  const [database, setDatabase] = useState<DatabaseDraft>({
    name: "",
    host: "",
    port: "5432",
    database: "",
    username: "",
    password: "",
    schema_name: "public",
    table_name: "",
    sslmode: "verify-full",
  });
  const [odoo, setOdoo] = useState<OdooDraft>({
    mapping_id: "monthly_net_invoiced_revenue_v1",
    name: "",
    host: "",
    port: "5432",
    database: "",
    username: "",
    password: "",
    company_id: "",
    company_name: "",
    sslmode: "verify-full",
  });
  const [costPreviews, setCostPreviews] = useState<Record<string, {
    closed_through: string;
    rows: Array<{invoice_month:string;product:string;quantity:string;revenue:string;cogs:string;gross_profit:string}>;
  }>>({});
  useEffect(() => { setCostPreviews({}); }, [session?.workspace_id]);

  useEffect(() => {
    document.title = sourceView ? "Data sources · TwinBI" : workflowView ? "Workflows · TwinBI" : "TwinBI";
  }, [sourceView]);

  useEffect(() => {
    let disposed = false;
    let events: EventSource | null = null;

    void (async () => {
      const current = await request<LocalSession>("/api/session");
      if (disposed) return;
      const selectedId = new URLSearchParams(location.search).get("dashboard");
      if (selectedId) {
        const selected = current.dashboards.find((item) => String(item.superset_dashboard_id) === selectedId);
        if (!selected) throw new Error("승인되지 않은 dashboard입니다. Chat 기본 주소로 돌아가 주세요.");
        current.dashboard = selected;
      } else if (current.dashboard) {
        current.dashboard = current.dashboards.find((item) => item.superset_dashboard_id === current.dashboard?.superset_dashboard_id) ?? current.dashboard;
      }
      csrfToken = current.csrf_token;
      setSession(current);
      setAuthRequired(false);
      setAuthLoading(false);
      request<AgentStatus>("/api/agent/status")
        .then((status) => {
          if (!disposed) setAgentStatus(status);
        })
        .catch(() => {
          if (!disposed) {
            setAgentStatus((status) => ({ ...status, status: "unavailable" }));
          }
        });
      try {
        const sourceList = await request<{ sources: SourceItem[] }>(
          `/api/workspaces/${encodeURIComponent(current.workspace_id)}/sources`,
        );
        if (!disposed) setSources(sourceList.sources);
        const active = await request<{ activation: WorkflowActivation | null }>(
          `/api/workspaces/${encodeURIComponent(current.workspace_id)}/workflow-activation`,
        );
        if (!disposed) setActivation(active.activation);
      } catch (cause) {
        if (!disposed) {
          setSourceError(cause instanceof Error ? cause.message : "sources unavailable");
        }
      }
      if (!current.dashboard) {
        setSyncError("dashboard unavailable");
        return;
      }

      const base = `/api/workspaces/${encodeURIComponent(current.workspace_id)}` +
        `/sessions/${encodeURIComponent(current.session_id)}` +
        `/dashboards/${current.dashboard.superset_dashboard_id}`;
      const history = await request<{ turns: ChatTurn[] }>(`${base}/chat/turns`).catch((cause) => {
        if (!disposed) setChatError(cause instanceof Error ? cause.message : "기록 권한 확인 실패");
        return { turns: [] };
      });
      const runs = await request<{ runs: WorkflowRun[] }>(`${base}/workflow-runs`);
      if (disposed) return;
      setTurns(history.turns);
      setWorkflowRuns(runs.runs);
      if (current.dashboard.kind === "cost") {
        const costs = await request<{ runs: CostRun[] }>(`${base}/cost-runs`);
        if (disposed) return;
        setCostRuns(costs.runs);
      }

      events = new EventSource(`${base}/state/events`);
      events.addEventListener("state", (event) => {
        if (disposed) return;
        try {
          const update = JSON.parse((event as MessageEvent).data) as StateEvent;
          setState(update.state);
          setSource(update.source);
          setSyncError(null);
        } catch {
          setSyncError("invalid state event");
        }
      });
      events.onopen = () => {
        if (!disposed) setSyncError(null);
      };
      events.onerror = () => {
        if (!disposed) setSyncError("state stream reconnecting");
      };
    })().catch((cause: unknown) => {
      if (!disposed) {
        setAuthLoading(false);
        setAuthRequired(true);
        setSyncError(cause instanceof Error ? cause.message : "startup failed");
      }
    });

    return () => {
      disposed = true;
      events?.close();
    };
  }, []);

  const dashboardUrl = session?.dashboard
    ? `/superset/dashboard/${session.dashboard.superset_dashboard_id}/`
    : null;
  const costDashboard = session?.dashboard?.kind === "cost";
  const runCost = async () => {
    if (!session?.dashboard || costBusy || syncError) return;
    setCostBusy(true);
    setCostError(null);
    try {
      const base = `/api/workspaces/${session.workspace_id}/sessions/${session.session_id}/dashboards/${session.dashboard.superset_dashboard_id}`;
      const run = await request<CostRun>(`${base}/cost-runs`, { method: "POST", body: "{}" });
      setCostRuns((current) => [run, ...current]);
    } catch (cause) {
      setCostError(cause instanceof Error ? cause.message : "원가 요약 실패");
    } finally { setCostBusy(false); }
  };

  const sendMessage = async (event: FormEvent) => {
    event.preventDefault();
    const content = message.trim();
    if (!content || !session?.dashboard || !state || syncError || sending) return;

    const url = `/api/workspaces/${encodeURIComponent(session.workspace_id)}` +
      `/sessions/${encodeURIComponent(session.session_id)}` +
      `/dashboards/${session.dashboard.superset_dashboard_id}/chat/turns`;
    setSending(content);
    setMessage("");
    setChatError(null);
    try {
      const turn = await request<ChatTurn>(url, {
        method: "POST",
        body: JSON.stringify({ message: content }),
      });
      if (turn.workflow_run_id) {
        try {
          const runs = await request<{ runs: WorkflowRun[] }>(
            url.replace("/chat/turns", "/workflow-runs"),
          );
          setWorkflowRuns(runs.runs);
        } catch {
          setSourceError("workflow result history unavailable");
        }
      }
      setTurns((current) => [...current, turn]);
    } catch (cause) {
      setMessage(draft => draft || content);
      setChatError(cause instanceof Error ? cause.message : "message failed");
    } finally {
      setSending(null);
    }
  };

  const canSend = Boolean(message.trim() && state && !syncError && !sending);

  const sourceBase = session
    ? `/api/workspaces/${encodeURIComponent(session.workspace_id)}`
    : null;

  const addSource = async (action: () => Promise<SourceItem>) => {
    if (!sourceBase || sourceBusy) return;
    setSourceBusy(true);
    setSourceError(null);
    try {
      const created = await action();
      setSources((current) => [...current, created]);
    } catch (cause) {
      setSourceError(cause instanceof Error ? cause.message : "source failed");
    } finally {
      setSourceBusy(false);
    }
  };

  const upload = async () => {
    if (!uploadFile || !sourceBase) return;
    await addSource(() => request<SourceItem>(
      `${sourceBase}/uploads?filename=${encodeURIComponent(uploadFile.name)}`,
      {
        method: "POST",
        body: uploadFile,
        headers: { "content-type": uploadFile.type || "application/octet-stream" },
      },
    ));
    setUploadFile(null);
  };

  const connectDatabase = async (event: FormEvent) => {
    event.preventDefault();
    if (!sourceBase) return;
    await addSource(() => request<SourceItem>(`${sourceBase}/sources/postgresql`, {
      method: "POST",
      body: JSON.stringify({ ...database, port: Number(database.port) }),
    }));
    setDatabase((current) => ({ ...current, name: "", password: "" }));
  };

  const connectOdoo = async (event: FormEvent) => {
    event.preventDefault();
    if (!sourceBase) return;
    await addSource(() => request<SourceItem>(`${sourceBase}/sources/odoo19`, {
      method: "POST",
      body: JSON.stringify({
        ...odoo,
        port: Number(odoo.port),
        company_id: Number(odoo.company_id),
        scope_proof: "database_rls",
      }),
    }));
    setOdoo((current) => ({ ...current, name: "", password: "" }));
  };

  const showCatalog = async (source: SourceItem, profile = false) => {
    if (!sourceBase || sourceBusy || !source.dataset) return;
    const dataset = source.dataset;
    setSourceBusy(true);
    setSourceError(null);
    try {
      const datasetBase = `${sourceBase}/datasets/${dataset.dataset_id}`;
      if (profile) {
        await request(`${datasetBase}/profile`, { method: "POST" });
        setDiscoveries((current) => {
          const next = { ...current };
          delete next[dataset.dataset_id];
          return next;
        });
      }
      const catalog = await request<Catalog>(`${datasetBase}/catalog`);
      setCatalogs((current) => ({ ...current, [dataset.dataset_id]: catalog }));
    } catch (cause) {
      setSourceError(cause instanceof Error ? cause.message : "catalog failed");
    } finally {
      setSourceBusy(false);
    }
  };

  const discoverWorkflows = async (source: SourceItem) => {
    if (!sourceBase || sourceBusy || !source.dataset) return;
    const dataset = source.dataset;
    setSourceBusy(true);
    setSourceError(null);
    try {
      const datasetBase = `${sourceBase}/datasets/${dataset.dataset_id}`;
      const discovery = await request<WorkflowDiscovery>(`${datasetBase}/candidates`);
      setDiscoveries((current) => ({
        ...current,
        [dataset.dataset_id]: discovery,
      }));
    } catch (cause) {
      setSourceError(cause instanceof Error ? cause.message : "workflow discovery failed");
    } finally {
      setSourceBusy(false);
    }
  };

  const activateCandidate = async (
    source: SourceItem,
    candidate: WorkflowDiscovery["candidates"][number],
  ) => {
    if (!sourceBase || sourceBusy || !source.dataset) return;
    setSourceBusy(true);
    setSourceError(null);
    try {
      const datasetBase = `${sourceBase}/datasets/${source.dataset.dataset_id}`;
      const active = await request<WorkflowActivation>(
        `${datasetBase}/workflow-activation`,
        {
          method: "POST",
          body: JSON.stringify({ candidate_id: candidate.candidate_id }),
        },
      );
      setActivation(active);
      setWorkflowRuns([]);
    } catch (cause) {
      setSourceError(cause instanceof Error ? cause.message : "activation failed");
    } finally {
      setSourceBusy(false);
    }
  };

  const runActiveWorkflow = async () => {
    if (!session?.dashboard || !state || sourceBusy) return;
    const base = `/api/workspaces/${encodeURIComponent(session.workspace_id)}` +
      `/sessions/${encodeURIComponent(session.session_id)}` +
      `/dashboards/${session.dashboard.superset_dashboard_id}`;
    setSourceBusy(true);
    setSourceError(null);
    try {
      const run = await request<WorkflowRun>(`${base}/workflow-runs`, {
        method: "POST",
      });
      setWorkflowRuns((current) => [run, ...current].slice(0, 20));
    } catch (cause) {
      setSourceError(cause instanceof Error ? cause.message : "workflow failed");
    } finally {
      setSourceBusy(false);
    }
  };

  const removeSource = async (source: SourceItem) => {
    if (!sourceBase || sourceBusy || !confirm(`Remove ${source.name}?`)) return;
    setSourceBusy(true);
    setSourceError(null);
    try {
      await request(`${sourceBase}/sources/${source.source_id}`, { method: "DELETE" });
      setSources((current) => current.filter((item) => item.source_id !== source.source_id));
      const datasetId = source.dataset?.dataset_id;
      if (datasetId) setCatalogs((current) => {
        const next = { ...current };
        delete next[datasetId];
        return next;
      });
      if (datasetId) setDiscoveries((current) => {
        const next = { ...current };
        delete next[datasetId];
        return next;
      });
      if (datasetId && activation?.dataset_id === datasetId) {
        setActivation(null);
        setWorkflowRuns([]);
      }
    } catch (cause) {
      setSourceError(cause instanceof Error ? cause.message : "remove failed");
    } finally {
      setSourceBusy(false);
    }
  };

  const signOut = async () => {
    if (workflowDirty && !confirm("저장하지 않은 Workflow 편집 또는 결과 미확인 요청을 버리고 새 세션을 만듭니까?")) return;
    confirmWorkflowExit(true);
    try {
      const result = await request<{ logout_url: string }>("/api/logout", {
        method: "POST",
      });
      csrfToken = null;
      location.assign(result.logout_url);
    } catch (cause) {
      confirmWorkflowExit(false);
      setSyncError(cause instanceof Error ? cause.message : "logout failed");
    }
  };

  if (authLoading || authRequired) {
    return (
      <main className="auth-shell">
        <section className="auth-card">
          <LanguageSwitch />
          <p className="eyebrow">{sourceView || workflowView ? t("TwinBI · 로컬", "TwinBI · Local") : "TwinBI"}</p>
          <h1>{authLoading ? t("분석 세션 준비 중…", "Preparing your analysis session…") : t("세션을 사용할 수 없습니다", "Session unavailable")}</h1>
          {!authLoading && (
            <>
              <p>{t("로컬 런타임이 실행 중인지 확인한 뒤 다시 시도하세요. 로그인은 필요하지 않습니다.", "Check that the local runtime is running, then retry. No sign-in is needed.")}</p>
              <a
                className="sign-in"
                data-testid="retry-session"
                href={location.pathname + location.search}
              >
                {t("세션 다시 연결", "Retry session")}
              </a>
            </>
          )}
        </section>
        <style>{`
          * { box-sizing: border-box; }
          body { margin: 0; color: #18231e; background: #f4f2ed; font-family: Inter, ui-sans-serif, system-ui, sans-serif; }
          .auth-shell { min-height: 100vh; display: grid; place-items: center; padding: 24px; }
          .auth-card { width: min(440px, 100%); padding: 36px; border: 1px solid #d9d3c8; border-radius: 18px; background: white; box-shadow: 0 20px 60px #18231e1a; }
          .auth-card h1 { margin: 8px 0 12px; }
          .auth-card p { color: #637069; line-height: 1.55; }
          .eyebrow { color: #3346c8; font-size: 12px; font-weight: 800; letter-spacing: .08em; text-transform: uppercase; }
          .sign-in { display: block; margin-top: 24px; padding: 12px 18px; border-radius: 9px; color: white; background: #3346c8; text-align: center; text-decoration: none; font-weight: 750; }
        `}</style>
      </main>
    );
  }

  return (
    <main className={workflowView ? "workflow-shell" : sourceView ? undefined : "analysis-shell"}>
      <header>
        <div>
          <p className="eyebrow">{t("TwinBI · 로컬", "TwinBI · Local")}</p>
          <h1>{sourceView ? t("데이터 소스 관리", "Manage data sources") : workflowView ? t("워크플로 편집", "Build reusable workflows") : t("현재 BI 화면으로 질문하기", "Chat with your live BI state")}</h1>
          {(sourceView || workflowView) && <p>
            {sourceView
              ? t("데이터 소스를 연결하고 워크플로를 활성화하세요.", "Connect, inspect, and activate workflows.")
              : t("함수를 연결하고 업무 절차를 설계하세요. 테스트한 버전만 활성화하고, 고정된 BI 범위로 실행합니다.", "Connect functions to design workflows. Activate a tested version and run it with a fixed BI scope.")}
          </p>}
        </div>
        <div className="header-actions">
          <LanguageSwitch />
          {!sourceView && !workflowView && (
            <span
              className={`agent-status ${agentStatus.status}`}
              data-testid="agent-status"
              title={`${agentStatus.protocol} · ${agentStatus.model}`}
            >
              {t("로컬 에이전트", "Local Agent")} {agentStatus.status}
            </span>
          )}
          <nav aria-label="Primary" className="app-nav" data-testid="app-nav" onClick={event => {
            if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
            const anchor = (event.target as HTMLElement).closest("a");
            if (workflowDirty && anchor && anchor.target !== "_blank") {
              if (!confirm(t("저장하지 않은 Workflow 편집 또는 결과 미확인 요청을 버리고 이동합니까?", "Leave this page and discard unsaved workflow edits or an unconfirmed request?"))) event.preventDefault();
              else confirmWorkflowExit(true);
            }
          }}>
            <a aria-current={!sourceView && !workflowView ? "page" : undefined} href={chatUrl}>{t("대화", "Chat")}</a>
            <a aria-current={sourceView ? "page" : undefined} href={sourcesUrl}>{t("데이터 소스", "Data sources")}</a>
            <a aria-current={workflowView ? "page" : undefined} href={workflowsUrl}>{t("워크플로", "Workflows")}</a>
            {dashboardUrl && (
              <a data-testid="open-bi" href={dashboardUrl} target="_blank" rel="noopener">BI</a>
            )}
          </nav>
          <div className="identity-actions">
            <span>{t("로컬 작업공간", "Local workspace")}</span>
            <button data-testid="reset-session" onClick={() => void signOut()} type="button">{t("새 분석 세션", "New analysis session")}</button>
          </div>
        </div>
      </header>

      {!sourceView && (
        <label className="dashboard-picker">{t("관찰할 BI dashboard", "Dashboard to follow")}
          <select aria-label={t("관찰할 BI dashboard", "Dashboard to follow")} value={session?.dashboard?.superset_dashboard_id ?? ""} onChange={(event) => {
            if (workflowDirty && !confirm(t("저장하지 않은 Workflow 편집 또는 결과 미확인 요청을 버리고 BI를 전환합니까?", "Switch dashboards and discard unsaved workflow edits or an unconfirmed request?"))) return;
            confirmWorkflowExit(true);
            const next = new URL(location.href);
            next.searchParams.set("dashboard", event.target.value);
            next.searchParams.delete("run");
            location.assign(next.href);
          }}>
            {session?.dashboards.map((item) => <option key={item.superset_dashboard_id} value={item.superset_dashboard_id}>{item.kind === "cost" ? t(item.name, englishLabel(item.name)) : item.name}</option>)}
          </select>
        </label>
      )}
      {!sourceView && !workflowView && (
        <section className="context" aria-label="Shared analysis state">
        <div><span>{t("작업공간", "Workspace")}</span><strong>{session?.workspace_id ?? "starting…"}</strong></div>
        <div><span>{t("탭", "Tab")}</span><strong data-testid="state-tab">{state?.active_tabs.join(", ") || "not observed"}</strong></div>
        <div><span>{costDashboard ? t("상품 / 월", "Product / month") : "Region"}</span><strong data-testid="state-region">{costDashboard ? filterLabel(state, t) : regionOf(state)}</strong></div>
        <div><span>{t("선택", "Selection")}</span><strong data-testid="state-selection">{state?.chart_selection?.values.join(", ") || "none"}</strong></div>
        <div><span>{t("버전", "Revision")}</span><strong data-testid="state-revision">{state?.revision ?? 0}</strong></div>
        <div><span>{t("BI 이벤트", "BI event")}</span><strong data-testid="state-source">{source}</strong></div>
        <div>
          <span>{t("동기화", "Sync")}</span>
          <strong className={syncError ? "bad" : "good"} title={syncError ?? undefined}>
            {syncError ? "reconnecting" : "live"}
          </strong>
        </div>
        </section>
      )}

      {workflowView && <details className="workflow-live-context"><summary>{!state || source === "starting" ? t("BI 상태 확인 중", "Reading BI state") : <>{t("실시간 BI ·", "Live BI ·")} {filterLabel(state, t)} {t("· 버전", "· revision")} {state.revision} · {syncError ? t("재연결 중", "Reconnecting") : "live"}</>}</summary><p>{t("작업공간", "Workspace")} {session?.workspace_id} {t("· 탭", "· Tab")} {state?.active_tabs.join(", ") || t("없음", "None")} {t("· 이벤트", "· event")} {source}{t(". 각 실행은 시작 시의 상태를 별도로 고정합니다.", ". Each run captures the state at its start.")}</p></details>}

      {sourceView && (
        <section className="sources-page" data-testid="sources-view">
        <div className="sources-page-heading">
          <a href={workflowsUrl}>Workflow editor</a>
          <div>
            <h2>Data sources</h2>
            <p>Workspace {session?.workspace_id ?? "starting…"}</p>
          </div>
          <strong>{sources.length} connected</strong>
        </div>
        <div className="data-sources-body">
          <div className="source-actions">
            <div className="upload-control">
              <label htmlFor="source-file">Upload CSV, Parquet, or DuckDB</label>
              <div>
                <input
                  accept=".csv,.parquet,.duckdb,text/csv,application/vnd.apache.parquet,application/octet-stream"
                  data-testid="source-file"
                  id="source-file"
                  onChange={(event) => setUploadFile(event.target.files?.[0] ?? null)}
                  type="file"
                />
                <button
                  data-testid="upload-source"
                  disabled={!uploadFile || sourceBusy}
                  onClick={() => void upload()}
                  type="button"
                >
                  {sourceBusy ? "Working…" : "Upload"}
                </button>
              </div>
              <p>10 MiB max. DuckDB must contain one plain base table; analysis uses a read-only role.</p>
            </div>

            <details className="database-connect">
              <summary>Connect read-only PostgreSQL</summary>
              <form onSubmit={connectDatabase}>
                {([
                  ["name", "Source name", "Finance database"],
                  ["host", "Host", "db.example.com"],
                  ["port", "Port", "5432"],
                  ["database", "Database", "erp"],
                  ["username", "Read-only user", "twinbi_reader"],
                  ["password", "Password", ""],
                  ["schema_name", "Schema", "public"],
                  ["table_name", "Table", "sales"],
                ] as const).map(([key, label, placeholder]) => (
                  <label key={key}>
                    <span>{label}</span>
                    <input
                      autoComplete={key === "password" ? "current-password" : "off"}
                      onChange={(event) => setDatabase((current) => ({
                        ...current,
                        [key]: event.target.value,
                      }))}
                      placeholder={placeholder}
                      required
                      type={key === "password" ? "password" : key === "port" ? "number" : "text"}
                      value={database[key]}
                    />
                  </label>
                ))}
                <label>
                  <span>TLS mode</span>
                  <select
                    onChange={(event) => setDatabase((current) => ({
                      ...current,
                      sslmode: event.target.value as DatabaseDraft["sslmode"],
                    }))}
                    value={database.sslmode}
                  >
                    <option value="verify-full">Verify full</option>
                    <option value="disable">Disable (built-in fixtures only)</option>
                  </select>
                </label>
                <button disabled={sourceBusy} type="submit">Connect table</button>
              </form>
            </details>

            <details className="database-connect" data-testid="odoo-connect">
              <summary>Connect validated Odoo 19</summary>
              <form onSubmit={connectOdoo}>
                <label>
                  <span>Approved mapping</span>
                  <select value={odoo.mapping_id} onChange={(event) => setOdoo((current) => ({
                    ...current, mapping_id: event.target.value as OdooDraft["mapping_id"],
                  }))}>
                    <option value="monthly_net_invoiced_revenue_v1">Monthly net invoice revenue · M4</option>
                    <option value="invoiced_product_cost_v1">Product cost · E2 (한빛상품, FIFO, KRW/ea)</option>
                  </select>
                </label>
                {([
                  ["name", "Source name", "Korea Odoo"],
                  ["host", "Host", "odoo.example.com"],
                  ["port", "Port", "5432"],
                  ["database", "Database", "odoo"],
                  ["username", "Analytics user", "odoo_analytics"],
                  ["password", "Password", ""],
                  ["company_id", "Approved company ID", "1"],
                  ["company_name", "Approved company name", "TwinBI Korea"],
                ] as const).map(([key, label, placeholder]) => (
                  <label key={key}>
                    <span>{label}</span>
                    <input
                      autoComplete={key === "password" ? "current-password" : "off"}
                      onChange={(event) => setOdoo((current) => ({
                        ...current,
                        [key]: event.target.value,
                      }))}
                      placeholder={placeholder}
                      required
                      type={key === "password" ? "password" : ["port", "company_id"].includes(key) ? "number" : "text"}
                      value={odoo[key]}
                    />
                  </label>
                ))}
                <label>
                  <span>TLS mode</span>
                  <select
                    onChange={(event) => setOdoo((current) => ({
                      ...current,
                      sslmode: event.target.value as OdooDraft["sslmode"],
                    }))}
                    value={odoo.sslmode}
                  >
                    <option value="verify-full">Verify full</option>
                    <option value="disable">Disable (built-in fixtures only)</option>
                  </select>
                </label>
                <button disabled={sourceBusy} type="submit">Validate mapping</button>
              </form>
              <p>Requires the selected exact manifest, provider-owned column grants, security-invoker view, and company RLS. Cost mapping supports closed January–March 2026 A/B transactions only; this does not enable a Chat workflow.</p>
            </details>
          </div>

          {sourceError && <p className="source-error bad" role="alert">{sourceError}</p>}
          <div className="source-list" data-testid="source-list">
            {sources.length === 0 && (
              <p className="source-empty">No data source yet. Upload a file or connect one table.</p>
            )}
            {sources.map((item) => {
              const datasetId = item.dataset?.dataset_id;
              const catalog = datasetId ? catalogs[datasetId] : undefined;
              const discovery = datasetId ? discoveries[datasetId] : undefined;
              return (
                <article className="source-card" key={item.source_id}>
                  <div className="source-card-heading">
                    <div>
                      <span>{item.kind === "managed" ? "Managed upload" : item.kind === "odoo19" ? "Odoo 19" : "PostgreSQL"}</span>
                      <h3>{item.name}</h3>
                      <p>
                        {item.dataset
                          ? `${item.dataset.schema}.${item.dataset.table}`
                          : "Catalog only; no BI dataset"} · {item.username}
                      </p>
                    </div>
                    <strong className={item.status === "ready" ? "good" : "bad"}>{item.status}</strong>
                  </div>
                  <div className="source-card-actions">
                    {item.dataset && (
                      <>
                        <button onClick={() => void showCatalog(item)} type="button">Catalog</button>
                        {item.mapping?.mapping_id !== "invoiced_product_cost_v1" && <button onClick={() => void showCatalog(item, true)} type="button">Run profile</button>}
                        {item.mapping?.mapping_id === "invoiced_product_cost_v1" && (
                          <button type="button" onClick={async () => {
                            setSourceError(null);
                            setCostPreviews((current) => {
                              const next = {...current}; delete next[datasetId!]; return next;
                            });
                            try {
                              const preview = await request<typeof costPreviews[string]>(`${sourceBase}/datasets/${datasetId}/cost-preview`);
                              setCostPreviews((current) => ({...current, [datasetId!]: preview}));
                            } catch (error) { setSourceError(error instanceof Error ? error.message : "Cost preview failed"); }
                          }}>Refresh cost preview</button>
                        )}
                        {item.kind !== "odoo19" && (
                          <button
                            data-testid="discover-workflows"
                            onClick={() => void discoverWorkflows(item)}
                            type="button"
                          >
                            Find workflows
                          </button>
                        )}
                        {item.kind === "odoo19" && (
                          <a
                            href={`/superset/explore/?datasource_type=table&datasource_id=${item.dataset.superset_dataset_id}`}
                            rel="noopener"
                            target="_blank"
                          >
                            Open dataset in BI
                          </a>
                        )}
                      </>
                    )}
                    <button className="danger-button" onClick={() => void removeSource(item)} type="button">Remove</button>
                  </div>
                  {item.mapping && (
                    <div className="mapping-contract" data-testid="odoo-mapping">
                      <strong>{item.mapping.mapping_id}</strong>
                      <p>
                        Company {item.mapping.company_id}: {item.mapping.company_name} · KRW · {item.mapping.scope_proof}
                      </p>
                      {item.mapping.reasons.length > 0 && (
                        <p>Not activated: {item.mapping.reasons.join(", ")}</p>
                      )}
                    </div>
                  )}
                  {catalog && (
                    <div className="catalog" data-testid="source-catalog">
                      <div>
                        <strong>{catalog.estimated_rows.toLocaleString()} estimated rows</strong>
                        <span>{catalog.relation_bytes.toLocaleString()} bytes</span>
                        {catalog.latest_profile && (
                          <span>
                            {catalog.latest_profile.method} profile · {catalog.latest_profile.verified_row_count.toLocaleString()} rows verified
                          </span>
                        )}
                      </div>
                      <ul>
                        {catalog.columns.map((column) => (
                          <li key={column.name}>
                            <strong>{column.name}</strong>
                            <span>{column.type} · {column.role}</span>
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                  {datasetId && costPreviews[datasetId] && (
                    <div className="catalog" data-testid="cost-preview">
                      <p>Closed through {costPreviews[datasetId].closed_through} · KRW / ea · API and live BI results matched. Refresh to read ERP changes.</p>
                      <table className="cost-preview-table"><thead><tr>{["Month","Product","Quantity","Revenue","COGS","Gross profit"].map((name) => <th key={name}>{name}</th>)}</tr></thead>
                        <tbody>{costPreviews[datasetId].rows.map((row) => <tr key={`${row.invoice_month}-${row.product}`}>
                          {[row.invoice_month,row.product,row.quantity,row.revenue,row.cogs,row.gross_profit].map((value,index) => <td key={index}>{value}</td>)}
                        </tr>)}</tbody></table>
                    </div>
                  )}
                  {discovery && (
                    <div className="workflow-discovery" data-testid="workflow-discovery">
                      <div className="workflow-heading">
                        <div>
                          <strong>Workflow candidates</strong>
                          <p>
                            Deterministic catalog rules found {discovery.summary.eligible} eligible and {discovery.summary.rejected} rejected.
                          </p>
                        </div>
                        <span>{discovery.candidate_contract_version}</span>
                      </div>
                      <div className="candidate-list">
                        {discovery.candidates.map((candidate) => (
                          <article className={`candidate ${candidate.status}`} key={candidate.candidate_id}>
                            <div>
                              <span>{candidate.status}</span>
                              <strong>{candidate.label}</strong>
                            </div>
                            <p>{candidate.answers}</p>
                            <p>
                              Needs {candidate.required_columns.map((column) => (
                                `${column.slot}: ${column.name}`
                              )).join(" · ")}
                            </p>
                            {candidate.status === "rejected" && (
                              <ul>
                                {candidate.reasons.map((reason) => (
                                  <li key={reason.reason_code}>
                                    <code>{reason.reason_code}</code> {reason.reason}
                                  </li>
                                ))}
                              </ul>
                            )}
                            {candidate.status === "eligible" &&
                              candidate.required_columns.some((column) => (
                                column.slot === "dimension" && column.name === "region"
                              )) &&
                              candidate.required_columns.some((column) => (
                                column.slot === "measure" && column.name === "revenue"
                              )) && (
                                <button
                                  data-testid="activate-workflow"
                                  disabled={sourceBusy || activation?.candidate_id === candidate.candidate_id}
                                  onClick={() => void activateCandidate(item, candidate)}
                                  type="button"
                                >
                                  {activation?.candidate_id === candidate.candidate_id
                                    ? "Active"
                                    : "Activate first workflow"}
                                </button>
                              )}
                          </article>
                        ))}
                        {discovery.rejections.map((reason) => (
                          <article className="candidate rejected" key={reason.reason_code}>
                            <div><span>rejected</span><strong>Missing workflow role</strong></div>
                            <p><code>{reason.reason_code}</code> {reason.reason}</p>
                          </article>
                        ))}
                      </div>
                      <details className="egress-policy">
                        <summary>
                          Model access: {discovery.columns.filter((column) => column.model_egress.allowed).length} of {discovery.columns.length} columns allowed
                        </summary>
                        <p>Model egress is denied unless an administrator allowlists a non-restricted column.</p>
                        <ul>
                          {discovery.columns.map((column) => (
                            <li key={column.name}>
                              <strong>{column.name}</strong>
                              <span>{column.role} · {column.model_egress.classification}</span>
                              <code>{column.model_egress.reason_code}</code>
                            </li>
                          ))}
                        </ul>
                      </details>
                      <p className="candidate-evidence">
                        Scoped as {discovery.data_plane_evidence.principal} · {discovery.data_plane_evidence.row_count.toLocaleString()} rows · read-only EXPLAIN
                      </p>
                    </div>
                  )}
                  {datasetId && activation?.dataset_id === datasetId && (
                    <section className="active-workflow" data-testid="active-workflow">
                      <div>
                        <div>
                          <span>Active workflow</span>
                          <strong>Region revenue ranking</strong>
                          <p>Runs against the chart selection first, then the BI region filter, and stores its full state.</p>
                        </div>
                        <button
                          data-testid="run-workflow"
                          disabled={!state || sourceBusy}
                          onClick={() => void runActiveWorkflow()}
                          type="button"
                        >
                          {sourceBusy ? "Running…" : "Run current BI state"}
                        </button>
                      </div>
                      {workflowRuns[0] && (
                        <div className="workflow-result" data-testid="workflow-result">
                          <p>
                            {workflowRuns[0].input.regions.length
                              ? `Filter: ${workflowRuns[0].input.regions.join(", ")}`
                              : "Filter: all regions"}
                          </p>
                          <table>
                            <thead>
                              <tr><th>Rank</th><th>Region</th><th>Revenue</th><th>Rows</th></tr>
                            </thead>
                            <tbody>
                              {workflowRuns[0].result.rows.map((row) => (
                                <tr key={`${row.rank}:${row.region ?? "null"}`}>
                                  <td>{row.rank}</td>
                                  <td>{row.region === null ? "Null" : row.region || "Empty"}</td>
                                  <td>{row.revenue}</td>
                                  <td>{row.contributing_rows}</td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                          <details>
                            <summary>
                              Run evidence · revision {workflowRuns[0].evidence.analysis_state.revision}
                            </summary>
                            <pre data-testid="workflow-evidence">
                              {JSON.stringify(workflowRuns[0].evidence, null, 2)}
                            </pre>
                          </details>
                        </div>
                      )}
                    </section>
                  )}
                </article>
              );
            })}
          </div>
        </div>
        </section>
      )}

      {!sourceView && !workflowView && (
        <>
          <div className="analysis-layout">
            <section className="analysis-bi" aria-label={t("BI 대시보드", "BI dashboard")}>
              <div className="analysis-panel-head">
                <b>{session?.dashboard?.name ? t(session.dashboard.name, englishLabel(session.dashboard.name)) : t("대시보드", "Dashboard")}</b>
                <span className="live-revision" key={state?.revision} data-event={source} role="status">
                  {syncError ? t("동기화 대기", "Sync pending") : state ? `${t("실시간 상태", "Live state")} v${state.revision}` : t("연결 중", "Connecting")}
                </span>
              </div>
              {dashboardUrl ? <iframe key={dashboardUrl} title={t("대화에 연결된 BI 대시보드", "Dashboard connected to chat")} src={dashboardUrl} /> : <p>{t("데이터 소스에서 대시보드를 연결하세요.", "Connect a dashboard from Data sources.")}</p>}
            </section>
            <div className="analysis-assistant"><div className="analysis-panel-head"><b>TwinBI Assistant</b>
      <label className="chat-mode">{t("대화 경로", "Chat mode")}
        <select aria-label={t("대화 경로", "Chat mode")} value={chatMode} onChange={(event) => {
          setChatMode(event.target.value);
          const url = new URL(location.href);
          if (event.target.value !== "legacy") url.searchParams.set("chat_mode", event.target.value);
          else url.searchParams.delete("chat_mode");
          history.replaceState(null, "", url);
        }}><option value="legacy">{t("기존 workflow 대화", "Workflow conversation")}</option><option value="evidence">{t("근거 검색 · 모델 없음 (직접 의도 지정)", "Evidence retrieval · specify intent")}</option><option value="resolver">{t("Context Resolver · 로컬 모델로 질문 해석", "Context Resolver · local model")}</option></select>
      </label></div>
      <div className="analysis-conversation">
      {(chatMode === "evidence" || chatMode === "resolver") && session && !session.dashboard &&
        <p role="status">{t("연결된 BI 대시보드가 없습니다. 데이터 소스를 연결하고 대시보드를 선택하세요.", "Connect a data source and select a BI dashboard to start asking questions.")}</p>}
      {(chatMode === "evidence" || chatMode === "resolver") && session?.dashboard && <EvidenceChat key={`${chatMode}-${session.session_id}/${session.dashboard?.superset_dashboard_id}`} session={session} state={state} ready={Boolean(state&&!syncError)} request={request} resolverMode={chatMode === "resolver"} onInspect={setInspectedTurn} onPreparePeriod={costDashboard ? setPeriodEvidence : undefined} />}
      {(chatMode === "evidence" || chatMode === "resolver") && costDashboard && session && periodEvidence && <WorkflowChat key={`period-${session.session_id}/${session.dashboard?.superset_dashboard_id}/${periodEvidence.turn_id}`} session={session} state={state} ready={Boolean(state&&!syncError)} request={request} evidenceTurn={periodEvidence} />}
      {chatMode === "legacy" && costDashboard && session && <WorkflowChat key={`${session.session_id}/${session.dashboard?.superset_dashboard_id}`} session={session} state={state} ready={Boolean(state&&!syncError)} request={request} />}
      {chatMode === "legacy" && costDashboard && <details className="cost-test" data-testid="cost-test"><summary>{t("기존 원가 직접 요약 · 별도 test-run", "Direct cost summary · separate test run")}</summary>
        <h2>{t("원가 요약 · deterministic test-run", "Cost summary · deterministic test run")}</h2>
        <p>{t("BI에서 상품과 완결 월 1개를 선택하세요. 상품 미선택은 A/B 전체입니다. 이 버튼은 모델이나 발행 절차 없이 직접 요약합니다.", "Choose a product and a closed month in BI. With no product selected, the summary covers both A and B. This queries the summary directly.")}</p>
        <p>{t("전월 비교·월별 변화 charts는 월 filter와 무관한 전체 완결월 추이입니다. 아래 요약은 선택 월과 직전 달만 사용합니다.", "Trend charts show all closed months. The summary below uses the selected month and the previous month.")}</p>
        <button disabled={costBusy || !state || Boolean(syncError)} onClick={() => void runCost()} type="button">{costBusy ? t("조회 중…", "Querying…") : t("현재 BI 범위 원가 요약", "Summarize costs for this BI scope")}</button>
        {costError && <p role="alert">{costError}</p>}
        {costRuns.slice(0, 5).map((run) => <article key={run.run_id}>
          <h3>{run.input.products.join(", ")} · {run.input.current_month} {t("· 버전", "· revision")} {run.evidence.analysis_state.revision}</h3>
          <div className="cost-preview"><table><thead><tr><th>{t("지표", "Metric")}</th><th>{t("선택 월", "Selected month")}</th><th>{t("전월", "Previous month")} {run.input.comparison_month}</th></tr></thead><tbody>
            {([
              ['quantity', t("수량 (ea)", "Quantity (ea)")], ['revenue', t("매출 (KRW)", "Revenue (KRW)")],
              ['cogs', t("판매원가 (KRW)", "Cost of goods sold (KRW)")], ['gross_profit', t("매출총이익 (KRW)", "Gross profit (KRW)")],
              ['margin_rate', t("마진율", "Margin")], ['unit_cost', t("가중 단위원가 (KRW/ea)", "Weighted unit cost (KRW/ea)")],
              ['target_gap', t("45% 목표 대비 이익 (합성 정책)", "Profit against 45% target (synthetic policy)")],
            ] as const).map(([key, label]) => (
              <tr key={key}>
                <th>{label}</th>
                <td>{costNumber(key, run.result.current[key])}</td>
                <td>{run.result.comparison ? costNumber(key, run.result.comparison[key]) : t("비교 데이터 없음", "No comparison data")}</td>
              </tr>
            ))}
          </tbody></table></div>
          <details><summary>{t("원가 실행 근거 · 변경되지 않는 snapshot", "Cost run evidence · saved snapshot")}</summary><pre>{JSON.stringify(run, null, 2)}</pre></details>
        </article>)}
      </details>}

      {chatMode === "legacy" && !costDashboard && <section className="chat legacy-chat" aria-label="Chat">
        <div className="chat-heading">
          <div>
            <h2>{t("대화", "Conversation")}</h2>
            <p>{costDashboard ? t("현재 BI 범위로 질문을 기록합니다. W1 원가 계산은 위 test-run을 사용하세요.", "Record a question for the current BI scope. Use the test run above for a direct cost calculation.") : "Click a region in the standalone BI chart, change a filter or tab, then ask a question here."}</p>
          </div>
          <span>{turns.length} {turns.length === 1 ? "turn" : "turns"}</span>
        </div>

        <div className="messages" role="log" aria-live="polite" ref={legacyLog}>
          {turns.length === 0 && !sending && (
            <div className="empty">
              <strong>{t("첫 질문을 입력하세요", "Ask your first question")}</strong>
              <p>{t("질문은 당시 탭, 필터, 차트 선택 및 버전과 함께 저장됩니다.", "It will be stored with the tab, filter, chart selection, and revision visible above.")}</p>
            </div>
          )}
          {turns.map((turn) => (
            <div className="turn" key={turn.turn_id}>
              <article className="message user-message">
                <span>{t("사용자", "You")}</span>
                <p>{turn.user_message}</p>
              </article>
              <article className="message assistant-message">
                <span>TwinBI</span>
                {turn.evidence ? <EvidenceAnswer turn={turn.evidence} /> : <p>{turn.assistant_message}</p>}
                {turn.agent && (
                  <details>
                    <summary>
                      {t("로컬 에이전트 ·", "Local Agent ·")} {turn.agent.decision}
                    </summary>
                    <pre data-testid="agent-evidence">
                      {JSON.stringify(turn.agent, null, 2)}
                    </pre>
                  </details>
                )}
                <details>
                  <summary>{t("상태 근거 · 버전", "State evidence · revision")} {turn.state_revision}</summary>
                  <pre data-testid="turn-evidence">
                    {JSON.stringify(turn.analysis_state, null, 2)}
                  </pre>
                </details>
              </article>
            </div>
          ))}
          {sending && <div className="turn pending-turn">
            <article className="message user-message"><p>{sending}</p></article>
            <article className="message assistant-message pending-answer"><span>TwinBI</span>
              <ChatProgress text={t("대시보드 맥락으로 질문을 처리하고 있어요…", "Checking your question against the current dashboard…")} />
            </article>
          </div>}
          {chatError && <p role="alert">{chatError}</p>}
        </div>

        <form className="message-composer" onSubmit={sendMessage}>
          <ChatInput label="Message" value={message} onChange={setMessage} canSend={canSend} testIds />
        </form>
          </section>}
          </div>
          <details open className="agent-context" data-testid="agent-context">
        <summary>
          <span>{t("모델이 보는 맥락", "What the model sees")}</span>
          <strong data-testid="agent-context-summary">
            {tabLabel(state, t)} · {selectionLabel(state, t)}
          </strong>
        </summary>
        <div className="agent-context-body">
          <div className="context-trace" aria-live="polite">
            <span>{t("대시보드 필터", "Dashboard filters")}</span>
            <strong data-testid="context-scope">{filterLabel(state, t)}</strong>
            <span>{t("차트 선택", "Chart selection")}</span>
            <strong key={state?.revision} data-event={source}>{selectionLabel(state, t)}</strong>
            {inspectedTurn && <>
              <span>{t("선택한 질문", "Inspected turn")}</span>
              <strong>{inspectedTurn.message} · v{inspectedTurn.question_state.revision}</strong>
              <span>{t("인용한 AER", "Cited AERs")}</span>
              <strong>{[...new Set(inspectedTurn.cards.map(card => card.evidence_id))].join(", ") || t("없음", "None")}</strong>
            </>}
          </div>
          <details className="state-details">
            <summary>{t("상태 출처와 조회 시각", "State origin and observation time")}</summary>
          <dl className="agent-context-grid">
            {costDashboard && <>
              <div><dt>{t("원가 범위", "Cost scope")}</dt><dd>{t("한빛상품 · KRW · ea · FIFO / perpetual", "Hanbit Trading · KRW · ea · FIFO / perpetual")}</dd></div>
              <div><dt>{t("분석 정책", "Analysis policy")}</dt><dd>{t("매출총이익 / 매출 · 가중 단위원가 · 목표 마진율 45% (합성 시나리오)", "Gross profit / revenue · weighted unit cost · target margin 45% (synthetic scenario)")}</dd></div>
              <div><dt>{t("기간 의미", "Time scope")}</dt><dd>{t("요약은 선택 월과 직전 달. BI 전월 비교·월별 변화 charts는 월 filter를 적용하지 않는 전체 완결월 추이.", "The summary covers the selected month and the preceding month. Trend charts show all closed months.")}</dd></div>
            </>}
            <div>
              <dt>{t("대시보드 범위", "Dashboard scope")}</dt>
              <dd>{t("대시보드 #", "Dashboard #")}{state?.superset_dashboard_id ?? "—"} {t("작업공간", "in")} {state?.workspace_id ?? "—"}</dd>
            </div>
            <div>
              <dt>{t("현재 화면", "Active view")}</dt>
              <dd data-testid="agent-context-tab">{tabLabel(state, t)}</dd>
            </div>
            <div>
              <dt>{t("적용된 필터", "Applied filter")}</dt>
              <dd data-testid="agent-context-filter">{filterLabel(state, t)}</dd>
            </div>
            <div>
              <dt>{t("차트 선택", "Chart selection")}</dt>
              <dd data-testid="agent-context-selection">{selectionLabel(state, t)}</dd>
            </div>
            <div>
              <dt>{t("선택 출처", "Selection source")}</dt>
              <dd>{state?.chart_selection ? "Superset cross-filter data mask" : "No explicit selection"}</dd>
            </div>
            <div>
              <dt>{t("상태 근거", "State evidence")}</dt>
              <dd data-testid="agent-context-evidence">
                {t("버전", "Revision")} {state?.revision ?? 0} · {sourceLabel(source)}
              </dd>
            </div>
            <div>
              <dt>{t("최근 관찰 시각", "Last observed")}</dt>
              <dd><time dateTime={state?.observed_at}>{observedLabel(state)}</time></dd>
            </div>
          </dl>
          <aside>
            <strong>{t("포함되지 않는 정보", "Not included yet")}</strong>
            <p>{t("BI 동작만으로 마우스 위치, 차트 원시 값, 선택한 표 행이나 쿼리 결과를 추론하지 않습니다.", "Hover state, raw chart values, selected table rows, and query results are not inferred from BI interactions.")}</p>
          </aside>
          </details>
        </div>
      </details>

            </div>
          </div>
        </>
      )}

      {!sourceView && !workflowView && (
        <section className="source-summary" data-testid="source-summary">
          <div>
            <span>{t("데이터 소스", "Data sources")}</span>
            <strong>{sources.length} {t("개 연결", "connected")}</strong>
          </div>
          <a href={sourcesUrl}>{t("데이터 소스 관리", "Manage data sources")}</a>
        </section>
      )}

      {workflowView && session && <WorkflowEditor session={session} sources={sources} state={state} request={request} onDirtyChange={setWorkflowDirty} />}

      <style>{`
        main.analysis-shell {max-width:1800px;padding:16px clamp(12px,2vw,32px);background:#eef1f5}
        .analysis-shell > header {background:white;border-bottom:1px solid #e3e7ed;padding:12px 18px;align-items:center}
        .analysis-shell > header h1 {font-size:20px;margin:2px 0}
        .analysis-shell .header-actions {flex-direction:row;align-items:center;flex-wrap:wrap}
        .analysis-layout {display:grid;grid-template-columns:minmax(0,3fr) minmax(360px,2fr);gap:14px;align-items:start}
        .analysis-bi,.analysis-assistant {min-width:0;border:1px solid #e3e7ed;border-radius:12px;background:white;overflow:hidden}
        .analysis-panel-head {display:flex;align-items:center;justify-content:space-between;padding:12px 16px;border-bottom:1px solid #e3e7ed}
        .analysis-panel-head span {color:#0066cc;font:600 13px monospace}
        .analysis-bi iframe {width:100%;height:clamp(580px,80vh,1100px);border:0;display:block}
        .analysis-assistant .chat-mode {padding:8px 14px}
        .analysis-assistant .chat {margin:0;border:none;box-shadow:none}
        .analysis-assistant details.agent-context {margin:0;border:0;border-radius:0;background:#0e1726;color:#e4edf8;font:13px/1.5 ui-monospace,monospace}
        .analysis-assistant .agent-context :is(dt,h2,summary,strong) {color:#8bbcff}
        .analysis-assistant .agent-context :is(dd,p,time) {color:#c9d4e3}
        .analysis-assistant .agent-context :is(summary,aside,.agent-context-grid > div) {background:#142238}
        .analysis-assistant .agent-context-body {max-height:300px;overflow:auto}
        .analysis-assistant .user-message {background:#0066cc;color:white}
        .analysis-assistant .user-message span {color:white}
        @media(max-width:900px){.analysis-layout{grid-template-columns:1fr}.analysis-bi iframe{height:58vh}.analysis-shell > header{flex-wrap:wrap}}
        :root { color: #172033; background: #f4f6fa; font: 15px system-ui, sans-serif; }
        * { box-sizing: border-box; }
        body { margin: 0; }
        main { max-width: 1040px; margin: auto; padding: 36px 24px; }
        .language-switch { display: inline-flex; gap: 2px; padding: 2px; border-radius: 7px; background: #f5f5f7; }
        .language-switch button { font: inherit; font-size: 13px; border: 0; padding: 4px 9px; border-radius: 5px; color: #333; background: transparent; }
        .language-switch button[aria-pressed="true"] { color: white; background: #0066cc; }
        header { display: flex; align-items: flex-start; justify-content: space-between; gap: 18px; }
        header > div:first-child { min-width: 0; flex: 1; }
        .header-actions { display: flex; align-items: flex-end; flex-direction: column; gap: 10px; }
        .app-nav { display: flex; overflow: hidden; border: 1px solid #cfd6e6; border-radius: 9px; background: white; }
        .app-nav a { padding: 9px 12px; border-radius: 0; color: #4f5d73; background: white; text-decoration: none; font-size: 13px; font-weight: 750; white-space: nowrap; }
        .app-nav a + a { border-left: 1px solid #e2e6ed; }
        .app-nav a[aria-current="page"] { color: white; background: #3346c8; }
        .app-nav a:focus-visible { position: relative; outline: 3px solid #aeb8ff; outline-offset: -3px; }
        .identity-actions { display: flex; align-items: center; gap: 9px; color: #657087; font-size: 12px; }
        .identity-actions button { padding: 5px 8px; color: #4f5d73; border: 1px solid #d8dce5; background: white; font-size: 12px; }
        .agent-status { padding: 7px 10px; border-radius: 999px; font-size: 12px; font-weight: 750; white-space: nowrap; }
        .agent-status.starting { color: #58657a; background: #e9edf3; }
        .agent-status.ready { color: #147a4b; background: #e4f5eb; }
        .agent-status.unavailable { color: #b42318; background: #fff0ee; }
        h1 { margin: 4px 0 8px; font-size: 34px; }
        h2 { margin: 0 0 5px; }
        p { margin: 0; color: #58657a; line-height: 1.55; }
        .eyebrow { color: #4455cc; font-weight: 700; letter-spacing: .04em; text-transform: uppercase; }
        a, button { font: inherit; }
        a { color: white; background: #3346c8; padding: 12px 16px; border-radius: 8px; text-decoration: none; font-weight: 700; white-space: nowrap; }
        .context { display: grid; grid-template-columns: repeat(6, 1fr); gap: 1px; margin: 28px 0 18px; overflow: hidden; border: 1px solid #d9dfeb; border-radius: 10px; background: #d9dfeb; }
        .context div { min-width: 0; padding: 14px 16px; background: white; }
        .context span, .message > span { display: block; margin-bottom: 6px; color: #68758a; font-size: 12px; font-weight: 700; text-transform: uppercase; }
        .context strong { display: block; overflow: hidden; text-overflow: ellipsis; }
        .good { color: #147a4b; }
        .bad { color: #b42318; }
        .source-summary { display: flex; align-items: center; justify-content: space-between; gap: 18px; margin: 0 0 18px; padding: 14px 18px; border: 1px solid #cfd6e6; border-radius: 10px; background: white; }
        .source-summary div { display: flex; align-items: baseline; gap: 10px; }
        .source-summary span { color: #68758a; font-size: 12px; font-weight: 800; letter-spacing: .04em; text-transform: uppercase; }
        .source-summary a { color: #3346c8; font-size: 13px; font-weight: 750; }
        .sources-page { margin-top: 28px; overflow: hidden; border: 1px solid #cfd6e6; border-radius: 12px; background: white; box-shadow: 0 10px 30px rgb(30 43 74 / 5%); }
        .sources-page-heading { display: flex; align-items: center; justify-content: space-between; gap: 18px; padding: 20px; }
        .sources-page-heading h2 { margin: 0 0 4px; }
        .sources-page-heading strong, .sources-page-heading p { color: #58657a; }
        .data-sources-body { display: grid; gap: 18px; padding: 20px; border-top: 1px solid #e6eaf1; background: #fafbfc; }
        .source-actions { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
        .upload-control, .database-connect { padding: 16px; border: 1px solid #dfe4ed; border-radius: 10px; background: white; }
        .upload-control > label, .database-connect > summary { display: block; margin-bottom: 10px; color: #172033; font-weight: 750; }
        .upload-control > div { display: flex; align-items: center; gap: 10px; }
        .upload-control input { min-width: 0; flex: 1; }
        .upload-control p, .database-connect > p { margin-top: 9px; font-size: 12px; }
        .database-connect > summary { cursor: pointer; }
        .database-connect form { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-top: 14px; }
        .database-connect label { display: grid; gap: 5px; color: #58657a; font-size: 12px; font-weight: 700; }
        .database-connect button { align-self: end; }
        input, select { min-width: 0; border: 1px solid #cdd5e2; border-radius: 7px; padding: 9px 10px; color: #172033; background: white; font: inherit; }
        input:focus, select:focus { outline: 3px solid #dfe3ff; border-color: #5364d7; }
        .source-error { padding: 11px 13px; border-radius: 8px; background: #fff0ee; }
        .source-list { display: grid; gap: 12px; }
        .source-empty { padding: 18px; border: 1px dashed #cfd6e6; border-radius: 9px; text-align: center; }
        .source-card { padding: 16px; border: 1px solid #dfe4ed; border-radius: 10px; background: white; }
        .source-card-heading { display: flex; align-items: flex-start; justify-content: space-between; gap: 18px; }
        .source-card-heading span { color: #68758a; font-size: 12px; font-weight: 750; text-transform: uppercase; }
        .source-card-heading h3 { margin: 3px 0 4px; font-size: 17px; }
        .source-card-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 14px; }
        .source-card-actions button { padding: 7px 11px; color: #3346c8; border: 1px solid #cfd5fa; background: #f2f4ff; font-size: 13px; }
        .source-card-actions a { padding: 8px 11px; font-size: 13px; }
        .source-card-actions .danger-button { color: #b42318; border-color: #f0c6c1; background: #fff5f4; }
        .mapping-contract { margin-top: 14px; padding: 12px; border-radius: 8px; background: #f4f6fa; }
        .mapping-contract p { margin-top: 4px; font-size: 12px; }
        .catalog { margin-top: 14px; padding-top: 14px; border-top: 1px solid #e6eaf1; }
        .catalog > div { display: flex; flex-wrap: wrap; gap: 8px 16px; color: #58657a; font-size: 13px; }
        .catalog ul { display: grid; grid-template-columns: repeat(3, 1fr); gap: 7px; margin: 12px 0 0; padding: 0; list-style: none; }
        .catalog li { min-width: 0; padding: 9px 10px; border-radius: 7px; background: #f4f6fa; }
        .catalog li strong, .catalog li span { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .catalog li span { margin-top: 3px; color: #68758a; font-size: 11px; }
        .catalog:has(> .cost-preview-table) { overflow-x: auto; }
        .cost-preview-table { width: 100%; min-width: 560px; margin-top: 12px; border-collapse: collapse; font-size: 13px; }
        .cost-preview-table th, .cost-preview-table td { padding: 9px 12px; border-bottom: 1px solid #e6eaf1; text-align: left; white-space: nowrap; }
        .cost-preview-table th { color: #58657a; }
        .cost-preview-table th:nth-child(n+3), .cost-preview-table td:nth-child(n+3) { text-align: right; font-variant-numeric: tabular-nums; }
        .workflow-discovery { margin-top: 14px; padding-top: 14px; border-top: 1px solid #e6eaf1; }
        .workflow-heading { display: flex; align-items: flex-start; justify-content: space-between; gap: 16px; }
        .workflow-heading > span { color: #68758a; font-size: 12px; }
        .candidate-list { display: grid; gap: 8px; max-height: 420px; margin-top: 12px; overflow: auto; }
        .candidate { padding: 11px 12px; border: 1px solid #dfe4ed; border-radius: 8px; background: #fafbfc; }
        .candidate.eligible { border-left: 3px solid #188756; }
        .candidate.rejected { border-left: 3px solid #b0b8c7; }
        .candidate > div { display: flex; align-items: baseline; gap: 9px; }
        .candidate > div span { color: #68758a; font-size: 11px; font-weight: 800; text-transform: uppercase; }
        .candidate p { margin-top: 5px; font-size: 12px; }
        .candidate ul { margin: 7px 0 0; padding-left: 20px; color: #58657a; font-size: 12px; }
        .candidate > button { margin-top: 9px; padding: 7px 11px; font-size: 12px; }
        code { padding: 1px 4px; border-radius: 4px; color: #344054; background: #eef1f5; font-size: 11px; }
        .egress-policy { margin-top: 12px; padding: 11px 12px; border-radius: 8px; background: #f2f4f8; }
        .egress-policy summary { cursor: pointer; color: #344054; font-size: 12px; font-weight: 750; }
        .egress-policy > p { margin-top: 7px; font-size: 12px; }
        .egress-policy ul { display: grid; grid-template-columns: repeat(2, 1fr); gap: 6px; margin: 10px 0 0; padding: 0; list-style: none; }
        .egress-policy li { display: grid; grid-template-columns: 1fr auto; gap: 2px 8px; padding: 8px; background: white; border-radius: 6px; }
        .egress-policy li span { color: #68758a; font-size: 11px; }
        .egress-policy li code { grid-column: 2; grid-row: 1 / 3; align-self: center; }
        .candidate-evidence { margin-top: 10px; font-size: 11px; }
        .active-workflow { margin-top: 14px; padding: 14px; border: 1px solid #b9d8c8; border-radius: 9px; background: #f4fbf7; }
        .active-workflow > div:first-child { display: flex; align-items: center; justify-content: space-between; gap: 18px; }
        .active-workflow span { display: block; color: #147a4b; font-size: 11px; font-weight: 800; text-transform: uppercase; }
        .active-workflow strong { display: block; margin: 3px 0; }
        .active-workflow p { font-size: 12px; }
        .workflow-result { margin-top: 14px; padding-top: 12px; border-top: 1px solid #cfe3d8; }
        .workflow-result table { width: 100%; margin-top: 8px; border-collapse: collapse; font-size: 12px; }
        .workflow-result th, .workflow-result td { padding: 7px 8px; border-bottom: 1px solid #dbe9e1; text-align: left; }
        .workflow-result th { color: #58657a; font-size: 10px; text-transform: uppercase; }
        .workflow-result details { margin-top: 10px; }
        .workflow-result summary { cursor: pointer; color: #147a4b; font-size: 12px; font-weight: 750; }
        .agent-context { margin: 0 0 18px; overflow: hidden; border: 1px solid #cfd6e6; border-radius: 12px; background: white; box-shadow: 0 10px 30px rgb(30 43 74 / 5%); }
        .agent-context > summary { display: flex; align-items: center; gap: 16px; padding: 17px 20px; color: #172033; cursor: pointer; list-style: none; }
        .agent-context > summary::-webkit-details-marker { display: none; }
        .agent-context > summary::after { content: "＋"; margin-left: auto; color: #4455cc; font-size: 18px; }
        .agent-context[open] > summary::after { content: "−"; }
        .agent-context > summary span { color: #4455cc; font-size: 12px; font-weight: 800; letter-spacing: .04em; text-transform: uppercase; white-space: nowrap; }
        .agent-context > summary strong { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .agent-context-body { display: grid; gap: 18px; padding: 20px; border-top: 1px solid #e6eaf1; background: #fafbfc; }
        .dashboard-picker { display: flex; align-items: center; gap: 12px; margin: 18px 0; }
        .dashboard-picker select { max-width: 70%; padding: 8px; }
        .cost-test { margin-bottom: 18px; padding: 20px; border: 1px solid #cfd6e6; border-radius: 12px; background: white; }
        .cost-test article { margin-top: 20px; }
        .cost-test pre { max-height: 320px; overflow: auto; }
        .agent-context-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 1px; margin: 0; overflow: hidden; border: 1px solid #e0e5ee; border-radius: 9px; background: #e0e5ee; }
        .agent-context-grid div { padding: 14px 16px; background: white; }
        .agent-context-grid div:last-child { grid-column: 1 / -1; }
        .agent-context-grid dt { margin-bottom: 5px; color: #68758a; font-size: 12px; font-weight: 700; text-transform: uppercase; }
        .agent-context-grid dd { margin: 0; font-weight: 650; }
        .agent-context aside { padding: 13px 15px; border-left: 3px solid #9aa6bd; background: #f0f2f6; }
        .agent-context aside strong { display: block; margin-bottom: 3px; font-size: 13px; }
        .agent-context aside p { font-size: 13px; }
        .chat { overflow: hidden; border: 1px solid #d9dfeb; border-radius: 12px; background: white; box-shadow: 0 10px 30px rgb(30 43 74 / 6%); }
        .chat-heading { display: flex; align-items: center; justify-content: space-between; gap: 24px; padding: 20px 22px; border-bottom: 1px solid #e6eaf1; }
        .chat-heading > span { color: #68758a; font-size: 13px; white-space: nowrap; }
        .messages { min-height: 360px; max-height: 540px; overflow-y: auto; padding: 24px; background: #fafbfc; }
        .empty { display: grid; min-height: 290px; place-content: center; gap: 8px; text-align: center; }
        .turn + .turn { margin-top: 24px; }
        .message { width: min(76%, 680px); padding: 14px 16px; border-radius: 12px; }
        .message p { color: inherit; white-space: pre-wrap; overflow-wrap: anywhere; }
        .user-message { margin-left: auto; color: white; background: #3346c8; border-bottom-right-radius: 4px; }
        .user-message > span { color: #dce1ff; }
        .assistant-message { margin-top: 10px; background: white; border: 1px solid #dfe4ed; border-bottom-left-radius: 4px; }
        .assistant-message details { margin-top: 12px; padding-top: 10px; border-top: 1px solid #e6eaf1; }
        .assistant-message summary { color: #4455cc; cursor: pointer; font-size: 13px; font-weight: 700; }
        pre { max-height: 260px; margin: 12px 0 0; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; color: #344054; font-size: 12px; line-height: 1.5; }
        .chat > form { padding: 18px 20px; border-top: 1px solid #e6eaf1; }
        textarea { width: 100%; resize: vertical; border: 1px solid #cdd5e2; border-radius: 9px; padding: 12px 13px; color: #172033; background: white; font: inherit; line-height: 1.5; }
        textarea:focus { outline: 3px solid #dfe3ff; border-color: #5364d7; }
        .composer-footer { display: flex; align-items: center; justify-content: space-between; gap: 20px; margin-top: 10px; }
        .hint { color: #68758a; font-size: 13px; }
        button { border: 0; border-radius: 8px; padding: 10px 22px; color: white; background: #3346c8; font-weight: 700; cursor: pointer; }
        button:disabled { cursor: not-allowed; opacity: .45; }
        @media (max-width: 760px) {
          .app-nav { max-width: 100%; overflow-x: auto; }
          .context { grid-template-columns: 1fr 1fr; }
          .source-summary { align-items: flex-start; flex-direction: column; }
          .source-actions, .database-connect form { grid-template-columns: 1fr; }
          .catalog ul { grid-template-columns: 1fr 1fr; }
          .egress-policy ul { grid-template-columns: 1fr; }
          .active-workflow > div:first-child { align-items: stretch; flex-direction: column; }
          .agent-context > summary strong { white-space: normal; }
          .agent-context-grid { grid-template-columns: 1fr; }
          .agent-context-grid div:last-child { grid-column: auto; }
          .message { width: 92%; }
          .composer-footer { align-items: flex-end; flex-direction: column; }
        }
        @media (max-width: 560px) {
          header { flex-direction: column; }
          .header-actions { width: 100%; align-items: flex-start; flex-direction: column-reverse; }
        }
        @media (max-width: 480px) {
          .catalog ul { grid-template-columns: 1fr; }
          .upload-control > div { align-items: stretch; flex-direction: column; }
        }
      `}</style>
    </main>
  );
}

createRoot(document.getElementById("root")!).render(<LanguageProvider><App /></LanguageProvider>);
