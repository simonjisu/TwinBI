"""Exercise the actual Superset connection hook on a reused raw DBAPI cursor."""
import os
from contextlib import closing

import psycopg2
from sqlalchemy import create_engine

import superset_config  # Registers exactly the production connection hooks.
from odoo_cost_guard import APPLICATION, VIEW
from source_policy import SourceRejected, source_target

target,_=source_target("odoo-cost-db",5432,"disable")
engine=create_engine("postgresql+psycopg2://odoo_cost_analytics:"+
    os.environ["TWINBI_COST_READER_PASSWORD"]+"@odoo-cost-db:5432/twinbi_odoo19_community_cost_v1",
    connect_args={**target,"application_name":APPLICATION,
                  "options":"-c default_transaction_read_only=on -c statement_timeout=5000"})
with psycopg2.connect(host="odoo-cost-db",dbname="twinbi_odoo19_community_cost_v1",user="odoo",
                      password=os.environ["TWINBI_COST_WRITER_PASSWORD"]) as owner:
    owner.autocommit=True
    with owner.cursor() as writer, closing(engine.raw_connection()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT count(*) FROM {VIEW}")
            expected=cursor.fetchone()
            writer.execute("SELECT latest_version FROM ir_module_module WHERE name='sale_stock'")
            version=writer.fetchone()[0]
            try:
                writer.execute("UPDATE ir_module_module SET latest_version='E2-reused-drift' WHERE name='sale_stock'")
                owner.commit()
                try:
                    cursor.execute(f"SELECT count(*) FROM {VIEW}")
                except SourceRejected as error:
                    if error.reason!="odoo_cost_module_fingerprint_changed":
                        raise
                else:
                    raise AssertionError("Reused raw cursor bypassed the live cost gate")
            finally:
                writer.execute("UPDATE ir_module_module SET latest_version=%s WHERE name='sale_stock'",(version,))
                owner.commit()
            cursor.execute(f"SELECT count(*) FROM {VIEW}")
            if cursor.fetchone()!=expected:
                raise AssertionError("Reused raw cursor did not recover")
engine.dispose()
print("E2 Superset reused raw DBAPI cursor rejected module drift and recovered")
