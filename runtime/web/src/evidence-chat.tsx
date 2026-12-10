import { ChatInput, ChatProgress } from "./chat-input";
import { FormEvent, useEffect, useLayoutEffect, useRef, useState } from "react";
import { demoQuestions, englishAnswer, englishLabel, englishValue } from "./evidence-language";
import { QuestionExamples, useLanguage, type Translate } from "./language";
import type { CanonicalState, LocalSession } from "./main";
import "./evidence-chat.css";

type Request = <T>(url: string, init?: RequestInit) => Promise<T>;
type EvidencePoint = { dimensions: Record<string, string>; value: string | null; display: string; path: string };
type Intent = {
  metric: string;
  operation: "value" | "table" | "rank" | "months";
  scope: "current" | "previous" | "compare";
};
export type EvidenceTurn = {
  protocol?: string;
  analysis_status?: string;
  model_called?: boolean;
  formatter_model_called?: boolean;
  turn_id: string;
  status: "resolving" | "resolved" | "ambiguous" | "needs_evidence" | "unsupported" | "failed";
  message: string;
  intent: Intent;
  question_state: CanonicalState;
  parent_turn_id: string | null;
  selected: string[];
  assistant_message: string;
  reason?: string;
  resolver?: { model_called: boolean; model_selection_accepted?: boolean; semantic_intent_accepted?: boolean; fallback_used?: boolean; model_output_contract?: string; model_plan_selection?: unknown; catalog_decision?: unknown; model_decision?: unknown; native_constraint?: { method?: string; metric_support_counts: Record<string, number>; metric_operation_support_counts?: Record<string, Record<string, number>>; native_address_count: number; selected: { target_address_count: number; target_forced: boolean; native_membership: boolean } | null }; final_status?: string; error?: string; outbound_payload?: unknown; outbound_payload_hash?: string; duration_ms?: number };
  decisions: Array<{ evidence_id: string; reason: string; selected: boolean }>;
  cards: Array<{
    evidence_id: string;
    role: string;
    scope: string;
    source: { dashboard: string; tab: string; chart: string; version?: string | null; node?: string | null };
    metric: { id: string; label: string; unit: string };
    values: EvidencePoint[];
    share_basis?: EvidencePoint[];
    queried_at: string | null;
    is_cached: boolean | null;
    cached_at: string | null;
    provenance: string;
    reason: string;
    limitation: string;
  }>;
  claims: Array<{ text: string; text_en?: string; citations: number[]; calculation: string; derivation_ref: string | null }>;
};
type Start = { message: string; idempotency_key: string; parent_turn_id?: string | null; intent?: Intent };

const reasons: Record<string, string> = {
  metric_mismatch: "다른 지표",
  unit_mismatch: "단위 불일치",
  policy_mismatch: "계산 정책 불일치",
  source_or_owner_mismatch: "다른 출처 또는 소유 범위",
  scope_mismatch: "질문 당시 상품·지역·기간과 다름",
  grain_or_period_mismatch: "집계 단위 또는 기간이 다름",
  refresh_required: "현재 답변용 조회 기한 만료 · 갱신 필요",
  multiple_targets: "대상 여러 개 · 범위 확인 필요",
  empty_result: "표에 값 없음",
  superseded_same_chart_scope: "같은 차트·범위의 새 조회로 대체됨",
  ambiguous_equal_candidates: "같은 순위의 다른 근거 · 확인 필요",
  equivalent_duplicate: "동일 근거 중복",
  lower_tab_or_link_rank: "관찰된 탭·연결 우선순위가 낮음",
  scope_metric_link_tab_match: "범위·지표·관찰된 연결과 일치",
  explicit_parent_history: "명시적으로 선택한 이전 질문 근거",
  explicit_parent_history_outside_recent_100: "최근 100개 밖의 이전 질문 근거를 소유권 재검사",
};
function scope(state: CanonicalState, t: Translate) {
  const native = state.filters.map((filter) => `${filter.column}: ${filter.values.join(", ")}`).join(" · ");
  const selection = state.chart_selection ? ` · ${t("선택 지역", "Selected region")}: ${state.chart_selection.values.join(", ")}` : "";
  return `${native || t("전체 범위", "All")}${selection}`;
}
function queried(at: string | null, t: Translate) {
  return at ? `${at} · ${t("실제 조회", "queried")}` : t("원래 조회 시각 확인 불가 · 이전 결과로만 사용", "Query time unavailable · historical result only");
}

