"""Disposable E2 public API/BI regression; never accepts a source endpoint."""
import json
import os
from decimal import Decimal
from uuid import uuid4
from urllib.parse import urlsplit

import psycopg

from app import connect
from odoo_cost_guard import MAPPING, VIEW
from scoped_query import load_dataset, superset_count
from superset_client import SupersetClient, SupersetError
from source_policy import SourceRejected
from validate_m2_2 import BASE_URL, client, request, require

DATABASE = "twinbi_odoo19_community_cost_v1"
READER_PASSWORD = os.environ["TWINBI_COST_READER_PASSWORD"]
PASSWORD = os.environ["TWINBI_COST_WRITER_PASSWORD"]  # Only this disposable validator process.


def owner():
    return psycopg.connect(host="odoo-cost-db",dbname=DATABASE,user="odoo",password=PASSWORD)


def body(**changes):
    value = {"name":"E2 validation " + uuid4().hex[:8],"host":"odoo-cost-db","port":5432,
        "database":DATABASE,"username":"odoo_cost_analytics","password":READER_PASSWORD,"sslmode":"disable",
        "company_id":1,"company_name":"한빛상품","scope_proof":"database_rls","mapping_id":MAPPING}
    value.update(changes)
    return value


def bi_denied(dataset):
    try:
        superset_count(dataset,"user_alpha")
    except (SupersetError,SourceRejected):
        return
    raise AssertionError("Live Superset force query accepted drift")


def browser_bi(opener):
    bi=SupersetClient(BASE_URL)
    bi.opener=opener
    bi.headers={"Host":urlsplit(os.environ["TWINBI_PUBLIC_ORIGIN"]).netloc}
    bi.csrf=bi._request("GET","/api/v1/security/csrf_token/",None,{200},"browser csrf",csrf=False)["result"]
    return bi


def samples(bi,dataset,status=200):
    return bi._request("POST",f'/datasource/samples?datasource_type=table&datasource_id={dataset["superset_dataset_id"]}&force=false&per_page=100&page=1',
                       {},{status},"browser samples")


def check_browser_roles():
    with psycopg.connect(host="app-db",dbname="twinbi_superset",user="twinbi",password=os.environ["DB_PASSWORD"]) as db:
        rows=db.execute("""SELECT r.name,p.name,v.name FROM ab_role r
            JOIN ab_permission_view_role pr ON pr.role_id=r.id
            JOIN ab_permission_view pv ON pv.id=pr.permission_view_id
            JOIN ab_permission p ON p.id=pv.permission_id
            JOIN ab_view_menu v ON v.id=pv.view_menu_id
            WHERE r.name IN ('Gamma','TwinBIAlphaAnalyst','TwinBIUnassigned','TwinBIControl','Public')""").fetchall()
    permissions={name:{(p,v) for r,p,v in rows if r==name} for name in ('Gamma','TwinBIAlphaAnalyst','TwinBIUnassigned','TwinBIControl','Public')}
    sample=("can_samples","Datasource")
    require(sample not in permissions["Gamma"]|permissions["TwinBIControl"]|permissions["Public"],"samples permission expanded beyond local roles")
    for role in ("TwinBIAlphaAnalyst","TwinBIUnassigned"):
        granted=permissions[role]
        base={pair for pair in granted if pair[0]!="datasource_access"}
        require(base==permissions["Gamma"]|{sample},"local role gained unrelated permissions")
        require(not any(p in {"can_write","can_save","can_add","can_edit","can_delete"} and v in {"Database","Dataset","Datasource"}
                        or v=="SQLLab" and p!="can_export_streaming_csv" for p,v in granted),"source writer or SQLLab execution permission present")


