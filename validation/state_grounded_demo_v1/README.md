# State-grounded demo v1: independent validation input

Run `python3 scripts/validate-state-grounded-demo-v1` from the checkout root.
The default input is [oracle.json](oracle.json). `--oracle` accepts a complete
copy of that versioned JSON, not arbitrary scenarios or a product response.
Required sections are `version`, `validation_kind`, `product_baseline`,
`live_binding_status`, `sources`, `metric_expressions`, `states`,
`execution_order`, `turns`, `same_question_pairs`, `negative_cases` and
`model_boundary`. A turn specifies question/actions, current state, metric,
operation, source, evidence states, expected output and current/target support.
This is a stdlib-only **static corpus integrity and arithmetic check**, not a
product/API/browser/model gate. It neither starts Docker nor modifies a DB.
No runtime module is imported. Fixture files are pinned by SHA-256 in the driver.
The narrow literal reader only handles these trusted, pinned SQL inputs; it is
not an uploaded-file parser or a replacement PostgreSQL fixture test.

`oracle.json` is hand-authored evaluator input. The driver independently sums
literal source rows with `Decimal`, compares both older independent oracles,
then checks the 12 target turns' metric, operation, scope, source and numbers.
It reuses the existing validation-only `cost_workflows_v1/reference.py`, never
the product query builder. Changing this new expected profit to 6401, source to
an unrelated chart, scope to another product, dropping a turn, allowing the
two-row cohort or claiming live success must fail its mutation controls.
`--oracle /path/to/file.json` also permits a deliberately malformed or corrupted
copy; nonzero exit means invalid input, not product failure.
The older oracles are `../cost_workflows_v1/expected.json` and
`../mini_erp_v1/expected.json`. D0 is input/baseline preparation; D3 is future
model interpretation and D4 is future approved period-comparison execution.
S1/S2/S3 denote cost profitability, linked regional revenue and unit-cost
comparison conversations, respectively.

## Independent facts

- A February: 80 ea, revenue 16000 KRW, COGS 9600, profit 6400, margin 40%,
  **weighted** unit cost 120 KRW/ea. Its two rows' unweighted unit-cost average
  is 110 and must not be used. B February: margin 30%; B−A is −10 percentage
  points, not −10 percent relative change.
  The actual chart expression returns ratio 0.4/0.3; the oracle's `margin_pct`
  explicitly multiplies by 100 for display 40/30. Do not compare raw ratio to
  percent without this unit conversion.
- A January unit cost 100; February change +20 KRW/ea and +20%. Aggregate
  evidence cannot identify the cause. The new comparison function is a D4
  target, not an existing MCP function at the pinned baseline.
- Seoul category revenue: Software 850, Hardware 520; Busan: Software 500,
  Hardware 260, Services 180. Both top category labels are Software: matching
  that word alone is not a pass. Region, metric, source and value must match.
- S1→S3 runs in one `main_story` session without clearing its history; S3
  explicitly changes B back to A and margin intent to unit-cost intent. S2 is
  another `mini_story`, not a source substitution inside the cost conversation.
- `actions` are the prescribed real BI sequence. They are **not a claim that
  the browser actions were executed**. Wait for actual successful target
  chart-data and canonical Chat state; do not use a timed sleep as an ACK.

## Live binding still required for D0

Numeric chart/dashboard/dataset IDs and native filter keys are intentionally
absent. Match the symbolic chart/table/metric/grain to the **same fresh
project's** bootstrap manifest. Keep actual source/dataset ID, request/response
hash and scope, cache/query time, request→response association, observed state
revision, accepted normalization and live policy provenance as separate runtime
evidence. The corpus hash identifies an oracle, not a verified ERP snapshot or
successful BI request. `live_binding_status` here remains pending: successful
live capture is recorded by Planner outside this static input.
The separate [chart input contract](chart-contract.json) fixes D1 admission and
D3 metadata targets. This static driver does not read or validate that contract;
its limits and payload rules require the later live product gates.

Cost `invoice_month` filter excludes the all-completed-month comparison charts.
Their rows must retain each actual month; a February UI selection does not make
the whole response February-only. Profitability chart amounts may supply the
first questions; D4's approved workflow records a separate derived comparison
with accepted current/previous summary lineage. Never turn a source label or a
chart title into evidence of a successful query.

After D0 locks live scope, supported response shape, freshness and size limits,
D1–D5 must actually exercise immutable evidence and model retrieval. Every turn
has `current_support` and `target_evidence`; static success does not imply that
any future conversational path or real-model selection succeeded.

## Model isolation and controls

This directory and expected answers are evaluator-only. No runtime/model payload
may read the corpus, selected gold chart, gold values, turn ID or expected
answers. D3 metadata/opaque-scope approval and outbound-payload capture are still
pending; the baseline sends only the current user question. Question references
to A or a region are user input, not permission for arbitrary DB metadata egress.

Odoo A/February has 2 contributing rows, B/February 1. Seoul/Busan have 4/3 rows;
their category groups contain 2/2 and 1/1/1 rows. None passes the minimum-five
numeric-output group gate, even for a localhost model. The independent
`egress_facts/five` fixture has **five distinct observations**, sum 199; it is
the separately allowlisted aggregate-only positive, not replicated cost rows.
Four rows, its two-row subgroup, default-deny, identifier and sensitive fields
remain denied. The static check verifies oracle policy arithmetic, **not an
implemented payload policy or real endpoint capture**.

`same_question_pairs` use one exact question at two scopes. For the masked
control, preserve the same owned A/B candidates and history but remove current
selection and its proxies (current flags, informative ordering, timestamps and
latest-state tools). No prior completed answer may uniquely name the current
scope. Then clarify is valid; guessing the right number is not state use.
These synthetic acceptance cases are not held-out research data. The Validator's
D3 paraphrase holdout must remain separate from both this public corpus and any
model prompt/examples. Do not report this static check as accuracy or a paper
benchmark. `negative_cases` are future runtime obligations, not negative E2E
passes produced by this driver.
`N-native-vs-selection` concerns precedence in already accepted canonical state,
not permission to accept a contradictory or malformed chart-data request.
