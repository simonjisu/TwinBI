"""Synthetic sandbox writer, executed by Odoo shell. Never reads an oracle.

TWINBI_ODOO_COST_ACTION is seed (idempotent) or append_march (idempotent).
The only allowed database is the explicitly named disposable cost fixture.
"""
import os
import secrets
import re
from datetime import date
from pathlib import Path

from freezegun import freeze_time
from odoo import Command
from odoo.exceptions import UserError


VERSION = "odoo19_community_cost_v1"
MARKER = "twinbi.cost_fixture.version"
if os.environ.get("TWINBI_ODOO_COST_SANDBOX") != "1" or env.cr.dbname != "twinbi_odoo19_community_cost_v1":
    raise RuntimeError("Refusing to seed a non-sandbox database")
action = os.environ.get("TWINBI_ODOO_COST_ACTION", "seed")
if action not in ("seed", "append_march"):
    raise RuntimeError("Unknown cost fixture action")
env = env(context=dict(env.context, lang="en_US", tz="UTC", tracking_disable=True, mail_create_nosubscribe=True))
params = env["ir.config_parameter"].sudo()
marker = params.get_param(MARKER)
if marker and marker != VERSION:
    raise RuntimeError("Unexpected existing cost fixture marker")


def check(label, actual, expected):
    if actual != expected:
        raise AssertionError(f"{label}: expected {expected!r}, observed {actual!r}")


def setup_company(company):
    company.write({"country_id": env.ref("base.kr").id, "currency_id": env.ref("base.KRW").id})
    company.env["account.chart.template"].try_loading("kr", company, install_demo=False)
    account = company.env["account.account"].search([("code", "=", "112101"), ("company_ids", "in", company.ids)])
    journal = company.env["account.journal"].search([("code", "=", "STJ"), ("company_id", "=", company.id)])
    account.ensure_one()
    journal.ensure_one()
    company.write({"cost_method": "fifo", "inventory_valuation": "real_time", "inventory_period": "manual",
                   "account_stock_valuation_id": account.id, "account_stock_journal_id": journal.id})
    return company


def product(code, unit=None):
    return env["product.product"].create({
        "name": code, "default_code": code, "company_id": env.company.id,
        "type": "consu", "is_storable": True, "categ_id": category.id,
        "uom_id": (unit or env.ref("uom.product_uom_unit")).id,
        "invoice_policy": "delivery", "purchase_method": "receive",
        "taxes_id": [Command.clear()], "supplier_taxes_id": [Command.clear()],
    })


def complete(picking):
    picking.action_assign()
    for move in picking.move_ids:
        move.quantity = move.product_uom_qty
        move.picked = True
    picking.with_context(skip_backorder=True).button_validate()
    check("transfer state", picking.state, "done")
    check("transfer day", picking.date_done.date(), date.today())
    for move in picking.move_ids:
        check("stock movement day", move.date.date(), date.today())


def trade(key, item, qty, purchase_price, sale_price, day, *, bill=True, state="posted", lines=1):
    """One real PO/receipt/bill and SO/delivery/invoice; no manual valuation writes."""
    with freeze_time(day + " 10:00:00"):
        po = env["purchase.order"].create({"partner_id": vendor.id, "partner_ref": key,
            "order_line": [Command.create({"product_id": item.id, "product_qty": qty,
                "price_unit": purchase_price, "date_planned": date.today(), "tax_ids": [Command.clear()]})]})
        po.button_confirm()
        complete(po.picking_ids)
        check("received", sum(po.order_line.mapped("qty_received")), qty)
        if bill:
            po.action_create_invoice()
            po.invoice_ids.write({"invoice_date": date.today(), "ref": key + "-BILL"})
            po.invoice_ids.action_post()
            check("vendor accounting day", po.invoice_ids.date, date.today())
            check("bill amount", po.invoice_ids.amount_untaxed, qty * purchase_price)
        so = env["sale.order"].create({"partner_id": customer.id, "client_order_ref": key,
            "order_line": [Command.create({"product_id": item.id, "product_uom_qty": qty / lines,
                "price_unit": sale_price, "tax_ids": [Command.clear()]}) for _ in range(lines)]})
        so.action_confirm()
        complete(so.picking_ids)
        check("delivered", sum(so.order_line.mapped("qty_delivered")), qty)
        invoice = so._create_invoices()
        invoice.write({"invoice_date": date.today(), "ref": key})
        if state == "posted":
            invoice.action_post()
        elif state == "cancel":
            invoice.button_cancel()
        check("invoice state", invoice.state, state)
        check("invoice accounting day", invoice.date, date.today())
        if bill:
            check("billed quantity", sum(po.order_line.mapped("qty_invoiced")), qty)
        return invoice