def unrelated_view(alpha,path):
    database="twinbi_e2_unrelated_"+uuid4().hex[:8]
    source_id=None
    with owner() as writer:
        writer.autocommit=True
        writer.execute(f"CREATE DATABASE {database} OWNER odoo")
    try:
        with psycopg.connect(host="odoo-cost-db",dbname=database,user="odoo",password=PASSWORD) as writer:
            writer.execute(f"REVOKE TEMP ON DATABASE {database} FROM PUBLIC")
            writer.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
            writer.execute(f"CREATE VIEW {VIEW} WITH (security_invoker=true,security_barrier=true) AS SELECT 1 AS fake")
            writer.execute(f"GRANT SELECT ON {VIEW} TO odoo_cost_analytics")
        status,source=request(alpha,"POST",path+"/sources/odoo19",body(database=database))
        require(status==201,f"unrelated view: {status} {source}")
        source_id=source["source_id"]
        require(source["status"]=="catalog_only" and source["dataset"] is None,"same-name unrelated view activated")
    finally:
        if source_id:
            require(request(alpha,"DELETE",path+"/sources/"+source_id)[0]==204,"unrelated source cleanup")
        with owner() as writer:
            writer.autocommit=True
            writer.execute(f"DROP DATABASE {database} WITH (FORCE)")


