// Presentation labels only. Evidence IDs, field paths, user text and stored records stay verbatim.
const labels: Record<string, string> = {
  "한빛상품 원가 시나리오": "Hanbit product cost analysis",
  "한빛상품 원가 시나리오 · 새 검증 기준": "Hanbit product cost analysis · updated baseline",
  "상품 수익성": "Product profitability", "전월 비교": "Previous-month comparison",
  "상품군 분석": "Product portfolio", "저장된 실행": "Saved run",
  "상품별 수익성 · 선택 월": "Profitability by product · selected month",
  "원가 요약 · 선택 월 · KRW / ea": "Cost summary · selected month · KRW / unit",
  "상품·월별 수량 / 원가 / 단위원가 · 전체 완결월": "Monthly product quantity, cost and unit cost · all closed months",
  "월별 원가 추이 · 전체 완결월": "Monthly cost trend · all closed months",
  "상품별 매출 구성 · 선택 월": "Revenue by product · selected month",
  "상품별 원가 구성 · 선택 월": "Cost by product · selected month",
  "상품별 이익 구성 · 선택 월": "Profit by product · selected month",
  "상품·월별 매출 / 원가 / 이익 · 전체 완결월": "Monthly product revenue, cost and profit · all closed months",
  "질문을 저장했습니다. 실행 준비 중입니다.": "Question saved. Preparing the workflow.",
  "원래 질문의 근거 부족 판정은 그대로입니다. 별도 기간 작업 준비만 완료했습니다. 표시된 상품·선택 월·직전달의 요약 조회와 비교 계산을 별도로 승인해 주세요.": "The original question still needs evidence. The comparison is ready for approval. Check the product and both months before approving the summary and calculation.",
  "기간 비교 절차를 명시적으로 시험·발행·활성화한 뒤 새로 준비해 주세요. 계산은 실행하지 않았습니다.": "Test, publish and activate the period comparison workflow, then prepare it again. No calculation ran.",
  "BI 상태가 바뀌어 준비를 종료했습니다. 새 질문·새 snapshot으로 다시 준비하고 승인해 주세요. 계산은 실행하지 않았습니다.": "The dashboard changed. Prepare and approve a new question with the current scope. No calculation ran.",
  "발행 절차로 현재 질문의 고정 BI 범위를 점검합니다.": "Checking the captured scope against the published workflow.",
  "현재 BI와 이전 결과 중 어느 범위인지 선택해 주세요.": "Choose the current BI scope or the previous result.",
  "승인된 두 기간 근거와 다른 범위·지표는 새 BI 질문에서 다시 준비·승인해 주세요. 새 조회는 실행하지 않았습니다.": "This scope or metric differs from the approved comparison. Prepare and approve a new question. No query ran.",
  "질문 당시": "At question time", "이전 답변": "Previous answer", "직전달": "Previous month", "선택 월": "Selected month",
  "차트 결과": "Chart result", "저장된 절차 결과": "Saved workflow result",
  "명시적으로 승인한 같은 상품·두 기간의 저장 요약": "Approved two-period summary for the same product",
  "승인된 발행본의 exact 기간 비교 도구 결과": "Period comparison from the approved workflow version",
  "이전 질문의 소유 근거": "Authorized evidence from the previous question",
  "질문 당시 범위·지표·grain·기간 일치": "Matches the scope, metric, grain and period captured with the question",
  "관측값이며 원인은 현재 근거로 확인하지 못함": "Observed values only. The evidence does not establish a cause.",
  "차트에서 읽은 값": "Value from the chart", "저장된 실행에서 읽은 값": "Value from the saved run",
  "sum_revenue": "Revenue by category",
  "전체 지역": "All regions", "fixture 전체 날짜": "All fixture dates",
  "전체 완결월": "All closed months", "월 filter 제외": "Month filter excluded",
  "가중 단위원가": "Weighted unit cost", "가중 단위원가 (KRW/ea)": "Weighted unit cost (KRW/ea)",
  "매출 (KRW)": "Revenue (KRW)", "판매원가 (KRW)": "Cost of goods sold (KRW)",
  "매출총이익 (KRW)": "Gross profit (KRW)", "마진율": "Margin", "수량 (ea)": "Quantity (ea)",
  "계산 불가": "Not computable", "분모 또는 기간 근거 없음": "Missing denominator or period evidence",
  "현재 − 직전달; (현재 − 직전달) ÷ 직전달 × 100. 0 분모의 비율은 계산하지 않음.":
    "Current minus previous. Percentage change divides the difference by the previous value. A zero denominator has no percentage change.",
  "단위원가 비교에는 승인된 비교 근거가 필요합니다. 새 계산은 실행하지 않았습니다.": "Unit-cost comparisons require approved evidence. No new calculation ran.",
  "범위 확인 필요: 지표·대상 또는 이전 질문을 명시해 주세요.": "Specify the metric, target or earlier question.",
  "근거 부족 또는 갱신 필요: BI에서 해당 표를 새로 조회해 주세요. 새 계산은 실행하지 않았습니다.": "Evidence is missing or stale. Refresh the relevant table in BI. No new calculation ran.",
  "지원하지 않는 질문입니다. 새 업무 조회·MCP·계산을 실행하지 않았습니다.": "Unsupported question. No business query, MCP call or calculation ran.",
  "현재 근거의 조회 기한이 만료됐습니다. BI 표를 갱신해 주세요. 이전 값으로 대신 답하지 않았습니다.": "The evidence has expired. Refresh the BI table for a current answer.",
  "질문 해석이 중단되었습니다. 자동 재호출하지 않습니다. 새 질문으로 명시적으로 다시 요청해 주세요.": "Interpretation stopped. Submit a new question to try again.",
  "직전달 근거가 없습니다.": "No evidence for the previous month.",
  "현재 수량 분모가 없습니다.": "The current quantity denominator is missing.",
  "직전달 수량 분모가 없습니다.": "The previous quantity denominator is missing.",
  "직전달 값이 0이므로 변화율은 계산하지 않습니다.": "The previous value is zero. Percentage change is undefined.",
  "원인 근거가 부족합니다. 아래 관측 변화만으로 발생 원인을 확정하지 않습니다.": "The evidence shows a change, but its cause is unknown.",
  "승인된 같은 상품·두 기간의 결과입니다. 후속 답변은 이 근거만 재사용하며 새 조회·MCP는 하지 않습니다. 원인 증빙은 없으므로 발생 원인은 확정하지 않습니다.":
    "Both periods come from the approved summary for the same product. Follow-ups reuse this evidence without new queries or MCP calls. The cause is unknown.",
};

