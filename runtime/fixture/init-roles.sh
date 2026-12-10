#!/bin/sh
set -eu

case "$POSTGRES_PASSWORD" in
    *[!0-9a-f]*|'') exit 1 ;;
esac

psql \
    --set=ON_ERROR_STOP=1 \
    --set=runtime_password="$POSTGRES_PASSWORD" \
    --username twinbi \
    --dbname mini_erp_v1 <<'SQL'
REVOKE TEMP ON DATABASE mini_erp_v1 FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

CREATE ROLE source_safe LOGIN NOINHERIT PASSWORD :'runtime_password';
CREATE ROLE source_writer_parent NOLOGIN NOINHERIT;
CREATE ROLE source_unsafe_writer LOGIN NOINHERIT PASSWORD :'runtime_password';
CREATE ROLE source_unsafe_inherited LOGIN INHERIT PASSWORD :'runtime_password';
CREATE ROLE source_unsafe_creator LOGIN NOINHERIT PASSWORD :'runtime_password';
CREATE ROLE source_unsafe_owner LOGIN NOINHERIT PASSWORD :'runtime_password';
CREATE ROLE source_unsafe_super LOGIN SUPERUSER PASSWORD :'runtime_password';

ALTER ROLE source_safe SET temp_file_limit = '32MB';

GRANT CONNECT ON DATABASE mini_erp_v1 TO
    source_safe,
    source_unsafe_writer,
    source_unsafe_inherited,
    source_unsafe_creator,
    source_unsafe_owner;
GRANT USAGE ON SCHEMA public TO
    source_safe,
    source_writer_parent,
    source_unsafe_writer,
    source_unsafe_inherited,
    source_unsafe_creator,
    source_unsafe_owner;
GRANT SELECT ON public.sales_facts TO
    source_safe,
    source_writer_parent,
    source_unsafe_writer,
    source_unsafe_inherited,
    source_unsafe_creator,
    source_unsafe_owner;
GRANT INSERT ON public.sales_facts TO source_writer_parent, source_unsafe_writer;
GRANT source_writer_parent TO source_unsafe_inherited;
GRANT CREATE ON SCHEMA public TO source_unsafe_creator;

CREATE TABLE public.unsafe_owned (id bigint PRIMARY KEY);
ALTER TABLE public.unsafe_owned OWNER TO source_unsafe_owner;

CREATE TABLE public.large_facts AS
SELECT
    value AS row_id,
    CASE value % 3 WHEN 0 THEN 'A' WHEN 1 THEN 'B' ELSE 'C' END AS segment,
    value::numeric(12, 2) AS amount
FROM generate_series(1, 20000) AS value;
ALTER TABLE public.large_facts ADD PRIMARY KEY (row_id);
GRANT SELECT ON public.large_facts TO source_safe;

CREATE VIEW public.sales_view AS SELECT * FROM public.sales_facts;
GRANT SELECT ON public.sales_view TO source_safe;

ANALYZE public.sales_facts;
ANALYZE public.large_facts;
SQL
