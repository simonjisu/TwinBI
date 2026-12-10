BEGIN;

UPDATE res_currency SET active = true WHERE name = 'KRW';

UPDATE res_partner AS partner
SET
    name = 'TwinBI Korea',
    country_id = (SELECT id FROM res_country WHERE code = 'KR'),
    email = 'owner@example.invalid',
    phone = '+82-00-0000-0000',
    vat = 'SYNTHETIC-PRIVATE'
FROM res_company AS company
WHERE company.partner_id = partner.id AND company.id = 1;

UPDATE res_company
SET
    name = 'TwinBI Korea',
    currency_id = (SELECT id FROM res_currency WHERE name = 'KRW'),
    account_fiscal_country_id = (SELECT id FROM res_country WHERE code = 'KR'),
    chart_template = 'kr'
WHERE id = 1;

WITH partner AS (
    INSERT INTO res_partner (name, autopost_bills, active, is_company, country_id)
    VALUES (
        'TwinBI Excluded US',
        'ask',
        true,
        true,
        (SELECT id FROM res_country WHERE code = 'US')
    )
    RETURNING id
)
INSERT INTO res_company (
    name,
    partner_id,
    currency_id,
    layout_background,
    fiscalyear_last_day,
    fiscalyear_last_month,
    account_price_include,
    active
)
SELECT
    'TwinBI Excluded US',
    partner.id,
    (SELECT id FROM res_currency WHERE name = 'USD'),
    source.layout_background,
    source.fiscalyear_last_day,
    source.fiscalyear_last_month,
    source.account_price_include,
    true
FROM partner
CROSS JOIN res_company AS source
WHERE source.id = 1;

INSERT INTO account_account (account_type, name, code_store, active, reconcile)
SELECT
    account.account_type,
    jsonb_build_object('en_US', account.name),
    jsonb_build_object(company.id::text, account.code),
    true,
    account.reconcile
FROM res_company AS company
CROSS JOIN (
    VALUES
        ('income', 'Excluded Product Sales', '400000', false),
        ('asset_receivable', 'Excluded Receivable', '121000', true)
) AS account(account_type, name, code, reconcile)
WHERE company.name = 'TwinBI Excluded US';

INSERT INTO account_journal (
    company_id,
    code,
    type,
    invoice_reference_type,
    invoice_reference_model,
    name,
    active,
    show_on_dashboard
)
SELECT
    company.id,
    'XINV',
    'sale',
    'invoice',
    'odoo',
    '{"en_US":"Excluded Sales"}'::jsonb,
    true,
    false
FROM res_company AS company
WHERE company.name = 'TwinBI Excluded US';

CREATE TEMP TABLE fixture_moves (
    document text PRIMARY KEY,
    company_name text NOT NULL,
    move_type text NOT NULL,
    state text NOT NULL,
    invoice_date date NOT NULL,
    product_balance numeric NOT NULL,
    tax_balance numeric NOT NULL
) ON COMMIT DROP;

INSERT INTO fixture_moves VALUES
    ('TWINBI-KR-INV-001', 'TwinBI Korea',       'out_invoice', 'posted', DATE '2026-01-10', -1000.00, -100.00),
    ('TWINBI-KR-REF-001', 'TwinBI Korea',       'out_refund',  'posted', DATE '2026-01-20',   200.00,   20.00),
    ('TWINBI-KR-INV-002', 'TwinBI Korea',       'out_invoice', 'posted', DATE '2026-02-05',  -500.00,  -50.00),
    ('TWINBI-KR-DRAFT',   'TwinBI Korea',       'out_invoice', 'draft',  DATE '2026-03-01',  -900.00,  -90.00),
    ('TWINBI-KR-CANCEL',  'TwinBI Korea',       'out_invoice', 'cancel', DATE '2026-03-02',  -700.00,  -70.00),
    ('TWINBI-US-INV-001', 'TwinBI Excluded US', 'out_invoice', 'posted', DATE '2026-01-15', -9999.00,    0.00);

INSERT INTO account_move (
    name,
    journal_id,
    company_id,
    currency_id,
    state,
    move_type,
    auto_post,
    date,
    invoice_date
)
SELECT
    fixture.document,
    journal.id,
    company.id,
    company.currency_id,
    fixture.state,
    fixture.move_type,
    'no',
    fixture.invoice_date,
    fixture.invoice_date
FROM fixture_moves AS fixture
JOIN res_company AS company ON company.name = fixture.company_name
JOIN LATERAL (
    SELECT id
    FROM account_journal
    WHERE company_id = company.id AND type = 'sale'
    ORDER BY id
    LIMIT 1
) AS journal ON true;

WITH line_values AS (
    SELECT
        move.id AS move_id,
        move.company_id,
        move.currency_id,
        move.journal_id,
        move.state,
        move.date,
        move.invoice_date,
        line.display_type,
        line.balance,
        line.quantity,
        line.account_type,
        line.label
    FROM account_move AS move
    JOIN fixture_moves AS fixture ON fixture.document = move.name
    CROSS JOIN LATERAL (
        VALUES
            ('product',      fixture.product_balance, 1::numeric, 'income',          'Product revenue'),
            ('tax',          fixture.tax_balance,     0::numeric, 'income',          'Tax excluded'),
            ('payment_term', -(fixture.product_balance + fixture.tax_balance), 0::numeric, 'asset_receivable', 'Receivable')
    ) AS line(display_type, balance, quantity, account_type, label)
)
INSERT INTO account_move_line (
    move_id,
    company_id,
    currency_id,
    company_currency_id,
    journal_id,
    account_id,
    parent_state,
    display_type,
    name,
    date,
    invoice_date,
    balance,
    amount_currency,
    debit,
    credit,
    quantity
)
SELECT
    line.move_id,
    line.company_id,
    line.currency_id,
    line.currency_id,
    line.journal_id,
    account.id,
    line.state,
    line.display_type,
    line.label,
    line.date,
    line.invoice_date,
    line.balance,
    line.balance,
    greatest(line.balance, 0),
    greatest(-line.balance, 0),
    line.quantity
FROM line_values AS line
JOIN LATERAL (
    SELECT id
    FROM account_account
    WHERE account_type = line.account_type
      AND code_store ? line.company_id::text
    ORDER BY id
    LIMIT 1
) AS account ON true;

COMMIT;