export function EvidenceAnswer({ turn }: { turn: EvidenceTurn }) {
  const { language, t } = useLanguage();
  const label = (text: string) => language === "en" ? englishLabel(text) : text;
  const answer = (text: string) => language === "en" ? englishAnswer(text) : text;
  const value = (text: string) => language === "en" ? englishValue(text) : text;
  const cardScope = (text: string) => text.split(" · ").map(label).join(" · ");
  const details = useRef<HTMLDetailsElement>(null);
  function cite(index: number) {
    if (details.current) details.current.open = true;
    requestAnimationFrame(() => {
      const heading = document.getElementById(`evidence-${turn.turn_id}-${index}`);
      heading?.focus();
      heading?.scrollIntoView({ block: "nearest" });
    });
  }
  return <div className="evidence-answer" data-testid="evidence-answer">
    {turn.protocol === "d4-approved-period-v1" && <p>{t("승인 절차 실행 완료 · 분석", "Approved workflow completed ·")} {turn.analysis_status === "ready" ? t("기간 비교 근거 확인", "Period comparison verified") : t("자료 부족 또는 계산 불가", "Insufficient data or not computable")} {t("· 질문 분류 모델 호출", "· Classification model called:")} {turn.model_called ? t("있음", "yes") : t("없음", "no")} {t("· 답변 formatter 모델 호출 없음", "· No formatting model call")}</p>}
    {turn.claims.length ? turn.claims.map((claim, index) => <p key={index}>
      {language === "en" && claim.text_en ? claim.text_en : answer(claim.text)}{claim.citations.map((citation) => <button type="button" className="evidence-citation"
        aria-label={t(`근거 ${citation} 열기`, `Open citation ${citation}`)} key={citation} onClick={() => cite(citation)}>[{citation}]</button>)}
    </p>) : <p>{answer(turn.assistant_message)}</p>}
    {turn.cards.length > 0 && <details className="answer-evidence" ref={details}>
      <summary>
        <span>{turn.cards.map((card) => `${label(card.role)} · ${cardScope(card.scope)}`).join(" / ")}</span>
        <small>{[...new Set(turn.cards.map((card) => label(card.provenance)))].join(" + ")} · {t("근거 레코드", "Evidence records")}: {new Set(turn.cards.map((card) => card.evidence_id)).size} · {[...new Set(turn.cards.map((card) => queried(card.queried_at, t)))].join(" / ")}</small>
      </summary>
      <div className="evidence-card-grid">
        {turn.cards.map((card, index) => <section className="evidence-card" key={`${card.evidence_id}-${index}`}>
          <h3 id={`evidence-${turn.turn_id}-${index + 1}`} tabIndex={-1}>[{index + 1}] {label(card.role)} · {cardScope(card.scope)}</h3>
          <dl>
            <dt>{t("사용한 값 ·", "Value used ·")} {label(card.metric.label)}</dt>
            <dd>{(card.share_basis ?? card.values).map((point) => <p key={point.path}>{Object.values(point.dimensions).join(" · ")} {value(point.display)} <code>{point.path}</code></p>)}</dd>
            <dt>{t("분석 근거 레코드 (AER)", "Analytical Evidence Record (AER)")}</dt>
            <dd><code>{card.evidence_id}</code></dd>
            <dt>{t("출처 위치", "Source")}</dt><dd>{label(card.source.dashboard)} → {label(card.source.tab)} → {label(card.source.chart)}
              {card.source.version && ` · ${t("발행본", "Version")} ${card.source.version}`}{card.source.node && ` · ${t("단계", "Step")} ${card.source.node}`}</dd>
            <dt>{t("선택 이유", "Why this evidence was selected")}</dt><dd>{label(card.reason)}</dd>
            <dt>{t("조회 시점", "Query time")}</dt><dd>{queried(card.queried_at, t)}<br />{card.is_cached === true ? t("Superset cache 결과", "Superset cache hit") : card.is_cached === false ? t("Superset 비-cache 조회", "Fresh Superset query") : t("Superset cache 여부 미확인", "Cache status unknown")}
              {card.cached_at && ` · ${t("cache 시점", "Cached at")} ${card.cached_at}`}</dd>
            <dt>{t("한계", "Limits")}</dt><dd>{answer(card.limitation)}</dd>
          </dl>
        </section>)}
      </div>
      <section className="evidence-calculations"><h3>{t("값과 계산", "Values and calculations")}</h3>
        {turn.claims.map((claim, index) => <p key={index}>{value(label(claim.calculation))} {claim.citations.map((n) => `[${n}]`).join("")}</p>)}
        <p>{t("서로 다른 차트 조회를 같은 DB snapshot으로 간주하지 않습니다.", "Separate chart queries may reflect different database snapshots.")} {turn.protocol === "d4-approved-period-v1" ? t("명시적으로 승인한 실행의 같은 상품·두 기간 요약을 사용합니다. 모델에 수치는 보내지 않았고 후속 설명은 새 조회·MCP 없이 재사용합니다.", "The approved run summarizes the same product over two periods. Follow-ups reuse this evidence without additional MCP or data queries. No numeric results were sent to the model.") : turn.resolver ? t("모델은 질문의 의미만 해석하며 숫자는 검증된 근거로 표시합니다. 새 업무 query·MCP 없음.", "The model interprets the question. Verified records supply the numbers. No new business query or MCP call.") : t("새 업무 query·MCP·모델 호출 없음.", "No new business query, MCP or model call.")}</p>
      </section>
    </details>}
  </div>;
}

