#!/bin/sh
set -eu

case "$POSTGRES_PASSWORD" in
    *[!0-9a-f]*|'') exit 1 ;;
esac

database=twinbi_odoo19_community_sales_v1

view_ready=$(psql --username odoo --dbname "$database" --tuples-only \
    --no-align --command \
    "SELECT to_regclass('public.twinbi_monthly_net_invoiced_revenue_v1') IS NOT NULL")
mismatch_ready=$(psql --username odoo --dbname postgres --tuples-only \
    --no-align --command \
    "SELECT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'twinbi_odoo19_mismatch')")
if [ "$view_ready" = t ] && [ "$mismatch_ready" = t ]; then
    exit 0
fi

psql --set=ON_ERROR_STOP=1 --username odoo --dbname "$database" \
    --file /fixture/fixture.sql

psql \
    --set=ON_ERROR_STOP=1 \
    --set=analytics_password="$POSTGRES_PASSWORD" \
    --username odoo \
    --dbname "$database" <<'SQL'
REVOKE TEMP ON DATABASE twinbi_odoo19_community_sales_v1 FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

CREATE ROLE odoo_analytics LOGIN NOINHERIT PASSWORD :'analytics_password';
ALTER ROLE odoo_analytics SET default_transaction_read_only = on;
ALTER ROLE odoo_analytics SET row_security = on;
ALTER ROLE odoo_analytics SET temp_file_limit = '32MB';
GRANT CONNECT ON DATABASE twinbi_odoo19_community_sales_v1 TO odoo_analytics;
GRANT USAGE ON SCHEMA public TO odoo_analytics;

ALTER TABLE account_move ENABLE ROW LEVEL SECURITY;
ALTER TABLE account_move_line ENABLE ROW LEVEL SECURITY;
ALTER TABLE res_company ENABLE ROW LEVEL SECURITY;

CREATE POLICY twinbi_company_scope ON account_move
    FOR SELECT TO odoo_analytics USING (company_id = 1);
CREATE POLICY twinbi_company_scope ON account_move_line
    FOR SELECT TO odoo_analytics USING (company_id = 1);
CREATE POLICY twinbi_company_scope ON res_company
    FOR SELECT TO odoo_analytics USING (id = 1);

GRANT SELECT (id, company_id, currency_id, state, move_type, date, invoice_date)
    ON account_move TO odoo_analytics;
GRANT SELECT (id, move_id, company_id, currency_id, display_type, balance)
    ON account_move_line TO odoo_analytics;
GRANT SELECT (id, name, currency_id) ON res_company TO odoo_analytics;
GRANT SELECT (id, name) ON res_currency TO odoo_analytics;
GRANT SELECT (name, latest_version, state) ON ir_module_module TO odoo_analytics;

CREATE VIEW twinbi_monthly_net_invoiced_revenue_v1
WITH (security_barrier = true, security_invoker = true) AS
WITH scoped AS (
    SELECT
        date_trunc('month', COALESCE(move.invoice_date, move.date))::date
            AS invoice_month,
        move.id AS move_id,
        move.move_type,
        -line.balance AS revenue
    FROM account_move AS move
    JOIN account_move_line AS line ON line.move_id = move.id
    JOIN res_company AS company ON company.id = move.company_id
    JOIN res_currency AS currency ON currency.id = company.currency_id
    WHERE company.id = 1
      AND company.name = 'TwinBI Korea'
      AND currency.name = 'KRW'
      AND move.currency_id = company.currency_id
      AND line.company_id = move.company_id
      AND line.currency_id = company.currency_id
      AND move.state = 'posted'
      AND move.move_type IN ('out_invoice', 'out_refund')
      AND line.display_type = 'product'
), monthly AS (
    SELECT
        invoice_month,
        sum(revenue) AS net_revenue,
        sum(revenue) FILTER (WHERE move_type = 'out_invoice') AS invoice_revenue,
        sum(revenue) FILTER (WHERE move_type = 'out_refund') AS refund_revenue,
        count(DISTINCT move_id) AS document_count,
        count(*) AS product_line_count
    FROM scoped
    GROUP BY invoice_month
)
SELECT
    invoice_month,
    'TwinBI Korea'::text AS company,
    'KRW'::text AS currency,
    net_revenue,
    invoice_revenue,
    COALESCE(refund_revenue, 0) AS refund_revenue,
    document_count,
    product_line_count
FROM monthly;

GRANT SELECT ON twinbi_monthly_net_invoiced_revenue_v1 TO odoo_analytics;
ANALYZE account_move;
ANALYZE account_move_line;
SQL

psql --set=ON_ERROR_STOP=1 --username odoo --dbname postgres <<'SQL'
DROP DATABASE IF EXISTS twinbi_odoo19_mismatch WITH (FORCE);
CREATE DATABASE twinbi_odoo19_mismatch
    WITH TEMPLATE twinbi_odoo19_community_sales_v1 OWNER odoo;
REVOKE TEMP ON DATABASE twinbi_odoo19_mismatch FROM PUBLIC;
GRANT CONNECT ON DATABASE twinbi_odoo19_mismatch TO odoo_analytics;
SQL

psql --set=ON_ERROR_STOP=1 --username odoo \
    --dbname twinbi_odoo19_mismatch <<'SQL'
UPDATE ir_module_module
SET latest_version = '19.0.mismatch'
WHERE name = 'sale_management';
UPDATE account_move SET invoice_date = date WHERE invoice_date IS NULL;
ALTER TABLE account_move ALTER COLUMN invoice_date SET NOT NULL;
SQL
