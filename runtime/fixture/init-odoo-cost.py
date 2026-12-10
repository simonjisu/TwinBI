"""First creation only: never replay module XML over an existing sandbox."""
import os

import psycopg2

database = "twinbi_odoo19_community_cost_v1"
with psycopg2.connect(host=os.environ["HOST"],user=os.environ["USER"],password=os.environ["PASSWORD"],dbname="postgres") as connection:
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_database WHERE datname=%s", (database,))
        exists = cursor.fetchone() is not None
if exists:
    print("E2 ERP database exists; skipping module installation")
else:
    os.execv("/entrypoint.sh", ["/entrypoint.sh","odoo","--database="+database,
        "--init=sale_management,purchase_stock,sale_stock,l10n_kr","--without-demo=True",
        "--stop-after-init","--no-http","--max-cron-threads=0"])
