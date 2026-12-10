"""Test-only HTTP entrypoint; never expose Odoo's default database master secret."""
import os
import secrets
import tempfile


if os.environ.get("TWINBI_ODOO_COST_SANDBOX") != "1":
    raise RuntimeError("Refusing to start a non-sandbox ERP")
with tempfile.NamedTemporaryFile(mode="w", prefix="e1-odoo-", suffix=".conf", delete=False) as config:
    config.write("[options]\nadmin_passwd = " + secrets.token_hex(32) + "\ndata_dir = /var/lib/odoo\n")
os.execv("/entrypoint.sh", ["/entrypoint.sh", "odoo", "--config=" + config.name,
    "--database=twinbi_odoo19_community_cost_v1", "--db-filter=^twinbi_odoo19_community_cost_v1$",
    "--no-database-list", "--max-cron-threads=0"])
