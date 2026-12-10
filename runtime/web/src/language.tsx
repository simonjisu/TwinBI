import { createContext, useContext, useEffect, useState, type ReactNode } from "react";

export type Language = "en" | "ko";
export type Translate = (korean: string, english: string) => string;
const LanguageContext = createContext<{
  language: Language;
  setLanguage: (language: Language) => void;
} | null>(null);

export function LanguageProvider({ children }: { children: ReactNode }) {
  const [language, setLanguage] = useState<Language>(() => {
    const requested = new URLSearchParams(location.search).get("lang");
    if (requested === "en" || requested === "ko") return requested;
    try { return localStorage.getItem("twinbi.language") === "en" ? "en" : "ko"; }
    catch { return "ko"; }
  });
  useEffect(() => {
    document.documentElement.lang = language;
    try { localStorage.setItem("twinbi.language", language); }
    catch { /* Keep the choice for this page when storage is unavailable. */ }
  }, [language]);
  return <LanguageContext.Provider value={{ language, setLanguage }}>{children}</LanguageContext.Provider>;
}

export function useLanguage() {
  const value = useContext(LanguageContext);
  if (!value) throw new Error("LanguageProvider required");
  const t: Translate = (korean, english) => value.language === "en" ? english : korean;
  return { ...value, t };
}

export function LanguageSwitch() {
  const { language, setLanguage } = useLanguage();
  return <div role="group" aria-label="Language / 언어" className="language-switch">
    {(["ko", "en"] as const).map((code) =>
      <button key={code} type="button" lang={code} aria-pressed={language === code}
        onClick={() => {
          const url = new URL(location.href);
          if (url.searchParams.has("lang")) {
            url.searchParams.set("lang", code);
            history.replaceState(history.state, "", url);
          }
          setLanguage(code);
        }}>{code === "en" ? "English" : "한국어"}</button>)}
  </div>;
}

export function QuestionExamples({ questions, choose, disabled }: {
  questions: readonly (readonly [string, string])[];
  choose: (text: string) => void;
  disabled: boolean;
}) {
  const { t } = useLanguage();
  return <details className="question-examples">
    <summary>{t("질문 예시", "Example questions")}</summary>
    {questions.map(([ko, en]) => <button key={en} type="button" disabled={disabled}
      onClick={() => choose(t(ko, en))}>{t(ko, en)}</button>)}
  </details>;
}
