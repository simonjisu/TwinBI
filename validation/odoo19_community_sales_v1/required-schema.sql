WITH required(table_name, column_name) AS (
    VALUES
        ('account_move', 'id'),
        ('account_move', 'company_id'),
        ('account_move', 'currency_id'),
        ('account_move', 'state'),
        ('account_move', 'move_type'),
        ('account_move', 'date'),
        ('account_move', 'invoice_date'),
        ('account_move_line', 'id'),
        ('account_move_line', 'move_id'),
        ('account_move_line', 'company_id'),
        ('account_move_line', 'currency_id'),
        ('account_move_line', 'display_type'),
        ('account_move_line', 'balance'),
        ('res_company', 'id'),
        ('res_company', 'name'),
        ('res_company', 'currency_id'),
        ('res_currency', 'id'),
        ('res_currency', 'name')
), required_tables AS (
    SELECT DISTINCT table_name FROM required
), lines AS (
    SELECT
        table_name,
        0 AS position,
        concat_ws('|', 'table', table_name, table_type) AS line
    FROM information_schema.tables
    JOIN required_tables USING (table_name)
    WHERE table_schema = 'public'
    UNION ALL
    SELECT
        columns.table_name,
        columns.ordinal_position AS position,
        concat_ws(
            '|',
            'column',
            columns.table_name,
            columns.column_name,
            columns.data_type,
            columns.udt_name,
            CASE columns.is_nullable WHEN 'NO' THEN 'not null' ELSE 'nullable' END
        ) AS line
    FROM information_schema.columns AS columns
    JOIN required USING (table_name, column_name)
    WHERE columns.table_schema = 'public'
)
SELECT line FROM lines ORDER BY table_name, position;
