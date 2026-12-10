import { ChatInput, ChatProgress } from "./chat-input";
import { FormEvent, useEffect, useRef, useState } from "react";
import { demoQuestions, englishAnswer } from "./evidence-language";
import { QuestionExamples, useLanguage, type Translate } from "./language";
import type { CanonicalState, LocalSession } from "./main";
import { EvidenceAnswer } from "./evidence-chat";
import type { EvidenceTurn } from "./evidence-chat";

type Request = <T>(url: string, init?: RequestInit) => Promise<T>;
type Choice = {
  activation_id: string;
  version_id: string;
  name: string;
  version: number;
  inputs: Record<string, string[]>;
};
type Turn = {
  turn_id: string;
  user_message: string;
  assistant_message: string;
  analysis_state: CanonicalState;
  agent: unknown;
  evidence?: EvidenceTurn | null;
  workflow?: {
    phase: string;
    graph_run_id: string | null;
    parent_turn_id: string | null;
    revision: number;
    error: string | null;
  } | null;
};
type Progress = {
  turn_id: string;
  phase: string;
  revision: number;
  busy: boolean;
  error: string | null;
  max_steps: number;
  assistant_message: string;
  graph_run_id: string | null;
  intent: string | null;
  agent: unknown;
  context: {
    question_state: CanonicalState;
    evidence_state: CanonicalState | null;
    parent_turn_id: string | null;
    parent_run_id: string | null;
    recent_turns: string[];
    choices: Choice[];
    activation_id: string | null;
    model_receives: string[];
    model_blocked: string[];
    requires_approval?: boolean;
    evidence_turn_id?: string;
    approval_scope?: { products: string[]; current_month: string; comparison_month: string };
  };
  required_input: null | { key: string; prompt: string; enum: string[] };
  run: null | {
    run_id: string;
    revision: number;
    status: string;
    cursor: string;
    version_id: string;
    graph_json: { name: string };
    nodes: Array<{ node_id: string; status: string; error: string | null }>;
    budget: { tool_calls: number };
  };
};
type Start = {
  message: string;
  idempotency_key: string;
  parent_turn_id: string | null;
  activation_id: string | null;
  inputs: Record<string, string>;
  evidence_turn_id?: string;
};
const terminal = new Set(["done", "clarify", "failed", "cancelled"]);
const phases: Record<string, string> = {
  route: "질문 분류",
  ready: "절차 시작 준비",
  running: "절차 진행",
  reuse: "저장 근거 권한 확인",
  done: "완료",
  clarify: "범위 확인 필요",
  failed: "실패",
  cancelled: "취소됨",
};

function scope(state: CanonicalState | null, t: Translate) {
  if (!state) return t("BI 상태 확인 중", "Reading BI state");
  return `${state.filters.map((f) => `${f.column}: ${f.values.join(", ")}`).join(" · ") || t("상품 전체 · 월 미선택", "All products · no month selected")} · revision ${state.revision}`;
}