export function englishLabel(text: string) {
  return Object.hasOwn(labels, text) ? labels[text] : text;
}

export function englishValue(text: string) {
  return englishLabel(text)
    .replace(/([\d.,])원\/개/g, "$1 KRW/unit")
    .replace(/([\d.,])원/g, "$1 KRW")
    .replace(/([\d.,])개/g, "$1 units")
    .replace(/([\d.,])%p/g, "$1 pp");
}

export function englishAnswer(text: string) {
  return text.split("\n").map(line => {
    if (Object.hasOwn(labels, line)) return labels[line];
    if (line.startsWith("현재 − 이전: ")) return "Current − previous: " + englishValue(line.slice("현재 − 이전: ".length));
    if (line.startsWith("질문 당시 ") || line.startsWith("이전 답변 ")) {
      const match = /^(질문 당시|이전 답변) (.*) ([^:]+): (.+)$/.exec(line);
      // Metric labels can contain spaces, so split using the known label at the end.
      const metric = Object.keys(labels).find(key => line.includes(" " + key + ": "));
      if (metric) {
        const prefix = line.startsWith("질문 당시 ") ? "질문 당시" : "이전 답변";
        const index = line.lastIndexOf(" " + metric + ": ");
        return englishLabel(prefix) + " " + line.slice(prefix.length + 1, index) + " · " + englishLabel(metric) + ": " + englishValue(line.slice(index + metric.length + 3));
      }
      if (match) return englishLabel(match[1]) + " " + match[2] + " · " + match[3] + ": " + englishValue(match[4]);
    }
    if (line.startsWith("원인 증빙 없음 · 요약 hash ")) return line.replace("원인 증빙 없음 · 요약 hash ", "No causal evidence · summary hash ").replace(" · 파생 ", " · derived ").replace(" · 수용 ", " · accepted ");
    if (line.startsWith("근거: 저장 요약 ")) return line.replace("근거: 저장 요약 ", "Evidence: saved summary ");
    if (line.startsWith("원 조회 ")) return line.replace("원 조회 ", "Queried ").replace(" · 파생 ", " · derived ").replace(" · 정책 ", " · policy ").replace(" · 단위 ", " · unit ");
    if (line.startsWith("계산: ")) return "Calculation: " + line.slice(4);
    if (/^[−+\d.,-]+ → [−+\d.,-]+원\/개, 변화 /.test(line)) return englishValue(line).replace(", 변화 ", ", change ").replace(/입니다\.$/, ".");
    return line;
  }).join("\n");
}

export const demoQuestions = {
  cost: [
    ["이 상품의 이익은?", "What is this product’s gross profit?"],
    ["마진율은?", "What is its margin?"],
    ["이 상품도 같은 지표로 보여줘", "Show the same metric for this product."],
    ["아까 A와 비교하면?", "How does that compare with product A from earlier?"],
    ["지금 상품의 단위원가는?", "What is the unit cost of the current product?"],
    ["전월보다 얼마나 올랐어?", "How much did it increase from the previous month?"],
  ],
  period: [
    ["그 비율은?", "What is the percentage change?"],
    ["왜 올랐지?", "Why did it increase?"],
  ],
  regional: [
    ["이 지역의 분류별 매출은?", "What is revenue by category in this region?"],
    ["그중 가장 큰 분류는?", "Which category has the highest revenue?"],
    ["여기는?", "What about here?"],
    ["이전 지역 결과도 보여줘", "Show the result for the previous region."],
  ],
} as const;
