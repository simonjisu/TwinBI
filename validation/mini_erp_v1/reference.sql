WITH region_totals AS (
    SELECT
        region,
        count(*) AS sale_count,
        sum(quantity) AS quantity,
        sum(revenue) AS revenue,
        sum(cost) AS cost
    FROM public.sales_facts
    GROUP BY region
), ranked AS (
    SELECT
        row_number() OVER (ORDER BY revenue DESC) AS rank,
        region,
        sale_count,
        quantity,
        revenue,
        cost
    FROM region_totals
)
SELECT jsonb_build_object(
    'workflow', 'region_revenue_ranking',
    'currency', (SELECT min(currency) FROM public.sales_facts),
    'rows', jsonb_agg(
        jsonb_build_object(
            'rank', rank,
            'region', region,
            'sale_count', sale_count,
            'quantity', quantity,
            'revenue', to_char(revenue, 'FM9999999990.00'),
            'cost', to_char(cost, 'FM9999999990.00'),
            'gross_margin', to_char(revenue - cost, 'FM9999999990.00')
        ) ORDER BY rank
    )
)::text
FROM ranked;
