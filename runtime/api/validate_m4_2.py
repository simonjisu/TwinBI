from decimal import Decimal
from uuid import uuid4

import psycopg

from validate_m2_2 import PASSWORD, client, request, require


SCHEMA_HASH = "sha256:1728030bb0314a2895558dddc747850f71cfe7a32e36ab5926d880a4bee473a2"
MODULE_HASH = "sha256:578e498e32c6471677c6e922f4a6e7755e21ff5d4cfd766f9873c9a0a96665c7"
VIEW = "twinbi_monthly_net_invoiced_revenue_v1"
EXPECTED = [
    ("2026-01-01", "TwinBI Korea", "KRW", "800.00", "1000.00", "-200.00", 2, 2),
    ("2026-02-01", "TwinBI Korea", "KRW", "500.00", "500.00", "0", 1, 1),
]


def source_body(name, database="twinbi_odoo19_community_sales_v1", **changes):
    body = {
        "name": name,
        "host": "odoo-db",
        "port": 5432,
        "database": database,
        "username": "odoo_analytics",
        "password": PASSWORD,
        "sslmode": "disable",
        "company_id": 1,
        "company_name": "TwinBI Korea",
        "scope_proof": "database_rls",
    }
    body.update(changes)
    return body


def source_hash():
    with psycopg.connect(
        host="odoo-db",
        dbname="twinbi_odoo19_community_sales_v1",
        user="odoo",
        password=PASSWORD,
    ) as connection:
        return connection.execute(
            """
            SELECT md5(string_agg(row_to_json(item)::text, '' ORDER BY id))
            FROM (
                SELECT id, move_id, company_id, currency_id, display_type, balance
                FROM account_move_line
                WHERE move_id IN (
                    SELECT id FROM account_move WHERE name LIKE 'TWINBI-%'
                )
            ) AS item
            """
        ).fetchone()[0]


def view_rows():
    with psycopg.connect(
        host="odoo-db",
        dbname="twinbi_odoo19_community_sales_v1",
        user="odoo_analytics",
        password=PASSWORD,
    ) as connection:
        rows = connection.execute(
            f"SELECT * FROM {VIEW} ORDER BY invoice_month"
        ).fetchall()
    return [
        tuple(str(value) if isinstance(value, Decimal) or index < 6 else value for index, value in enumerate(row))
        for row in rows
    ]


def assert_database_denies():
    with psycopg.connect(
        host="odoo-db",
        dbname="twinbi_odoo19_community_sales_v1",
        user="odoo_analytics",
        password=PASSWORD,
    ) as connection:
        try:
            connection.execute("UPDATE account_move SET state = 'draft'")
            raise RuntimeError("Odoo analytics role changed source data")
        except psycopg.errors.ReadOnlySqlTransaction:
            pass
    with psycopg.connect(
        host="odoo-db",
        dbname="twinbi_odoo19_community_sales_v1",
        user="odoo_analytics",
        password=PASSWORD,
    ) as connection:
        try:
            connection.execute("SELECT email FROM res_partner LIMIT 1")
            raise RuntimeError("Odoo analytics role exposed partner email")
        except psycopg.errors.InsufficientPrivilege:
            pass


def remove(opener, source_id):
    status, payload = request(
        opener,
        "DELETE",
        f"/api/workspaces/ws_alpha/sources/{source_id}",
    )
    require(status == 204 and payload is None, f"cleanup failed: {status} {payload}")