def close_period(company, day):
    with freeze_time(day + " 18:00:00"):
        physical = sum(company.stock_value(at_date=day).values())
        accounting = sum(company.stock_accounting_value(at_date=day).values())
        check("complete period stock reconciliation", physical, accounting)
        # Odoo deliberately raises this exact message when no adjustment is needed.
        try:
            company.action_close_stock_valuation(at_date=day, auto_post=True)
        except UserError as exc:
            if str(exc) != "Everything is correctly closed":
                raise
        check("closed reconciliation", sum(company.stock_value(at_date=day).values()),
              sum(company.stock_accounting_value(at_date=day).values()))
        company.write({"hard_lock_date": day})


if not marker:
    if action != "seed":
        raise RuntimeError("Seed the fresh sandbox before appending March")
    # A marker alone never permits overwriting an arbitrary existing ERP.
    if env["account.move"].search_count([]) or env["stock.move"].search_count([]) or env["sale.order"].search_count([]):
        raise RuntimeError("Refusing to seed a non-empty ERP")
    company = env.company
    company.name = "한빛상품"
    env = env(context=dict(env.context, allowed_company_ids=[company.id]))
    company = setup_company(env.company)
    category = env["product.category"].create({"name": "E1 FIFO perpetual", "property_cost_method": "fifo", "property_valuation": "real_time"})
    vendor = env["res.partner"].create({"name": "E1 Synthetic Vendor", "supplier_rank": 1})
    customer = env["res.partner"].create({"name": "E1 Synthetic Customer", "customer_rank": 1})
    a, b = product("A"), product("B")
    trade("A-JAN", a, 100, 100, 180, "2026-01-05")
    trade("B-JAN", b, 50, 200, 300, "2026-01-10")
    close_period(company, "2026-01-31")
    trade("A-FEB-LOW", a, 20, 90, 200, "2026-02-05")
    trade("A-FEB-HIGH", a, 60, 130, 200, "2026-02-10")
    trade("B-FEB", b, 70, 210, 300, "2026-02-15")
    close_period(company, "2026-02-28")
    # Future negative cases do not contaminate the completed Jan/Feb periods.
    trade("NEG-DRAFT", product("E1-DRAFT"), 2, 100, 180, "2026-04-05", state="draft")
    trade("NEG-CANCEL", product("E1-CANCEL"), 2, 100, 180, "2026-04-06", state="cancel")
    trade("NEG-UNBILLED", product("E1-UNBILLED"), 2, 100, 180, "2026-04-07", bill=False)
    trade("NEG-UNIT", product("E1-UNIT", env.ref("uom.product_uom_dozen")), 2, 1200, 1800, "2026-04-08")
    trade("NEG-DUPLICATE", product("E1-DUPLICATE"), 2, 100, 180, "2026-04-09", lines=2)
    primary_env = env
    other = env["res.company"].create({"name": "E1 Other Company", "country_id": env.ref("base.kr").id})
    env = env(context=dict(env.context, allowed_company_ids=[other.id]))
    other = setup_company(env.company)
    env["stock.warehouse"].create({"name": "E1 Other Warehouse", "code": "E1O", "company_id": other.id})
    category = env["product.category"].create({"name": "E1 Other FIFO", "property_cost_method": "fifo", "property_valuation": "real_time"})
    vendor, customer = vendor.with_env(env), customer.with_env(env)
    trade("NEG-COMPANY", product("OTHER-A"), 1, 100, 999, "2026-02-15")
    env = primary_env
    password_file = Path("/run/secrets/odoo_ui_password")
    password = os.environ.get("TWINBI_ODOO_COST_ADMIN_PASSWORD") or (password_file.read_text().strip() if password_file.exists() else secrets.token_hex(32))
    if not re.fullmatch(r"[0-9a-f]{64}", password):
        raise RuntimeError("Sandbox UI password must be 64 lowercase hexadecimal characters")
    env.ref("base.user_admin").write({"login": "twinbi_sandbox_admin", "password": password})
    env["ir.config_parameter"].sudo().set_param(MARKER, VERSION)
    env.cr.commit()
    print("E1_SEED: committed " + VERSION)
elif action == "seed":
    print("E1_SEED: already seeded; no changes")

if action == "append_march":
    env = env(context=dict(env.context, allowed_company_ids=env["res.company"].search([("name", "=", "한빛상품")]).ids))
    company = env.company
    if env["account.move"].search_count([("ref", "=", "A-MAR"), ("company_id", "=", company.id)]):
        print("E1_MARCH: already appended; no changes")
    else:
        check("March predecessor lock", str(company.hard_lock_date), "2026-02-28")
        category = env["product.category"].search([("name", "=", "E1 FIFO perpetual")])
        vendor = env["res.partner"].search([("name", "=", "E1 Synthetic Vendor")])
        customer = env["res.partner"].search([("name", "=", "E1 Synthetic Customer")])
        a = env["product.product"].search([("default_code", "=", "A"), ("company_id", "=", company.id)])
        a.ensure_one()
        trade("A-MAR", a, 10, 100, 200, "2026-03-05")
        close_period(company, "2026-03-31")
        env.cr.commit()
        print("E1_MARCH: committed; A quantity 10, revenue 2000, cost 1000")
