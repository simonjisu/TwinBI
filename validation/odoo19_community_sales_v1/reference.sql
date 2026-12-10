WITH scoped AS (
    SELECT
        date_trunc('month', COALESCE(move.invoice_date, move.date))::date AS invoice_month,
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
SELECT jsonb_build_object(
    'company', 'TwinBI Korea',
    'currency', 'KRW',
    'rows', COALESCE(
        jsonb_agg(
            jsonb_build_object(
                'month', to_char(invoice_month, 'YYYY-MM'),
                'net_revenue', to_char(net_revenue, 'FM999999999999990.00'),
                'invoice_revenue', to_char(invoice_revenue, 'FM999999999999990.00'),
                'refund_revenue', to_char(COALESCE(refund_revenue, 0), 'FM999999999999990.00'),
                'document_count', document_count,
                'product_line_count', product_line_count
            )
            ORDER BY invoice_month
        ),
        '[]'::jsonb
    )
)
FROM monthly;