export function WorkflowChat({
  session,
  state,
  ready,
  request,
  evidenceTurn,
}: {
  session: LocalSession;
  state: CanonicalState | null;
  ready: boolean;
  request: Request;
  evidenceTurn?: EvidenceTurn;
}) {
  const { language, t } = useLanguage();
  const answer = (text: string) => language === "en" ? englishAnswer(text) : text;
  const phase = (key: string) => language === "en" ? key.replaceAll("_", " ") : phases[key];
  const base = `/api/workspaces/${session.workspace_id}/sessions/${session.session_id}/dashboards/${session.dashboard!.superset_dashboard_id}/chat`;
  const [turns, setTurns] = useState<Turn[]>([]);
  const [options, setOptions] = useState<Choice[]>([]);
  const [activation, setActivation] = useState("");
  const [inputs, setInputs] = useState<Record<string, string>>({});
  const [parent, setParent] = useState("");
  const [message, setMessage] = useState(evidenceTurn?.message ?? "");
  const [progress, setProgress] = useState<Progress | null>(null);
  const [busy, setBusy] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState<Start | null>(null);
  const [value, setValue] = useState("");
  const epoch = useRef(0);
  const inFlight = useRef(false);
  const cancelFlight = useRef(false);
  const controller = useRef<AbortController | null>(null);
  const mounted = useRef(true);
  const optionsUrl = `${base}/workflow-options${evidenceTurn ? `?evidence_turn_id=${encodeURIComponent(evidenceTurn.turn_id)}` : ""}`;

  function select(next: Progress) {
    setProgress(next);
    const url = new URL(location.href);
    url.searchParams.set("turn", next.turn_id);
    history.replaceState(null, "", url);
    if (next.phase === "done") setParent(next.turn_id);
  }
  async function historyOnly(ticket: number) {
    const result = await request<{ turns: Turn[] }>(`${base}/turns`);
    if (mounted.current && ticket === epoch.current) setTurns(result.turns);
  }
  useEffect(() => {
    mounted.current = true;
    const ticket = ++epoch.current;
    void (async () => {
      const [historyResult, choices] = await Promise.all([
        request<{ turns: Turn[] }>(`${base}/turns`),
        request<{ choices: Choice[] }>(optionsUrl),
      ]);
      if (!mounted.current || ticket !== epoch.current) return;
      setTurns(historyResult.turns);
      setOptions(choices.choices);
      if (choices.choices.length === 1)
        setActivation(choices.choices[0].activation_id);
      const ownedLast = [...historyResult.turns]
        .reverse()
        .find((t) => t.workflow?.phase === "done");
      if (ownedLast && !evidenceTurn) setParent(ownedLast.turn_id);
      const selected = new URLSearchParams(location.search).get("turn");
      const id =
        selected ??
        (evidenceTurn ? undefined : [...historyResult.turns].reverse().find((t) => t.workflow)?.turn_id);
      if (id) {
        const result = await request<Progress>(
          `${base}/workflow-turns/${encodeURIComponent(id)}`,
        );
        if (mounted.current && ticket === epoch.current && (!evidenceTurn || result.context.evidence_turn_id === evidenceTurn.turn_id)) select(result);
      }
    })().catch((cause) => {
      if (mounted.current && ticket === epoch.current)
        setError(String(cause.message ?? cause));
    });
    const leave = () => {
      ++epoch.current;
      controller.current?.abort();
    };
    window.addEventListener("pagehide", leave);
    return () => {
      mounted.current = false;
      leave();
      window.removeEventListener("pagehide", leave);
    };
  }, [base]);

  async function drive(
    initial: Progress,
    ticket: number,
    values?: Record<string, string>,
    approve = false,
  ) {
    let current = initial;
    for (let index = 0; index < Math.min(initial.max_steps, 26); index++) {
      if (!mounted.current || ticket !== epoch.current) return;
      select(current);
      if (
        terminal.has(current.phase) ||
        current.busy ||
        (current.phase === "ready" && current.context.requires_approval && !approve) ||
        (current.required_input && !values)
      )
        break;
      current = await request<Progress>(
        `${base}/workflow-turns/${current.turn_id}/step`,
        {
          method: "POST",
          signal: controller.current?.signal,
          body: JSON.stringify({
            expected_revision: current.revision,
            graph_revision: current.run?.revision ?? null,
            values: values ?? null,
            approve,
          }),
        },
      );
      values = undefined;
      approve = false;
      if (!mounted.current || ticket !== epoch.current) return;
      select(current);
      if (index === 25 && !terminal.has(current.phase))
        throw new Error("진행 단계 한도에 도달했습니다. 상태를 조회해 주세요.");
    }
    await historyOnly(ticket);
  }

  async function action(work: (ticket: number) => Promise<void>) {
    if (inFlight.current || cancelFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setError(null);
    controller.current = new AbortController();
    const ticket = ++epoch.current;
    try {
      await work(ticket);
    } catch (cause) {
      if (mounted.current && ticket === epoch.current)
        setError(
          `${cause instanceof Error ? cause.message : "요청 실패"} · 자동 재시도하지 않았습니다. 상태 조회 후 명시적으로 계속하세요.`,
        );
    } finally {
      if (mounted.current && ticket === epoch.current) {
        inFlight.current = false;
        setBusy(false);
      }
    }
  }

  async function start(body: Start) {
    await action(async (ticket) => {
      setPending(body);
      setMessage("");
      let result: Progress;
      try {
        result = await request<Progress>(`${base}/workflow-turns`, {
          method: "POST",
          body: JSON.stringify(body),
          signal: controller.current?.signal,
        });
      } catch (cause) {
        // Definite validation/authorization rejection did not create this turn.
        if (
          cause &&
          typeof cause === "object" &&
          "status" in cause &&
          [401, 403, 404, 422].includes(Number(cause.status)) &&
          ticket === epoch.current
        ) {
          setPending(null);
          setMessage(body.message);
        }
        throw cause;
      }
      if (!mounted.current || ticket !== epoch.current) return;
      setPending(null);
      select(result);
      await historyOnly(ticket);
      await drive(result, ticket);
    });
  }
  function send(event: FormEvent) {
    event.preventDefault();
    if (!ready || !message.trim() || pending) return;
    void start({
      message: message.trim(),
      idempotency_key: crypto.randomUUID(),
      parent_turn_id: parent || null,
      activation_id: activation || null,
      inputs,
      ...(evidenceTurn && !parent ? { evidence_turn_id: evidenceTurn.turn_id } : {}),
    });
  }
  async function inspect(id: string) {
    await action(async (ticket) => {
      const next = await request<Progress>(`${base}/workflow-turns/${id}`);
      if (!mounted.current || ticket !== epoch.current) return;
      select(next);
      setValue("");
      await historyOnly(ticket);
    });
  }
  async function cancel() {
    if (!progress || cancelFlight.current) return;
    cancelFlight.current = true;
    setCancelling(true);
    const id = progress.turn_id,
      ticket = ++epoch.current;
    controller.current?.abort();
    try {
      const current = await request<Progress>(`${base}/workflow-turns/${id}`);
      const next = terminal.has(current.phase)
        ? current
        : await request<Progress>(`${base}/workflow-turns/${id}/cancel`, {
            method: "POST",
            body: JSON.stringify({ expected_revision: current.revision }),
          });
      if (mounted.current && ticket === epoch.current) {
        select(next);
        setError(null);
        await historyOnly(ticket);
      }
    } catch (cause) {
      if (mounted.current && ticket === epoch.current)
        setError(
          `취소 결과를 확인하지 못했습니다. 상태를 조회하세요. ${String(cause)}`,
        );
    } finally {
      if (mounted.current && ticket === epoch.current) {
        setBusy(false);
        setCancelling(false);
        inFlight.current = false;
        cancelFlight.current = false;
      }
    }
  }
  const locked = busy || cancelling;
  const parentTurn = turns.find(
    (t) => t.turn_id === progress?.context.parent_turn_id,
  );
  const modelCalled = Boolean(
    progress?.agent &&
    typeof progress.agent === "object" &&
    "model_called" in progress.agent &&
    progress.agent.model_called,
  );
  return (
    <section className="workflow-chat" aria-label={t("원가 workflow 대화", "Cost workflow chat")}>
      <details className="agent-context" data-testid="workflow-chat-context">
        <summary>
          {t("이번 질문의 서버 맥락 ·", "Server context for this question ·")}{" "}
          {progress ? phase(progress.phase) : t("질문 대기", "Waiting for a question")}
        </summary>
        <dl>
          <dt>{t("현재 BI", "Current BI")}</dt>
          <dd data-testid="chat-current-scope">{scope(state, t)}</dd>
          <dt>{t("질문에 고정한 BI", "BI at question time")}</dt>
          <dd data-testid="chat-question-scope">
            {scope(progress?.context.question_state ?? null, t)}
          </dd>
          <dt>{t("답변 근거의 BI", "BI scope used by the answer")}</dt>
          <dd>
            {progress?.context.evidence_state
              ? scope(progress.context.evidence_state, t)
              : t("아직 선택·완료된 근거 없음", "No evidence selected yet")}
          </dd>
          <dt>{t("이어받은 질문 / 근거", "Parent question and evidence")}</dt>
          <dd>
            {parentTurn
              ? `${parentTurn.user_message} · ${scope(parentTurn.analysis_state, t)}`
              : t("없음", "None")}
          </dd>
          <dt>{t("절차와 단계", "Workflow and step")}</dt>
          <dd>
            {progress?.run
              ? `${progress.run.graph_json.name} · ${progress.run.version_id} · ${progress.run.cursor}`
              : t("발행 절차 선택 전", "No published workflow selected")}
          </dd>
          <dt>{t("모델에 전달", "Sent to the model")}</dt>
          <dd>
            {modelCalled
              ? t("이 질문에서 로컬 모델을 호출했습니다. 고정 분류 계약과 현재 사용자 문장만 요청했습니다.", "The local model received the classification contract and the current question.")
              : t("이 질문에서 아직 모델을 호출하지 않았습니다.", "The model has not been called for this question.")}{" "}
            {t("이전 대화·BI 값·DB 결과·정책·비밀번호는 자동 전달하지 않습니다.", "Previous conversations, BI values, database results, policies and passwords are not forwarded automatically.")}
          </dd>
          <dt>{t("최종 답변", "Final answer")}</dt>
          <dd>
            {t("서버가 검증된 함수 결과로 작성합니다. 모델 합성 답변이 아닙니다.", "The server formats the verified function results.")}
          </dd>
        </dl>
        {Boolean(progress?.agent) && (
          <details>
            <summary>{t("실제 모델 요청과 판단 근거", "Model request and decision")}</summary>
            <pre data-testid="workflow-chat-model">
              {JSON.stringify(progress?.agent, null, 2)}
            </pre>
          </details>
        )}
      </details>
      <h2>{t("대화", "Conversation")}</h2>
      <p>{evidenceTurn ? t("원래 질문의 정답으로 단정하지 않는 별도 제안입니다. 현재 상품의 전월 단위원가 비교 절차를 선택해 준비하고, 두 기간을 확인한 뒤 별도로 승인하세요. 상품 간 단위원가 비교는 아직 지원하지 않습니다.", "Prepare a separate comparison of this product’s unit cost. Review the product and both periods, then approve the calculation.") : t("현재 BI의 수익성을 질문하고, 완료된 결과에 후속 질문을 이어가세요.", "Ask about profitability in the current BI scope, then follow up on a completed result.")}</p>
      <div className="workflow-chat-options">
        <button
          type="button"
          disabled={locked || Boolean(pending)}
          onClick={() =>
            void action(async (ticket) => {
              const result = await request<{ choices: Choice[] }>(
                optionsUrl,
              );
              if (!mounted.current || ticket !== epoch.current) return;
              setOptions(result.choices);
              if (
                !result.choices.some(
                  (option) => option.activation_id === activation,
                )
              ) {
                setActivation("");
                setInputs({});
              }
            })
          }
        >
          {t("발행 절차 목록 새로고침", "Refresh published workflows")}
        </button>
        <label>
          {t("발행 절차", "Published workflow")}
          <select
            disabled={locked || Boolean(pending)}
            value={activation}
            onChange={(e) => {
              setActivation(e.target.value);
              setInputs({});
            }}
          >
            <option value="">
              {options.length
                ? t("직접 선택", "Choose a workflow")
                : t("활성 절차 없음 · Workflows에서 시험·발행·활성화", "No active workflow. Test, publish and activate one in Workflows.")}
            </option>
            {options.map((o) => (
              <option key={o.activation_id} value={o.activation_id}>
                {o.name} · v{o.version} · {o.version_id.slice(0, 8)}
              </option>
            ))}
          </select>
        </label>
        {Object.entries(
          options.find((o) => o.activation_id === activation)?.inputs ?? {},
        ).map(([key, values]) => (
          <label key={key}>
            {t("시작 업무 입력 ·", "Starting input ·")} {key}
            <select
              disabled={locked || Boolean(pending)}
              value={inputs[key] ?? ""}
              onChange={(event) =>
                setInputs((current) => {
                  const next = { ...current };
                  if (event.target.value) next[key] = event.target.value;
                  else delete next[key];
                  return next;
                })
              }
            >
              <option value="">{t("미입력 · 절차에 따라 입력 대기 또는 실패", "Unset · the workflow may wait for input or fail")}</option>
              {values.map((value) => (
                <option key={value}>{value}</option>
              ))}
            </select>
          </label>
        ))}
        <label>
          {t("이어받을 완료 질문", "Continue from a completed question")}
          <select
            disabled={locked || Boolean(pending) || Boolean(evidenceTurn && !progress)}
            value={parent}
            onChange={(e) => setParent(e.target.value)}
          >
            <option value="">{t("새 질문 / 과거 근거 없음", "New question")}</option>
            {turns
              .filter((t) => t.workflow?.phase === "done")
              .map((turn) => (
                <option key={turn.turn_id} value={turn.turn_id}>
                  {turn.user_message} · {scope(turn.analysis_state, t)}
                </option>
              ))}
          </select>
        </label>
      </div>
      <div className="messages" role="log" aria-live="polite">
        {turns.map((turn) => (
          <div className="turn" key={turn.turn_id}>
            <article className="message user-message">
              <span>{t("사용자", "You")}</span>
              <p>{turn.user_message}</p>
            </article>
            <article className="message assistant-message">
              <span>TwinBI</span>
              {turn.evidence ? <EvidenceAnswer turn={turn.evidence} /> : <p>
                {answer(progress?.turn_id === turn.turn_id
                  ? progress.assistant_message
                  : turn.assistant_message)}
              </p>}
              {turn.workflow && (
                <button
                  type="button"
                  disabled={locked}
                  onClick={() => void inspect(turn.turn_id)}
                >
                  {t("질문 상태·근거 보기", "Inspect question and evidence")}
                </button>
              )}
              <details>
                <summary>
                  {t("질문 snapshot · revision", "Question snapshot · revision")} {turn.analysis_state.revision}
                </summary>
                <pre>{JSON.stringify(turn.analysis_state, null, 2)}</pre>
              </details>
            </article>
          </div>
        ))}
        {pending && busy && <div className="turn pending-turn">
          <article className="message user-message"><p>{pending.message}</p></article>
          <article className="message assistant-message pending-answer"><span>TwinBI</span>
            <ChatProgress text={t("워크플로 질문을 확인하고 있어요…", "Checking your workflow request…")} />
          </article>
        </div>}
      </div>
      {progress && (
        <section className="workflow-chat-progress" aria-label={t("질문 실행 상태", "Workflow status")}>
          <p role="status">
            {phase(progress.phase)} ·{" "}
            {progress.run
              ? `MCP ${t("호출", "calls")}: ${progress.run.budget.tool_calls} · ${progress.run.status}`
              : t("새 집계 시작 전", "No new aggregation started")}
          </p>
          {progress.phase === "ready" && progress.context.requires_approval && <p data-testid="period-approval-scope">
            {t("고정 범위:", "Fixed scope:")} {progress.context.approval_scope?.products.join(", ")} · {progress.context.approval_scope?.comparison_month} → {progress.context.approval_scope?.current_month}{t(". 같은 상품의 bounded 요약 1회와 저장 요약의 기간 비교를 승인합니다. 발행본", ". Approval runs one bounded product summary and compares its two periods. Published version")} {progress.context.choices.find((choice) => choice.activation_id === progress.context.activation_id)?.version_id}{t(". BI가 바뀌면 실행하지 않고 새 질문에서 다시 준비해야 합니다.", ". If BI changes, prepare the comparison again with a new question.")}
          </p>}
          {!turns.some((t) => t.turn_id === progress.turn_id) && (
            <p>{answer(progress.assistant_message)}</p>
          )}
          {progress.run && (
            <details>
              <summary>{t("단계별 상태", "Step status")}</summary>
              <ol>
                {progress.run.nodes.map((n) => (
                  <li key={n.node_id}>
                    {n.node_id}: {n.status}
                    {n.error && ` · ${n.error}`}
                  </li>
                ))}
              </ol>
            </details>
          )}
          {progress.error && (
            <p role="alert">
              {progress.error}
              {progress.error === "graph_pin_changed" &&
                t("· 구현이 변경되었습니다. 기존 graph를 명시적으로 재시험→새 발행→활성화해 주세요.", " · The implementation changed. Retest, publish and activate the graph again.")}
            </p>
          )}
          {progress.required_input && (
            <label>
              {progress.required_input.prompt}
              <select
                aria-label={t("업무 선택", "Choose an operation")}
                disabled={locked}
                value={value}
                onChange={(e) => setValue(e.target.value)}
              >
                <option value="">{t("선택해 주세요", "Select an option")}</option>
                {progress.required_input.enum.map((v) => (
                  <option key={v}>{v}</option>
                ))}
              </select>
            </label>
          )}
          <div className="workflow-chat-actions">
            <button
              type="button"
              disabled={locked}
              onClick={() => void inspect(progress.turn_id)}
            >
              {t("상태 조회 (재실행 없음)", "Check status")}
            </button>
            {!terminal.has(progress.phase) && (
              <>
                <button
                  type="button"
                  disabled={
                    locked ||
                    Boolean(progress.required_input && !value) ||
                    progress.busy
                  }
                  onClick={() =>
                    void action((ticket) =>
                      drive(
                        progress,
                        ticket,
                        progress.required_input
                          ? { [progress.required_input.key]: value }
                          : undefined,
                        progress.phase === "ready" && Boolean(progress.context.requires_approval),
                      ),
                    )
                  }
                >
                  {progress.required_input
                    ? t("선택 제출·재개", "Submit selection and resume")
                    : progress.phase === "ready" && progress.context.requires_approval ? t("표시된 범위·두 기간으로 계산 승인", "Approve calculation for these two periods")
                    : t("명시적으로 계속", "Continue")}
                </button>
                <button
                  type="button"
                  disabled={cancelling}
                  onClick={() => void cancel()}
                >
                  {cancelling ? t("취소 확인 중…", "Checking cancellation…") : t("실행 취소", "Cancel run")}
                </button>
              </>
            )}
          </div>
        </section>
      )}
      <form className="message-composer" onSubmit={send}>
        {evidenceTurn && parent && <QuestionExamples questions={demoQuestions.period}
          disabled={locked || Boolean(pending)} choose={setMessage} />}
        {evidenceTurn && !parent ? <div className="composer-footer">
          <span>{t("계산 전에 별도 승인을 받습니다.", "Preparation pauses for your approval before calculating.")}</span>
          <button type="submit" data-testid="send-message" disabled={locked || Boolean(pending) || !ready || !message.trim()}>
            {t("기간 비교 준비 · 실행 없음", "Prepare comparison")}
          </button>
        </div> : <ChatInput label="Message" value={message} onChange={setMessage} testIds
          readOnly={locked || Boolean(pending)} canSend={!locked && !pending && ready && Boolean(message.trim())} />}
      </form>
      {pending && !busy && (
        <p>
          {t("저장 응답을 확인하지 못했습니다. 새 질문을 중복 생성하지 않습니다.", "The save response is unconfirmed. Check the existing request before starting another.")}{" "}
          <button
            disabled={locked}
            type="button"
            onClick={() => void start(pending)}
          >
            {t("같은 키로 저장 확인·계속", "Check and resume with the same key")}
          </button>
        </p>
      )}
      {error && <p role="alert">{error}</p>}
      <style>{`.workflow-chat{font-size:1rem;margin:1rem 0}.workflow-chat p{white-space:pre-wrap;overflow-wrap:anywhere}.workflow-chat label{display:grid;gap:.4rem;min-width:0}.workflow-chat select,.workflow-chat textarea{width:100%;min-width:0;font:inherit}.workflow-chat-options{display:grid;gap:.8rem;margin:1rem 0}.workflow-chat dd{margin:0 0 .8rem;overflow-wrap:anywhere}.workflow-chat dt{font-weight:650}.workflow-chat pre{max-width:100%;overflow:auto;font-size:.85rem}.workflow-chat-progress{border:1px solid #cdd5e3;border-radius:.5rem;padding:1rem}.workflow-chat-actions{display:flex;gap:.5rem;flex-wrap:wrap;margin-top:.8rem}.workflow-chat button{font-size:1rem}.workflow-chat .composer-footer{flex-wrap:wrap}.workflow-chat .composer-footer span{flex:1;min-width:12rem}.workflow-chat .message{max-width:100%;min-width:0}`}</style>
    </section>
  );
}