def main():
    alpha,beta = client("user_alpha","ws_alpha"),client("user_beta","ws_beta")
    path="/api/workspaces/ws_alpha"
    existing=os.environ.get("TWINBI_E2_EXISTING_SOURCE")
    if existing:
        status,listed=request(alpha,"GET",path+"/sources")
        source=next(s for s in listed["sources"] if s["source_id"]==existing)
        require(source["name"].startswith("E2 validation ") and source["database"]==DATABASE,"not this validator's fixture source")
        status=201
    else:
        status,source=request(alpha,"POST",path+"/sources/odoo19",body())
    require(status==201,f"cost onboarding: {status} {source}")
    source_id=source["source_id"]
    keep_source=False
    if os.environ.get("TWINBI_E2_CLEANUP_ONLY")=="1":
        require(request(alpha,"DELETE",path+"/sources/"+source_id)[0]==204,"E2 cleanup failed")
        return
    try:
        require(source["status"]=="ready",f"cost onboarding: {source}")
        dataset_id=source["dataset"]["dataset_id"]
        dataset=load_dataset(connect,"ws_alpha",dataset_id)
        preview_path=path+f"/datasets/{dataset_id}/cost-preview"
        status,preview=request(alpha,"GET",preview_path)
        require(status==200,f"preview: {status} {preview}")
        expected=[("2026-01-01","A",100,18000,10000,8000),
                  ("2026-01-01","B",50,15000,10000,5000),
                  ("2026-02-01","A",80,16000,9600,6400),
                  ("2026-02-01","B",70,21000,14700,6300)]
        if preview["closed_through"]=="2026-03-31":
            expected.append(("2026-03-01","A",10,2000,1000,1000))
        if existing:
            require(preview["closed_through"]=="2026-03-31","same source did not refresh March")
        actual=[(r["invoice_month"],r["product"],*(Decimal(r[n]) for n in ("quantity","revenue","cogs","gross_profit"))) for r in preview["rows"]]
        require(actual==expected,f"independent monthly oracle: {actual}")
        require(preview["evidence"]["row_set_equivalent"] is True,"BI equivalence absent")
        check_browser_roles()
        alpha_bi,beta_bi=browser_bi(alpha),browser_bi(beta)
        sample_rows=samples(alpha_bi,dataset)["result"]["data"]
        require(len(sample_rows)==(6 if len(expected)==5 else 5),"browser samples missing invoice lines")
        samples(beta_bi,dataset,403)
        if existing:
            print("E2 same source ERP refresh/restart preserved January-February and read March")
            keep_source=True
            return
        require(READER_PASSWORD not in json.dumps([source,preview]),"reader credential leaked")
        require(request(beta,"GET",preview_path)[0]==404,"cross-workspace cost preview")
        require(request(alpha,"POST",path+"/sources/odoo19",body(username="odoo",password=PASSWORD))[0]==422,"owner accepted")
        require("ODOO_COST_DB_PASSWORD" not in os.environ,"ERP writer secret injected into API service")
        try:
            leaked=psycopg.connect(host="odoo-cost-db",dbname=DATABASE,user="odoo",password=os.environ["DB_PASSWORD"])
        except psycopg.OperationalError:
            pass
        else:
            leaked.close()
            raise AssertionError("App DB credential also controls the ERP")
        unrelated_view(alpha,path)
        with connect() as busy:
            busy.execute("SELECT pg_advisory_lock(hashtextextended(%s,0))",(str(dataset["source_id"]),))
            try:
                require(request(alpha,"GET",preview_path)[0]==409,"source concurrency gate absent")
            finally:
                busy.execute("SELECT pg_advisory_unlock(hashtextextended(%s,0))",(str(dataset["source_id"]),))
        with psycopg.connect(host="odoo-cost-db",dbname=DATABASE,user="odoo_cost_analytics",password=READER_PASSWORD) as reader:
            require(not reader.execute("SELECT default_code FROM product_product WHERE default_code='OTHER-A'").fetchall(),"other-company product exposed")
            require(reader.execute("SELECT DISTINCT company_id FROM account_move_line").fetchall()==[(1,)],"other-company invoice exposed")
            require(not reader.execute("SELECT r.invoice_line_id FROM sale_order_line_invoice_rel r LEFT JOIN account_move_line l ON l.id=r.invoice_line_id WHERE l.id IS NULL").fetchall(),"other-company relation exposed")
        with psycopg.connect(host="odoo-cost-db",dbname=DATABASE,user="odoo_cost_analytics",password=READER_PASSWORD) as reader:
            try:
                reader.execute("SET TRANSACTION READ WRITE")
                reader.execute("UPDATE account_move SET state='draft'")
                raise AssertionError("Reader wrote ERP data")
            except psycopg.errors.InsufficientPrivilege:
                pass
        with owner() as writer:
            lock=writer.execute("SELECT hard_lock_date FROM res_company WHERE id=1").fetchone()[0]
            version=writer.execute("SELECT latest_version FROM ir_module_module WHERE name='sale_stock'").fetchone()[0]
            bill=writer.execute("SELECT l.id,l.purchase_line_id FROM account_move_line l JOIN account_move m ON m.id=l.move_id WHERE m.company_id=1 AND m.move_type='in_invoice' AND l.display_type='product' ORDER BY l.id LIMIT 2").fetchall()
            cogs=writer.execute("SELECT id,cogs_origin_id FROM account_move_line WHERE company_id=1 AND display_type='cogs' AND account_id=187 ORDER BY id LIMIT 2").fetchall()
            view_definition=writer.execute("SELECT pg_get_viewdef(%s::regclass,true)",(VIEW,)).fetchone()[0]
        member_role="e2_owner_"+uuid4().hex[:8]
        # Deliberate fault injection only in the named synthetic DB. Restore each
        # original value even if the product incorrectly accepts the mutation.
        cases=[
            ("module","UPDATE ir_module_module SET latest_version='E2-drift' WHERE name='sale_stock'",(),"UPDATE ir_module_module SET latest_version=%s WHERE name='sale_stock'",(version,)),
            ("company_policy","UPDATE res_company SET cost_method='standard' WHERE id=1",(),"UPDATE res_company SET cost_method='fifo' WHERE id=1",()),
            ("partial_month","UPDATE res_company SET hard_lock_date='2026-03-15' WHERE id=1",(),"UPDATE res_company SET hard_lock_date=%s WHERE id=1",(lock,)),
            ("rls","ALTER TABLE account_move DISABLE ROW LEVEL SECURITY",(),"ALTER TABLE account_move ENABLE ROW LEVEL SECURITY",()),
            ("sensitive_grant","GRANT SELECT(email) ON res_partner TO odoo_cost_analytics",(),"REVOKE SELECT(email) ON res_partner FROM odoo_cost_analytics",()),
            ("column_writer","GRANT UPDATE(state) ON account_move TO odoo_cost_analytics",(),"REVOKE UPDATE(state) ON account_move FROM odoo_cost_analytics",()),
            ("owner_membership",f"CREATE ROLE {member_role} NOLOGIN; GRANT {member_role} TO odoo_cost_analytics; ALTER TABLE stock_move OWNER TO {member_role}",(),f"ALTER TABLE stock_move OWNER TO odoo; REVOKE {member_role} FROM odoo_cost_analytics; DROP ROLE {member_role}",()),
            ("unit","UPDATE uom_uom SET relative_factor=2 WHERE id=1",(),"UPDATE uom_uom SET relative_factor=1 WHERE id=1",()),
            ("unmatched_purchase","UPDATE account_move_line SET purchase_line_id=%s WHERE id=%s",(bill[1][1],bill[0][0]),"UPDATE account_move_line SET purchase_line_id=%s WHERE id=%s",(bill[0][1],bill[0][0])),
            ("missing_cogs","UPDATE account_move_line SET cogs_origin_id=NULL WHERE id=%s",(cogs[0][0],),"UPDATE account_move_line SET cogs_origin_id=%s WHERE id=%s",(cogs[0][1],cogs[0][0])),
            ("duplicate_cogs","UPDATE account_move_line SET cogs_origin_id=%s WHERE id=%s",(cogs[0][1],cogs[1][0]),"UPDATE account_move_line SET cogs_origin_id=%s WHERE id=%s",(cogs[1][1],cogs[1][0])),
            ("closed_draft","UPDATE account_move SET state='draft' WHERE id=2",(),"UPDATE account_move SET state='posted' WHERE id=2",()),
            ("closed_refund","UPDATE account_move SET move_type='out_refund' WHERE id=2",(),"UPDATE account_move SET move_type='out_invoice' WHERE id=2",()),
            ("view_definition",f"CREATE OR REPLACE VIEW {VIEW} WITH (security_invoker=true,security_barrier=true) AS SELECT * FROM ({view_definition.rstrip(';')}) q WHERE false",(),f"CREATE OR REPLACE VIEW {VIEW} WITH (security_invoker=true,security_barrier=true) AS {view_definition}",()),
        ]
        for label,mutation,args,restore,restore_args in cases:
            try:
                with owner() as writer:
                    writer.execute(mutation,args)
                status,rejected=request(alpha,"GET",preview_path)
                require(status==422,f"live API accepted {label}: {status} {rejected}")
                bi_denied(dataset)
                if label=="company_policy":
                    try:
                        samples(alpha_bi,dataset)
                    except SupersetError as error:
                        require(error.status>=400,"samples did not reject policy drift")
                    else:
                        raise AssertionError("Browser samples accepted cost policy drift")
                if label in {"column_writer","owner_membership"}:
                    require(request(alpha,"POST",path+"/sources/odoo19",body())[0]==422,"writer onboarding was not rejected")
            finally:
                with owner() as writer:
                    writer.execute(restore,restore_args)
            require(request(alpha,"GET",preview_path)[0]==200,f"{label} recovery failed")
            if label=="company_policy":
                require(samples(alpha_bi,dataset)["result"]["data"]==sample_rows,"browser samples did not recover")
            print("E2 live API/BI drift rejected and recovered: "+label)
        print("E2 browser Samples: alpha 200, beta 403, exact role delta, source writer/SQLLab execution denied, policy drift rejected and recovered")
        print("E2_RESULT: PASS "+json.dumps({"closed_through":preview["closed_through"],"rows":len(expected),"read_only":True,"api_bi_equal":True}))
        keep_source=True
    finally:
        if keep_source and os.environ.get("TWINBI_E2_HOLD_SOURCE")=="1":
            print("E2_SOURCE_ID "+source_id)
        else:
            require(request(alpha,"DELETE",path+"/sources/"+source_id)[0]==204,"E2 source cleanup failed")


if __name__=="__main__":
    main()