export function EvidenceChat({ session, state, ready, request, resolverMode = false, onPreparePeriod, onInspect }: {
  session: LocalSession; state: CanonicalState | null; ready: boolean; request: Request; resolverMode?: boolean;
  onPreparePeriod?: (turn: EvidenceTurn) => void;
  onInspect?: (turn: EvidenceTurn | null) => void;
}) {
  const { language, t } = useLanguage();
  const base = `/api/workspaces/${session.workspace_id}/sessions/${session.session_id}/dashboards/${session.dashboard!.superset_dashboard_id}/chat`;
  const cost = session.dashboard?.kind === "cost";
  const [turns, setTurns] = useState<EvidenceTurn[]>([]);
  const [selected, setSelected] = useState("");
  const [metric, setMetric] = useState(cost ? "gross_profit" : "category_revenue");
  const [operation, setOperation] = useState<Intent["operation"]>(cost ? "value" : "table");
  const [mode, setMode] = useState<Intent["scope"]>("current");
  const [parent, setParent] = useState("");
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [pending, setPending] = useState<Start | null>(null);
  const mounted = useRef(true);
  const inFlight = useRef(false);
  const log = useRef<HTMLDivElement>(null);
  const followLatest = useRef(true);
  useLayoutEffect(() => {
    if (followLatest.current && log.current) log.current.scrollTop = log.current.scrollHeight;
  }, [pending, turns, busy]);

  const historyVersion = useRef(0);
  async function load() {
    const version = ++historyVersion.current;
    try {
      const result = await request<{ turns: Array<{ evidence?: EvidenceTurn | null }> }>(`${base}/turns`);
      if (!mounted.current || version !== historyVersion.current) return;
      const records = result.turns.flatMap(turn => turn.evidence ? [turn.evidence] : []);
      setTurns(records);
      setSelected(current => records.some(turn => turn.turn_id === current) ? current : records.at(-1)?.turn_id || "");
    } catch (cause) {
      if (mounted.current && version === historyVersion.current) {
        setTurns([]); setError(cause instanceof Error ? cause.message : String(cause));
      }
    }
  }
  useEffect(() => {
    mounted.current = true;
    void load();
    return () => { mounted.current = false; };
  }, [base]);
  async function send(body: Start) {
    if (inFlight.current) return;
    inFlight.current = true;
    followLatest.current = true;
    setBusy(true); setError(""); setPending(body);
    try {
      const result = await request<EvidenceTurn>(`${base}/${resolverMode ? "context-turns" : "evidence-turns"}`, { method: "POST", body: JSON.stringify(body) });
      if (!mounted.current) return;
      historyVersion.current++;
      setTurns((current) => [...current.filter((turn) => turn.turn_id !== result.turn_id), result]);
      setSelected(result.turn_id); setPending(null);
    } catch (cause) {
      if (mounted.current) {
        if (cause instanceof Error && "status" in cause && [401, 403, 404].includes(Number(cause.status))) {
          historyVersion.current++;
          setTurns([]);
        }
        setError(cause instanceof Error ? cause.message : t("응답을 확인하지 못했습니다.", "Could not confirm the response."));
      }
    } finally {
      inFlight.current = false;
      if (mounted.current) setBusy(false);
    }
  }
  function submit(event: FormEvent) {
    event.preventDefault();
    if (!ready || inFlight.current || pending || !message.trim()) return;
    setMessage("");
    void send({ message: message.trim(), idempotency_key: crypto.randomUUID(),
      ...(resolverMode ? {} : { parent_turn_id: mode === "current" ? null : parent || null, intent: { metric, operation, scope: mode } }) });
  }
  const inspected = turns.find((turn) => turn.turn_id === selected);
  useEffect(() => {
    onInspect?.(inspected ?? null);
    return () => onInspect?.(null);
  }, [inspected, onInspect]);
  const semanticContract = inspected?.resolver?.model_output_contract === "d3-semantic-target-v1";
  const planContract = semanticContract || ["d3-factored-plan-v1", "d3-semantic-plan-v1", "d3-admissible-plan-v1", "d3-direct-ref-plan-v1", "d3-difference-ref-plan-v1"].includes(inspected?.resolver?.model_output_contract ?? "");
  const metrics = cost ? [["gross_profit", t("매출총이익", "Gross profit")], ["margin_ratio", t("마진율", "Margin")], ["unit_cost", t("가중 단위원가", "Weighted unit cost")],
    ["revenue", t("매출", "Revenue")], ["cogs", t("판매원가", "Cost of goods sold")], ["quantity", t("수량", "Quantity")]] : [["category_revenue", t("분류별 매출", "Revenue by category")], ["category_cost", t("분류별 원가", "Cost by category")], ["category_profit", t("분류별 이익", "Profit by category")]];
  return <section className="chat evidence-chat" aria-label={resolverMode ? t("Context Resolver 대화", "Context Resolver conversation") : t("근거 검색 대화", "Evidence conversation")}>
    <div className="chat-heading"><div><h2>{resolverMode ? t("Context Resolver · 로컬 모델", "Context Resolver · local model") : t("근거 검색 · 모델 없음", "Evidence retrieval · manual intent")}</h2>
      <p>{resolverMode ? t("현재 BI와 최근 완료 질문의 승인된 참조로 대상을 해석합니다. 모델 제안은 서버가 재검사합니다. 새 업무 query·MCP 없음.", "The local model interprets your question using the current dashboard and recent authorized references. The server verifies the proposed evidence.") : t("질문 의도를 직접 지정하는 D2 검사 경로입니다. 문장의 자연어 해석은 아직 하지 않습니다.", "Specify the metric, operation and scope for this retrieval.")}</p></div></div>
    <details className="retrieval-context"><summary>{t("이번 질문의 서버 맥락 · 근거 선택/제외 이유", "Question context and evidence selection")}</summary>
      <p>{t("현재 BI:", "Current BI:")} {state ? scope(state, t) : t("동기화 중", "Syncing")}</p>
      {inspected ? <>
        <p>{t("질문 당시:", "At question time:")} {scope(inspected.question_state, t)} {t("· 버전", "· revision")} {inspected.question_state.revision}</p>
        {planContract && !inspected.resolver?.catalog_decision ?
          <p>{t("해석된 계획 없음 ·", "No interpreted plan ·")} {inspected.status}</p> :
          <p>{planContract ? t("선택 주소에서 펼친 의도", "Intent from the chosen reference") : inspected.resolver ? t("해석한 의도", "Interpreted intent") : inspected.protocol === "d4-approved-period-v1" ? t("승인 기간 결과의 표시 의도", "Approved period comparison") : t("지정한 의도", "Requested intent")}: {inspected.intent.metric} / {inspected.intent.operation} / {inspected.intent.scope} · {inspected.status}</p>}
        {semanticContract && <p>{t("모델 의미 수용", "Semantic intent accepted")}: {inspected.resolver?.semantic_intent_accepted ? t("예", "yes") : t("아니요", "no")}. {t("서버가 출처·범위·기간·단위를 검증합니다.", "The server checks the source, scope, period and unit.")}</p>}
        {inspected.reason && <p>{inspected.reason}</p>}
        <ul>{inspected.decisions.map((decision) => <li key={decision.evidence_id}>
          {decision.selected ? t("선택", "Selected") : t("제외", "Excluded")}: {language === "en" ? decision.reason.replaceAll("_", " ") : reasons[decision.reason] ?? decision.reason} <code>{decision.evidence_id}</code>
        </li>)}</ul>
        {inspected.resolver ? <details><summary>{t("실제 로컬 모델 요청과 결과 · 개발 진단", "Local model request and result · diagnostics")}</summary>
          <p>{t("모델 호출:", "Model called:")} {inspected.resolver.model_called ? t("예", "yes") : t("아니요", "no")} {semanticContract ? t("· 의미 및 근거 검증 수용:", "· Intent and evidence accepted:") : t("· 모델 선택 수용:", "· Selection accepted:")} {inspected.resolver.model_selection_accepted ? t("예", "yes") : t("아니요", "no")} {t("· 대체 경로:", "· fallback:")} {inspected.resolver.fallback_used ? t("예", "yes") : t("아니요", "no")} · {inspected.resolver.duration_ms ?? "—"}ms</p>
          <p>{t("DB 값·결과·과거 숫자 답변은 모델에 전달하지 않습니다. 원문 질문은 서버에 보존하고 알려진 범위명은 opaque 참조로 치환합니다.", "The model receives no database values, query results or past numeric answers. The server retains the submitted question and replaces known scope names with opaque references.")}</p>
          {inspected.resolver.native_constraint && <>
            <p>{inspected.resolver.native_constraint.metric_operation_support_counts ? t("공개 지표·기간·연산 제약", "Public metric, period and operation constraints") : t("공개 지표 제약", "Public metric constraints")} {t("· native 주소", "· Native references:")} {inspected.resolver.native_constraint.native_address_count}{t("개 ·", "·")} {inspected.resolver.native_constraint.method === "public_metric_period_distinct_refs_v1" ? t("같은 근거 ref를 두 번 쓰는 비교 주소는 제외하며", "Comparisons using the same evidence twice are excluded.") : t("자기비교도 포함하며", "Self-comparisons are included.")} {t("최종 서버 유효 계획 수가 아닙니다.", "The server validates the final plan separately.")}</p>
            <p>{t("지표별 지원 출처(기간·연산 적용 전):", "Sources per metric before period and operation constraints:")} {Object.entries(inspected.resolver.native_constraint.metric_support_counts).map(([metric, count]) => `${metric}: ${count}`).join(" · ")}</p>
            {inspected.resolver.native_constraint.metric_operation_support_counts && <p>{t("지표×연산 타입 지원 출처:", "Sources per metric and operation:")} {Object.entries(inspected.resolver.native_constraint.metric_operation_support_counts).map(([metric, operations]) => `${metric}: ${Object.entries(operations).map(([operation, count]) => `${operation} ${count}`).join(", ")}`).join(" · ")}</p>}
            {inspected.resolver.native_constraint.selected && <p>{t("선택한 의미·범위의 target 주소", "Target references for the selected intent and scope:")} {inspected.resolver.native_constraint.selected.target_address_count}{t("개 ·", "·")} {inspected.resolver.native_constraint.selected.target_forced ? t("단일 target은 문법이 강제함 · 모델의 자유 출처 선택 아님", "The grammar forced the sole eligible target.") : t("문법의 단일 target 강제 없음", "The grammar did not force a single target.")} {t("· native 문법 일치", "· Native grammar match:")} {inspected.resolver.native_constraint.selected.native_membership ? t("예", "yes") : t("아니요", "no")}</p>}
          </>}
          {planContract && <>
            <p>{t("모델이 선택한 원본 주소", "Original reference selected by the model")}</p><pre>{inspected.resolver.model_plan_selection ? JSON.stringify(inspected.resolver.model_plan_selection, null, 2) : t("원본 선택 미수신", "No selection received")}</pre>
            {Boolean(inspected.resolver.catalog_decision) && <><p>{t("고정 catalog에서 펼친 의미 · 모델이 별도로 생성한 필드가 아닙니다.", "Meaning from the fixed catalog")}</p><pre>{JSON.stringify(inspected.resolver.catalog_decision, null, 2)}</pre></>}
          </>}
          <pre>{JSON.stringify(inspected.resolver, null, 2)}</pre>
        </details> : inspected.protocol === "d4-approved-period-v1" ? <p>{t("이번 workflow 질문분류 모델 호출:", "Workflow classification model called:")} {inspected.model_called ? t("있음", "yes") : t("없음", "no")}{t(". 저장된 DB 수치는 전달하지 않으며 답변은 결정적 formatter가 작성합니다. 출처는 답변 카드에서 확인합니다.", ". The server formats approved results. Open a citation to inspect its source.")}</p> : <p>{t("모델 전달 없음. UUID와 순위는 개발 진단이며 출처는 답변 카드에서 확인합니다.", "No model call. The answer cards contain the sources; IDs and rankings are diagnostic.")}</p>}
      </> : <p>{t("아래에서 질문을 보내면 고정 상태와 선택·제외 이유가 표시됩니다.", "Send a question to inspect its scope and the reasons for each evidence decision.")}</p>}
      <button type="button" className="inspect-evidence" disabled={Boolean(pending)} onClick={() => {
        setError(""); void load();
      }}>{t("저장된 근거 기록 다시 읽기", "Reload saved evidence")}</button>
    </details>
      {!resolverMode && <details className="retrieval-context intent-options"><summary>{t("질문 의도 설정", "Question intent")}</summary><fieldset disabled={busy || Boolean(pending)}><legend>{t("서버에 지정할 질문 의도", "Question intent")}</legend>
        <div className="evidence-inputs">
          <label>{t("지표", "Metric")}<select aria-label={t("근거 지표", "Evidence metric")} value={metric} onChange={(event) => setMetric(event.target.value)}>{metrics.map(([id, label]) => <option key={id} value={id}>{label}</option>)}</select></label>
          <label>{t("보기", "View")}<select aria-label={t("근거 보기", "Evidence view")} value={operation} onChange={(event) => setOperation(event.target.value as Intent["operation"])}>
            <option value="value">{t("한 대상 값", "Single value")}</option><option value="table">{t("표의 지표 전체", "Table of values")}</option><option value="rank">{t("가장 큰 값 / 공동 1위", "Highest value, including ties")}</option>{cost && <option value="months">{t("월 filter 제외 · 전체 완결월 표", "All closed months")}</option>}
          </select></label>
          <label>{t("범위", "Scope")}<select aria-label={t("근거 범위", "Evidence scope")} value={mode} onChange={(event) => setMode(event.target.value as Intent["scope"])}>
            <option value="current">{t("질문 당시 BI", "BI at question time")}</option><option value="previous">{t("이전 질문 결과", "Previous answer")}</option><option value="compare">{t("현재와 이전 비교", "Current vs. previous")}</option>
          </select></label>
          {mode !== "current" && <label>{t("이전 질문", "Previous question")}<select aria-label={t("이전 근거 질문", "Previous evidence question")} value={parent} onChange={(event) => setParent(event.target.value)}>
            <option value="">{t("선택 필요", "Choose a question")}</option>{turns.filter((turn) => turn.status === "resolved").map((turn) => <option key={turn.turn_id} value={turn.turn_id}>{turn.message} · {scope(turn.question_state, t)}</option>)}
          </select></label>}
        </div>
      </fieldset></details>}
    <div className="messages" role="log" aria-live="polite" ref={log} onScroll={event => {
      const el = event.currentTarget;
      followLatest.current = el.scrollHeight - el.scrollTop - el.clientHeight < 48;
    }}>
      {!turns.length && !pending && <p>{t("BI에서 지원 표를 조회한 뒤 현재 범위의 지표를 선택해 질문하세요.", "Open a supported BI table, select your scope and ask a question.")}</p>}
      {turns.map((turn) => <div className="turn" key={turn.turn_id}>
        <article className="message user-message" aria-label={t("내 메시지", "Your message")}><p>{turn.message}</p></article>
        <article className="message assistant-message"><span>TwinBI · {turn.status === "resolved" ? t("근거 재사용", "Evidence reused") : turn.status === "ambiguous" ? t("범위 확인 필요", "Clarification needed") : turn.status === "failed" ? t("해석 실패", "Interpretation failed") : turn.status === "resolving" ? t("해석 진행 중", "Resolving") : turn.status === "unsupported" ? t("미지원 질문", "Unsupported question") : t("근거 부족 / 갱신 필요", "Evidence missing or stale")}</span>
          <EvidenceAnswer turn={turn} />
          {turn.resolver?.model_output_contract === "d3-semantic-target-v1" && turn.resolver.semantic_intent_accepted && turn.status !== "resolved" &&
            <p>{t("질문 의도는 해석했지만 답을 뒷받침할 근거를 확인하지 못했습니다.", "The model interpreted the question. The server could not verify evidence for an answer.")}</p>}
          {cost && onPreparePeriod && turn.status === "needs_evidence" && <>
            <p>{t("원래 질문은 아직 근거가 부족합니다. 별도 전월 단위원가 작업을 선택할 수 있습니다. 질문 당시 범위:", "This question needs more evidence. You can prepare a separate comparison of last month's unit cost. Original scope:")} {scope(turn.question_state, t)}{t(". 준비 후 선택 상품·선택 월·직전 달을 확인하고 별도로 승인합니다. 상품 간 비교 답변으로 대체하지 않습니다.", ". Review the product and both months before approving. This compares periods for one product.")}</p>
            <button type="button" disabled={busy} onClick={() => onPreparePeriod(turn)}>{t("별도 제안: 전월 단위원가 비교 절차 준비 · 아직 계산하지 않음", "Prepare previous-month comparison")}</button>
          </>}
          <button type="button" className="inspect-evidence" onClick={() => setSelected(turn.turn_id)}>{t("이 질문의 선택 맥락 보기", "Inspect this question’s context")}</button>
        </article>
      </div>)}
      {pending && <div className="turn pending-turn">
        <article className="message user-message" aria-label={t("내 메시지", "Your message")}><p>{pending.message}</p></article>
        <article className="message assistant-message pending-answer">
          <span>TwinBI</span>
          {busy ? <ChatProgress text={resolverMode ? t("질문을 해석하고 관련 근거를 찾고 있어요…", "Interpreting your question and checking the evidence…")
              : t("선택한 범위의 근거를 찾고 있어요…", "Checking evidence for the selected scope…")} /> : <>
            <p role="alert">{error || t("응답을 확인하지 못했습니다.", "Could not confirm the response.")}</p>
            <button type="button" className="inspect-evidence" disabled={!ready} onClick={() => void send(pending)}>{t("같은 요청 다시 확인", "Retry this message")}</button>
            <button type="button" className="inspect-evidence" onClick={() => {
              setPending(null); setError(""); void load();
            }}>{t("기록 확인하고 닫기", "Dismiss and refresh history")}</button>
          </>}
        </article>
      </div>}
      {!pending && error && <p role="alert">{error}</p>}
    </div>
    <form className="message-composer" onSubmit={submit}>
      {resolverMode && <QuestionExamples questions={cost ? demoQuestions.cost : demoQuestions.regional}
        disabled={busy || Boolean(pending)} choose={setMessage} />}

      <ChatInput label={resolverMode ? t("Context Resolver 질문", "Context Resolver question") : t("근거 질문", "Evidence question")}
        value={message} onChange={setMessage} canSend={ready && !pending && Boolean(message.trim())} />
    </form>
  </section>;
}
