import assert from "node:assert/strict";
import { demoQuestions, englishAnswer, englishLabel, englishValue } from "./src/evidence-language.ts";

assert.equal(Object.values(demoQuestions).flat().length, 12);
for (const [ko, en] of Object.values(demoQuestions).flat()) {
  assert.match(ko, /[가-힣]/);
  assert.doesNotMatch(en, /[가-힣]/);
}
assert.equal(englishLabel("constructor"), "constructor");
assert.equal(englishLabel("고객이 붙인 이름"), "고객이 붙인 이름");
assert.equal(englishLabel("상품별 수익성 · 선택 월"), "Profitability by product · selected month");
assert.equal(englishAnswer("질문 당시 B 매출총이익 (KRW): 7,943원"),
  "At question time B · Gross profit (KRW): 7,943 KRW");
assert.equal(englishAnswer("이전 답변 Software sum_revenue: 851원"),
  "Previous answer Software · Revenue by category: 851 KRW");
assert.equal(englishAnswer("현재 − 이전: -10%p"), "Current − previous: -10 pp");
assert.equal(englishAnswer("100 → 82원/개, 변화 -18원/개 (-18%)입니다."),
  "100 → 82 KRW/unit, change -18 KRW/unit (-18%).");
assert.equal(englishAnswer("직전달 값이 0이므로 변화율은 계산하지 않습니다."),
  "The previous value is zero. Percentage change is undefined.");
assert.equal(englishAnswer("근거: 저장 요약 run42 / hash abc"), "Evidence: saved summary run42 / hash abc");
assert.equal(englishValue("42.7원/개"), "42.7 KRW/unit");
console.log("Demo questions and evidence display: PASS");
