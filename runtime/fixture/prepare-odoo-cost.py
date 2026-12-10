"""Data-owner preparation, never imported by API. Run with an explicit owner DSN.

Creates only grants/RLS and the approved projection, not ERP transaction data.
In the synthetic runtime the isolated bootstrap container owns this role.
"""
import json
import os
import sys
from pathlib import Path

import psycopg2
from psycopg2 import sql

root = Path(os.environ["TWINBI_ODOO_COST_MAPPING_DIR"])
spec = json.loads((root / "mapping.json").read_text())
password = os.environ["TWINBI_ODOO_COST_READER_PASSWORD"]
if len(password) < 32:
    raise RuntimeError("Reader password must have at least 32 characters")
role = "odoo_cost_analytics"
with psycopg2.connect(host=os.environ["HOST"], user=os.environ["USER"], password=os.environ["PASSWORD"],
                      dbname="twinbi_odoo19_community_cost_v1") as connection:
    with connection.cursor() as cur:
        cur.execute("SELECT value FROM ir_config_parameter WHERE key='twinbi.cost_fixture.version'")
        if cur.fetchone() != ("odoo19_community_cost_v1",):
            raise RuntimeError("Prepare only the separately seeded E1 synthetic fixture")
        cur.execute("SELECT to_regclass('public.twinbi_invoiced_product_cost_v1')")
        if cur.fetchone()[0] is not None:
            print("E2 projection already prepared; preserving existing policies and grants")
            sys.exit(0)
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,))
        if cur.fetchone() is None:
            cur.execute(sql.SQL("CREATE ROLE {} LOGIN NOINHERIT PASSWORD %s").format(sql.Identifier(role)), (password,))
        cur.execute(sql.SQL("ALTER ROLE {} SET default_transaction_read_only=on").format(sql.Identifier(role)))
        cur.execute(sql.SQL("ALTER ROLE {} SET row_security=on").format(sql.Identifier(role)))
        cur.execute(sql.SQL("ALTER ROLE {} SET temp_file_limit='32MB'").format(sql.Identifier(role)))
        cur.execute("REVOKE TEMP ON DATABASE twinbi_odoo19_community_cost_v1 FROM PUBLIC")
        cur.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        cur.execute(sql.SQL("GRANT CONNECT ON DATABASE twinbi_odoo19_community_cost_v1 TO {}").format(sql.Identifier(role)))
        cur.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(role)))
        for table, column in spec["rls"].items():
            cur.execute(sql.SQL("ALTER TABLE {} ENABLE ROW LEVEL SECURITY").format(sql.Identifier(table)))
            cur.execute(sql.SQL("DROP POLICY IF EXISTS twinbi_cost_scope ON {}").format(sql.Identifier(table)))
            cur.execute(sql.SQL("CREATE POLICY twinbi_cost_scope ON {} FOR SELECT TO {} USING ({})").format(
                sql.Identifier(table), sql.Identifier(role), sql.SQL(column)))
        for table, columns in spec["columns"].items():
            cur.execute(sql.SQL("GRANT SELECT ({}) ON {} TO {}").format(
                sql.SQL(",").join(map(sql.Identifier, columns)), sql.Identifier(table), sql.Identifier(role)))
        cur.execute("CREATE OR REPLACE VIEW twinbi_invoiced_product_cost_v1 WITH (security_invoker=true,security_barrier=true) AS "
                    + (root / "projection.sql").read_text())
        cur.execute(sql.SQL("GRANT SELECT ON twinbi_invoiced_product_cost_v1 TO {}").format(sql.Identifier(role)))
        for table in spec["columns"]:
            cur.execute(sql.SQL("ANALYZE {}").format(sql.Identifier(table)))
print("E2 provider-owned column grants, company RLS and cost projection prepared")
