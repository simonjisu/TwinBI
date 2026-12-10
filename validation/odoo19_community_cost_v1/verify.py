"""Independent observation from a new Odoo connection; never imports the seeder."""
import hashlib
import json
import os
import subprocess
from decimal import Decimal
from pathlib import Path


ROOT = Path("/fixture")
manifest = json.loads((ROOT / "manifest.json").read_text())
expected = json.loads(Path("/oracle/expected.json").read_text())["monthly"]
march = os.environ.get("TWINBI_E1_VERIFY_MARCH") == "1"
if march:
    expected["A/2026-03"] = {"quantity": "10", "revenue": "2000", "cost": "1000", "unit_cost": "100", "gross_profit": "1000"}
if env.cr.dbname != "twinbi_odoo19_community_cost_v1":
    raise RuntimeError("Wrong fixture database")


def check(label, actual, wanted):
    if actual != wanted:
        raise AssertionError(f"{label}: expected {wanted!r}, observed {actual!r}")


def number(value):
    return format(Decimal(str(value)).normalize(), "f") if value else "0"


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


company = env["res.company"].search([("name", "=", "한빛상품")])
company.ensure_one()
env = env(context=dict(env.context, allowed_company_ids=company.ids, lang="en_US", tz="UTC"))
company = env.company
check("marker", env["ir.config_parameter"].sudo().get_param("twinbi.cost_fixture.version"), manifest["fixture_version"])
check("package", subprocess.check_output(["dpkg-query", "-W", "-f=${Version}", "odoo"], text=True), manifest["package_version"])
attachments = env["ir.attachment"].sudo().search([("store_fname", "!=", False)])
missing_files = sum(not Path(item._full_path(item.store_fname)).is_file() for item in attachments)
check("shared ERP filestore", missing_files, 0)
policy = {"company": company.name, "currency": company.currency_id.name, "chart": company.chart_template,
          "cost_method": company.cost_method, "valuation": company.inventory_valuation,
          "inventory_period": company.inventory_period, "unit": "ea",
          "stock_account": company.account_stock_valuation_id.code, "expense_account": company.expense_account_id.code,
          "stock_journal": company.account_stock_journal_id.code}
check("company policy", policy, manifest["policy"])
check("completed-period lock", str(company.hard_lock_date), "2026-03-31" if march else "2026-02-28")
unit = env.ref("uom.product_uom_unit")
semantics, lineage, monthly = [], [], {}
keys = ["A-JAN", "B-JAN", "A-FEB-LOW", "A-FEB-HIGH", "B-FEB"]
if march:
    keys.append("A-MAR")
for key in keys:
    move = env["account.move"].search([("ref", "=", key), ("company_id", "=", company.id)])
    move.ensure_one()
    check(key + " posted", move.state, "posted")
    check(key + " currency", move.currency_id, company.currency_id)
    check(key + " invoice type", move.move_type, "out_invoice")
    check(key + " balanced", sum(move.line_ids.mapped("balance")), 0)
    line = move.invoice_line_ids.filtered(lambda line: line.display_type == "product")
    line.ensure_one()
    check(key + " unit", line.product_uom_id, unit)
    check(key + " product unit", line.product_id.uom_id, unit)
    check(key + " fifo", line.product_id.cost_method, "fifo")
    check(key + " valuation", line.product_id.valuation, "real_time")
    costs = move.line_ids.filtered(lambda cost: cost.display_type == "cogs" and cost.account_id == company.expense_account_id)
    costs.ensure_one()
    check(key + " origin", costs.cogs_origin_id, line)
    row = {"key": key, "product": line.product_id.default_code, "accounting_date": str(move.date),
           "invoice_date": str(move.invoice_date), "quantity": number(line.quantity),
           "revenue": number(-line.balance), "cost": number(costs.balance), "unit": "ea"}
    po = env["purchase.order"].search([("partner_ref", "=", key), ("company_id", "=", company.id)])
    so = line.sale_line_ids.order_id
    po.ensure_one()
    so.ensure_one()
    check(key + " received", sum(po.order_line.mapped("qty_received")), line.quantity)
    check(key + " billed", sum(po.order_line.mapped("qty_invoiced")), line.quantity)
    check(key + " bill posted", po.invoice_ids.state, "posted")
    check(key + " bill balanced", sum(po.invoice_ids.line_ids.mapped("balance")), 0)
    check(key + " delivered", sum(so.order_line.mapped("qty_delivered")), line.quantity)
    check(key + " invoiced", sum(so.order_line.mapped("qty_invoiced")), line.quantity)
    for picking in po.picking_ids | so.picking_ids:
        check(key + " done", picking.state, "done")
        check(key + " picking day", str(picking.date_done.date()), row["accounting_date"])
        for stock in picking.move_ids:
            check(key + " stock day", str(stock.date.date()), row["accounting_date"])
    row["receipt_date"] = str(po.picking_ids.date_done)
    row["delivery_date"] = str(so.picking_ids.date_done)
    row["purchase_quantity"] = number(sum(po.order_line.mapped("product_qty")))
    row["purchase_amount"] = number(po.invoice_ids.amount_untaxed)
    semantics.append(row)
    lineage.append({"key": key, "invoice_id": move.id, "invoice_name": move.name,
                    "invoice_line_id": line.id, "cogs_line_id": costs.id, "product_id": line.product_id.id,
                    "company_id": company.id, "uom_id": unit.id, "purchase_order_id": po.id,
                    "bill_id": po.invoice_ids.id, "sale_order_id": so.id,
                    "receipt_ids": po.picking_ids.ids, "delivery_ids": so.picking_ids.ids,
                    "stock_move_ids": (po.picking_ids | so.picking_ids).move_ids.ids})
    month_key = row["product"] + "/" + row["accounting_date"][:7]
    aggregate = monthly.setdefault(month_key, {"quantity": Decimal(0), "revenue": Decimal(0), "cost": Decimal(0)})
    for column in aggregate:
        aggregate[column] += Decimal(row[column])
