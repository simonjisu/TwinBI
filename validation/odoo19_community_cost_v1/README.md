# Odoo-native cost fixture

Run `./scripts/validate-odoo19-community-cost-v1` from the repository root.
It owns a uniquely named internal Docker network and disposable PostgreSQL/Odoo,
validates the five baseline trades through a fresh connection, tests the March
append/retry, and authenticates a fresh ERP web session to read an invoice form.
No external DB URL or existing volume is accepted. Success/failure removes its
own containers, networks, temporary logs and generated UI credential. An exact
invocation-owned tmpfs-backed volume shares Odoo's filestore across initialization,
shell and HTTP processes; cleanup removes only that generated volume.

`--serve` retains that invocation's loopback-only ERP after these checks for a
real browser form inspection. It prints the URL, login and a temporary 0600
password-file path, never the password. Ctrl-C cleans up the sandbox. The
automated web check covers HTTP authentication, `account.move.web_read`, the
web-client document and authenticated WebSocket 101/accept handshake through the
gateway; it does not claim a rendered-browser inspection.

## E2 seed interface

Run `seed.py` on stdin of the pinned image's `odoo shell` with:

- Database: `twinbi_odoo19_community_cost_v1` only.
- `TWINBI_ODOO_COST_SANDBOX=1` explicitly enables this test-only writer.
- `TWINBI_ODOO_COST_ACTION=seed` (default) or `append_march`.
- Optional `TWINBI_ODOO_COST_ADMIN_PASSWORD`: 64 lowercase hexadecimal digits.
  Alternatively mount the same value at `/run/secrets/odoo_ui_password`.
  Otherwise a random password is generated and discarded.

The initial seed requires no existing account/stock moves or sales orders.
After successful normal transactions it rotates the admin login to
`twinbi_sandbox_admin`, writes marker `twinbi.cost_fixture.version` with value
`odoo19_community_cost_v1`, and commits. Re-running seed with that marker performs
no writes. Do not pass the ERP writer credential to TwinBI or a model.

The primary company is `한빛상품`; A/B are `product.default_code`, scoped to that
company. Unit `ea` means `uom.product_uom_unit`, not a translated display label.
Company/category settings are FIFO/perpetual at invoicing; stock account 112101,
expense account 510001 and journal STJ. Runtime IDs are observation evidence, not
portable identifiers. Baseline hard lock is 2026-02-28. Each period also passes
received/billed/delivered/invoiced quantities, posted/balanced documents and stock
reconciliation; a lock or closing by itself is not a completeness proof.

`append_march` requires the existing marker and predecessor lock. It creates
A-MAR on 2026-03-05 (10 units bought at 100 and sold at 200), closes March and
advances the hard lock to 2026-03-31. Repeated append is a no-op. The main validator
checks these accounting/stock dates even though April negatives already exist.

## Data provenance and limitations

`seed.py` contains fixed economic inputs and normal ORM actions. It never reads
the W0 oracle. `verify.py` runs through a new connection after commit and compares
monthly aggregates to W0's independently authored `expected.json`. The manifest
pins the actual semantic export, module inventory and relevant schema. Semantic
rows use stable business keys and fixed business dates; database IDs, document
sequences, create/write timestamps are excluded from the hash and appear only in
the separate lineage output. No direct ledger/stock SQL insert is used.

Future April cases include draft, cancel, unbilled-but-posted sale, different
unit and duplicate product lines. Another company's February sale provides the
company isolation counterexample. Correct duplicate-line cost is 200; joining
by product instead of `cogs_origin_id` wrongly gives 400. These cases must not be
silently included in the approved completed-period projection.

`column-policy.json` is only an E1 raw-column proposal. E2 owns source grants,
RLS, invoker/barrier projection and its independent equivalence gate. This fixture
does not complete product onboarding, BI refresh, workflow execution, raw ledger
egress or purchase-cost attribution. Customer/supplier names are synthetic and
are not projection fields.