def main():
    alpha = client("user_alpha", "ws_alpha")
    beta = client("user_beta", "ws_beta")
    before = source_hash()
    created_sources = []
    try:
        status, exact = request(
            alpha,
            "POST",
            "/api/workspaces/ws_alpha/sources/odoo19",
            source_body(f"Odoo M4.2 exact {uuid4().hex[:8]}"),
        )
        require(status == 201, f"exact Odoo source failed: {status} {exact}")
        created_sources.append(exact["source_id"])
        require(exact["kind"] == "odoo19" and exact["status"] == "ready", exact)
        require(PASSWORD not in str(exact), "Odoo password leaked")
        mapping = exact["mapping"]
        require(
            mapping["status"] == "validated"
            and mapping["reasons"] == []
            and mapping["schema_hash"] == SCHEMA_HASH
            and mapping["module_hash"] == MODULE_HASH
            and mapping["view_equivalent"] is True,
            f"mapping contract drifted: {mapping}",
        )
        require(
            mapping["visible_scope"]
            == {"companies": [1], "moves": [1], "lines": [1]},
            f"RLS scope drifted: {mapping['visible_scope']}",
        )
        dataset = exact["dataset"]
        require(
            dataset["table"] == VIEW
            and dataset["column_count"] == 8
            and dataset["estimated_rows"] == 2,
            f"validated dataset drifted: {dataset}",
        )

        dataset_path = f"/api/workspaces/ws_alpha/datasets/{dataset['dataset_id']}"
        status, probe = request(alpha, "GET", dataset_path + "/probe")
        require(
            status == 200
            and probe["row_count"] == 2
            and probe["principal"] == "odoo_analytics"
            and probe["evidence"]["row_set_equivalent"] is True,
            f"Superset/direct Odoo scope differs: {status} {probe}",
        )
        status, catalog = request(alpha, "GET", dataset_path + "/catalog")
        require(
            status == 200
            and [column["name"] for column in catalog["columns"]]
            == [
                "invoice_month",
                "company",
                "currency",
                "net_revenue",
                "invoice_revenue",
                "refund_revenue",
                "document_count",
                "product_line_count",
            ],
            f"Odoo catalog drifted: {status} {catalog}",
        )
        require(view_rows() == EXPECTED, f"Odoo aggregate oracle mismatch: {view_rows()}")

        status, hidden = request(beta, "GET", dataset_path + "/probe")
        require(status == 404, f"Odoo dataset crossed workspace: {status} {hidden}")

        status, mismatch = request(
            alpha,
            "POST",
            "/api/workspaces/ws_alpha/sources/odoo19",
            source_body(
                f"Odoo M4.2 mismatch {uuid4().hex[:8]}",
                database="twinbi_odoo19_mismatch",
            ),
        )
        require(status == 201, f"mismatch was not cataloged: {status} {mismatch}")
        created_sources.append(mismatch["source_id"])
        require(
            mismatch["status"] == "catalog_only"
            and mismatch["dataset"] is None
            and mismatch["mapping"]["status"] == "catalog_only"
            and "module_fingerprint_mismatch" in mismatch["mapping"]["reasons"]
            and "schema_fingerprint_mismatch" in mismatch["mapping"]["reasons"],
            f"mismatch activated: {mismatch}",
        )

        status, wrong_company = request(
            alpha,
            "POST",
            "/api/workspaces/ws_alpha/sources/odoo19",
            source_body(
                f"Odoo M4.2 wrong company {uuid4().hex[:8]}",
                company_id=2,
                company_name="TwinBI Excluded US",
            ),
        )
        require(status == 201, f"wrong company was not cataloged: {status}")
        created_sources.append(wrong_company["source_id"])
        require(
            wrong_company["dataset"] is None
            and "company_scope_mismatch" in wrong_company["mapping"]["reasons"],
            f"unapproved company activated: {wrong_company}",
        )

        status, invalid_scope = request(
            alpha,
            "POST",
            "/api/workspaces/ws_alpha/sources/odoo19",
            source_body("Odoo invalid scope", scope_proof="checkbox"),
        )
        require(status == 422, f"unverified scope proof accepted: {invalid_scope}")

        status, privileged = request(
            alpha,
            "POST",
            "/api/workspaces/ws_alpha/sources/odoo19",
            source_body("Odoo privileged", username="odoo"),
        )
        require(
            status == 422 and privileged == {"detail": "privileged_role"},
            f"privileged Odoo role accepted: {status} {privileged}",
        )
        assert_database_denies()
    finally:
        for source_id in reversed(created_sources):
            remove(alpha, source_id)

    require(source_hash() == before, "M4.2 changed Odoo source rows")
    status, listed = request(alpha, "GET", "/api/workspaces/ws_alpha/sources")
    require(status == 200 and listed == {"sources": []}, f"source cleanup failed: {listed}")
    print("M4.2 exact Odoo dataset, catalog-only mismatch, RLS, and oracle passed")


if __name__ == "__main__":
    main()
