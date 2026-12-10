#!/bin/sh
set -eu

psql \
    --set=ON_ERROR_STOP=1 \
    --set=ingest_password="$MANAGED_INGEST_PASSWORD" \
    --set=reader_password="$MANAGED_READER_PASSWORD" \
    --username twinbi \
    --dbname twinbi_managed <<'SQL'
REVOKE TEMP ON DATABASE twinbi_managed FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

CREATE ROLE twinbi_ingest LOGIN NOINHERIT PASSWORD :'ingest_password';
CREATE ROLE twinbi_reader LOGIN NOINHERIT PASSWORD :'reader_password';
ALTER ROLE twinbi_reader SET temp_file_limit = '32MB';
GRANT CONNECT ON DATABASE twinbi_managed TO twinbi_ingest, twinbi_reader;

CREATE SCHEMA managed AUTHORIZATION twinbi_ingest;
GRANT USAGE ON SCHEMA managed TO twinbi_reader;
ALTER DEFAULT PRIVILEGES FOR ROLE twinbi_ingest IN SCHEMA managed
    GRANT SELECT ON TABLES TO twinbi_reader;
SQL
