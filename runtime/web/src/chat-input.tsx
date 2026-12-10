import { useRef } from "react";
import { useLanguage } from "./language";

export function ChatInput({ label, value, onChange, canSend, readOnly = false, testIds = false }: {
  label: string; value: string; onChange: (value: string) => void;
  canSend: boolean; readOnly?: boolean; testIds?: boolean;
}) {
  const { t } = useLanguage();
  const input = useRef<HTMLTextAreaElement>(null);
  const send = t("메시지 보내기", "Send message");
  return <div className="message-input-row">
    <textarea ref={input} aria-label={label} data-testid={testIds ? "message-input" : undefined}
      rows={1} maxLength={2000} value={value} readOnly={readOnly}
      onChange={event => onChange(event.target.value)} placeholder={t("TwinBI에 메시지 보내기…", "Message TwinBI…")}
      onKeyDown={event => {
        if (event.key !== "Enter" || event.shiftKey || event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return;
        event.preventDefault();
        if (canSend && !event.repeat) event.currentTarget.form?.requestSubmit();
      }} />
    <button type="submit" className="send-chat" title={send} aria-label={send} disabled={!canSend}
      data-testid={testIds ? "send-message" : undefined} onClick={() => input.current?.focus({ preventScroll: true })}>
      <svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round">
        <path d="M12 19V5m-6 6 6-6 6 6" />
      </svg>
    </button>
  </div>;
}

export function ChatProgress({ text }: { text: string }) {
  return <p role="status" className="chat-progress"><i aria-hidden="true" className="chat-spinner" />{text}</p>;
}