for key, row in monthly.items():
    row["unit_cost"] = row["cost"] / row["quantity"]
    row["gross_profit"] = row["revenue"] - row["cost"]
    check(key, row, {name: Decimal(value) for name, value in expected[key].items()})
check("monthly keys", sorted(monthly), sorted(expected))
for day in (["2026-01-31", "2026-02-28", "2026-03-31"] if march else ["2026-01-31", "2026-02-28"]):
    check(day + " physical stock", sum(company.stock_value(at_date=day).values()), 0)
    check(day + " accounting stock", sum(company.stock_accounting_value(at_date=day).values()), 0)
    check(day + " no unfinished posted-period invoice", env["account.move"].search_count([
        ("company_id", "=", company.id), ("date", "<=", day), ("state", "!=", "posted")]), 0)

negative = {}
for key, state in (("NEG-DRAFT", "draft"), ("NEG-CANCEL", "cancel")):
    move = env["account.move"].search([("ref", "=", key)])
    check(key, move.state, state)
    check(key + " no COGS", len(move.line_ids.filtered(lambda line: line.display_type == "cogs")), 0)
    negative[key] = {"state": move.state, "date": str(move.date), "invoice_id": move.id}
unbilled = env["purchase.order"].search([("partner_ref", "=", "NEG-UNBILLED")])
check("unbilled receipt", unbilled.picking_ids.state, "done")
check("unbilled no bill", len(unbilled.invoice_ids), 0)
check("future period is unclosed", str(company.hard_lock_date) < "2026-04-01", True)
check("unbilled sale is posted", env["account.move"].search([("ref", "=", "NEG-UNBILLED")]).state, "posted")
negative["NEG-UNBILLED"] = {"bill_count": 0, "received": unbilled.order_line.qty_received,
    "posted_customer_invoice": "posted", "period": "unclosed", "interpretation": "needs_data"}
unit_move = env["account.move"].search([("ref", "=", "NEG-UNIT")])
check("different unit exists", unit_move.invoice_line_ids.product_uom_id != unit, True)
negative["NEG-UNIT"] = {"unit": unit_move.invoice_line_ids.product_uom_id.name}
dup = env["account.move"].search([("ref", "=", "NEG-DUPLICATE")])
costs = dup.line_ids.filtered(lambda line: line.display_type == "cogs" and line.account_id == company.expense_account_id)
check("duplicate product lines", len(dup.invoice_line_ids), 2)
check("distinct origins", sorted(costs.cogs_origin_id.ids), sorted(dup.invoice_line_ids.ids))
check("correct COGS", sum(costs.mapped("balance")), 200)
naive = sum(cost.balance for line in dup.invoice_line_ids for cost in costs if cost.product_id == line.product_id)
check("naive product join wrong", naive, 400)
negative["NEG-DUPLICATE"] = {"correct_cost": 200, "naive_product_join": naive}
other = env["account.move"].sudo().search([("ref", "=", "NEG-COMPANY")])
check("other company", other.company_id != company, True)
negative["NEG-COMPANY"] = {"company_id": other.company_id.id, "invoice_id": other.id, "revenue": other.amount_untaxed}

modules = [[m.name, m.installed_version] for m in env["ir.module.module"].search([("state", "=", "installed")], order="name")]
tables = ["account_move", "account_move_line", "product_product", "product_template", "product_category",
          "res_company", "stock_move", "stock_move_line", "stock_picking", "purchase_order_line", "sale_order_line"]
env.cr.execute("""SELECT table_name, column_name, data_type, udt_name, is_nullable
    FROM information_schema.columns WHERE table_schema='public' AND table_name=ANY(%s)
    ORDER BY table_name, ordinal_position""", [tables])
schema = env.cr.fetchall()
baseline = [row for row in semantics if row["key"] != "A-MAR"]
signature = {"module_sha256": hashlib.sha256(json.dumps(modules, separators=(",", ":")).encode()).hexdigest(),
             "schema_sha256": hashlib.sha256(json.dumps(schema, separators=(",", ":")).encode()).hexdigest(),
             "module_count": len(modules), "schema_columns": len(schema),
             "semantic_sha256": digest(sorted(baseline, key=lambda row: row["key"])), "semantic_rows": len(baseline)}
print("E1_SIGNATURE: " + json.dumps(signature, sort_keys=True))
print("E1_MODULES: " + json.dumps(modules, sort_keys=True))
print("E1_SEMANTIC: " + json.dumps(semantics, ensure_ascii=False, sort_keys=True))
print("E1_LINEAGE: " + json.dumps(lineage, sort_keys=True))
print("E1_NEGATIVE: " + json.dumps(negative, sort_keys=True))
print("E1_MONTHLY: " + json.dumps({key: {name: str(value) for name, value in row.items()} for key, row in monthly.items()}, sort_keys=True))
for key, value in signature.items():
    check(key, value, manifest[key])
print("E1_RESULT: PASS")
