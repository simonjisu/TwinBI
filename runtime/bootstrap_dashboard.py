import hashlib
import json
import os
import secrets
from pathlib import Path
from uuid import UUID

import psycopg2
from sqlalchemy import text


ASSETS = Path("/app/pythonpath/superset-assets")
DATABASE_UUID = UUID("2d713078-7c64-4c20-bc35-544b73af424f")
DATASET_UUID = UUID("982d8f00-acde-4bd1-9463-50e1d09ecbcb")
REGION_CHART_UUID = UUID("a9b4aee2-192d-4186-b909-0f0e80442f2f")
CATEGORY_CHART_UUID = UUID("d9503927-6439-4bfb-89c9-9c9a52cc0c66")
DASHBOARD_UUID = UUID("a7489439-15c0-47bd-9608-12cb31b13679")
LEGACY_ISSUER_ROLE = "TwinBIGuestTokenIssuer"
LEGACY_ISSUER_USERNAME = "twinbi_guest_token"
CONTROL_ROLE = "TwinBIControl"
CONTROL_USERNAME = "twinbi_control"
ANALYST_ROLE = "TwinBIAlphaAnalyst"
DENIED_ROLE = "TwinBIUnassigned"
QUERY_USERS = {
    "twinbi_ws_alpha_query": ANALYST_ROLE,
    "twinbi_ws_beta_query": DENIED_ROLE,
}
CONTROL_PERMISSIONS = {
    ("can_read", "Database"),
    ("can_write", "Database"),
    ("can_read", "Dataset"),
    ("can_write", "Dataset"),
    ("can_read", "SecurityRestApi"),
    ("can_list_roles", "RoleRestAPI"),
    ("can_get", "Role"),
    ("can_list_role_permissions", "Role"),
    ("can_add_role_permissions", "Role"),
    ("can_get", "PermissionViewMenu"),
}

EXPECTED_FIXTURE = {
    "schema_hash": "sha256:e66112a3f0b47952d7471f4f5dbec3ba246987302ea7748ae737a99a7e9d7269",
    "content_hash": "sha256:883bf5516ef17f47e3066a68bc679d5a1d6e4f5992d10991fb950131987762c2",
    "row_count": 12,
}
EXPECTED_COLUMNS = {
    "sale_id",
    "sale_date",
    "company",
    "currency",
    "region",
    "category",
    "product",
    "quantity",
    "revenue",
    "cost",
}
EXPECTED_METRICS = {
    "count": "COUNT(*)",
    "sum_revenue": "SUM(revenue)",
    "sum_cost": "SUM(cost)",
    "gross_margin": "SUM(revenue) - SUM(cost)",
}


def local_username(subject):
    return {"fixture-alpha": "twinbi_local_alpha", "fixture-beta": "twinbi_local_beta"}[subject]

SCHEMA_SQL = """
WITH target AS (
    SELECT class.oid, namespace.nspname, class.relname, class.relkind
    FROM pg_catalog.pg_class AS class
    JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid = class.relnamespace
    WHERE namespace.nspname = 'public' AND class.relname = 'sales_facts'
), schema_lines AS (
    SELECT
        0 AS sort_key,
        concat_ws('|', 'table', nspname, relname, CASE relkind WHEN 'r' THEN 'ordinary' ELSE relkind::text END) AS line
    FROM target
    UNION ALL
    SELECT
        attribute.attnum AS sort_key,
        concat_ws(
            '|',
            'column',
            attribute.attnum::text,
            attribute.attname,
            pg_catalog.format_type(attribute.atttypid, attribute.atttypmod),
            CASE WHEN attribute.attnotnull THEN 'not null' ELSE 'nullable' END,
            CASE WHEN EXISTS (
                SELECT 1
                FROM pg_catalog.pg_index AS primary_index
                WHERE primary_index.indrelid = target.oid
                  AND primary_index.indisprimary
                  AND attribute.attnum = ANY(primary_index.indkey)
            ) THEN 'primary key' ELSE 'none' END
        ) AS line
    FROM target
    JOIN pg_catalog.pg_attribute AS attribute ON attribute.attrelid = target.oid
    WHERE attribute.attnum > 0 AND NOT attribute.attisdropped
)
SELECT line FROM schema_lines ORDER BY sort_key
"""

CONTENT_SQL = """
SELECT row_to_json(canonical_row)::text
FROM (
    SELECT
        category,
        company,
        to_char(cost, 'FM9999999990.00') AS cost,
        currency,
        product,
        quantity,
        region,
        to_char(revenue, 'FM9999999990.00') AS revenue,
        to_char(sale_date, 'YYYY-MM-DD') AS sale_date,
        sale_id
    FROM public.sales_facts
) AS canonical_row
ORDER BY sale_id
"""


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def fixture_identity():
    with psycopg2.connect(
        host="fixture-db",
        dbname="mini_erp_v1",
        user="twinbi",
        password=os.environ["POSTGRES_PASSWORD"],
        connect_timeout=10,
    ) as connection:
        with connection.cursor() as cursor:
            cursor.execute(SCHEMA_SQL)
            schema = "".join(f"{row[0]}\n" for row in cursor.fetchall())
            cursor.execute(CONTENT_SQL)
            content = "".join(f"{row[0]}\n" for row in cursor.fetchall())
            cursor.execute("SELECT count(*) FROM public.sales_facts")
            row_count = cursor.fetchone()[0]

    observed = {
        "schema_hash": f"sha256:{hashlib.sha256(schema.encode()).hexdigest()}",
        "content_hash": f"sha256:{hashlib.sha256(content.encode()).hexdigest()}",
        "row_count": row_count,
    }
    require(observed == EXPECTED_FIXTURE, f"fixture identity mismatch: {observed}")
    return observed


def query_one(model, asset_uuid):
    from superset import db

    return db.session.query(model).filter_by(uuid=asset_uuid).one()


def bootstrap():
    fixture = fixture_identity()

    from superset import db, security_manager
    from superset.charts.schemas import ChartDataQueryContextSchema
    from superset.commands.chart.data.get_data_command import ChartDataCommand
    from superset.commands.dashboard.importers.dispatcher import (
        ImportDashboardsCommand,
    )
    from superset.connectors.sqla.models import SqlaTable
    from superset.models.core import Database
    from superset.models.dashboard import Dashboard
    from superset.models.slice import Slice
    from superset.utils.core import override_user

    admin = security_manager.find_user(username="twinbi_bootstrap")
    if admin is None:
        admin = security_manager.add_user(
            "twinbi_bootstrap",
            "TwinBI",
            "Bootstrap",
            "bootstrap@localhost.invalid",
            security_manager.find_role("Admin"),
            secrets.token_urlsafe(48),
        )
    require(admin is not False, "could not create the bootstrap user")
    require(
        any(role.name == "Admin" for role in admin.roles),
        "bootstrap user is not an Admin",
    )

    legacy_issuer = security_manager.find_user(username=LEGACY_ISSUER_USERNAME)
    if legacy_issuer is not None:
        legacy_issuer.active = False
        legacy_issuer.roles = []
    legacy_role = security_manager.find_role(LEGACY_ISSUER_ROLE)
    if legacy_role is not None:
        legacy_role.permissions = []
    db.session.commit()

    control_role = security_manager.find_role(CONTROL_ROLE)
    if control_role is None:
        control_role = security_manager.add_role(CONTROL_ROLE)
    require(control_role is not None, "could not create the control role")
    control_base = [
        security_manager.find_permission_view_menu(permission, view)
        for permission, view in sorted(CONTROL_PERMISSIONS)
    ]
    require(all(control_base), "control permissions are missing")
    control_resources = [
        item
        for item in control_role.permissions
        if item.permission.name == "database_access"
        and item.view_menu.name.startswith("[twinbi_")
    ]
    control_role.permissions = list(
        {item.id: item for item in [*control_base, *control_resources]}.values()
    )
    control = security_manager.find_user(username=CONTROL_USERNAME)
    if control is None:
        control = security_manager.add_user(
            CONTROL_USERNAME,
            "TwinBI",
            "Control Plane",
            "control@localhost.invalid",
            control_role,
            os.environ["SUPERSET_CONTROL_PASSWORD"],
        )
    require(control is not False, "could not create the control user")
    control.active = True
    control.roles = [control_role]
    db.session.commit()
    security_manager.reset_password(
        control.id,
        os.environ["SUPERSET_CONTROL_PASSWORD"],
    )
    require(
        CONTROL_PERMISSIONS.issubset({
            (permission.permission.name, permission.view_menu.name)
            for permission in control_role.permissions
        })
        and {role.name for role in control.roles} == {CONTROL_ROLE},
        "control role drifted",
    )

    contents = {
        path.relative_to(ASSETS).as_posix(): path.read_text()
        for path in ASSETS.rglob("*.yaml")
    }
    with override_user(admin):
        ImportDashboardsCommand(
            contents,
            overwrite=True,
            passwords={
                "databases/mini_erp_v1.yaml": os.environ["POSTGRES_PASSWORD"]
            },
        ).run()

    database = query_one(Database, DATABASE_UUID)
    dataset = query_one(SqlaTable, DATASET_UUID)
    region_chart = query_one(Slice, REGION_CHART_UUID)
    category_chart = query_one(Slice, CATEGORY_CHART_UUID)
    dashboard = query_one(Dashboard, DASHBOARD_UUID)

    require(
        db.session.query(Database).filter_by(database_name="mini_erp_v1").count()
        == 1,
        "database is duplicated",
    )
    require(
        db.session.query(SqlaTable)
        .filter_by(
            database_id=database.id, schema="public", table_name="sales_facts"
        )
        .count()
        == 1,
        "dataset is duplicated",
    )
    require(
        db.session.query(Slice).filter_by(slice_name="Revenue by region").count()
        == 1,
        "region chart is duplicated",
    )
    require(
        db.session.query(Slice)
        .filter_by(slice_name="Category revenue and margin")
        .count()
        == 1,
        "category chart is duplicated",
    )
    require(
        db.session.query(Dashboard).filter_by(slug="mini-erp-v1").count() == 1,
        "dashboard is duplicated",
    )

    require(
        (dataset.database_id, dataset.schema, dataset.table_name, dataset.main_dttm_col)
        == (database.id, "public", "sales_facts", "sale_date"),
        "dataset binding drifted",
    )
    require(
        {column.column_name for column in dataset.columns} == EXPECTED_COLUMNS,
        "dataset columns drifted",
    )
    require(
        {metric.metric_name: metric.expression for metric in dataset.metrics}
        == EXPECTED_METRICS,
        "dataset metrics drifted",
    )
    with database.get_sqla_engine() as engine:
        with engine.connect() as connection:
            require(
                connection.execute(
                    text("SELECT count(*) FROM public.sales_facts")
                ).scalar_one()
                == 12,
                "Superset database connection cannot read the fixture",
            )

    charts = [region_chart, category_chart]
    for chart, viz_type, columns, metrics, row_count in [
        (region_chart, "pie", ["region"], ["sum_revenue"], 5),
        (
            category_chart,
            "table",
            ["category"],
            ["sum_revenue", "sum_cost", "gross_margin"],
            3,
        ),
    ]:
        params = json.loads(chart.params)
        require(
            (chart.datasource_id, chart.datasource_type, chart.viz_type)
            == (dataset.id, "table", viz_type),
            f"{chart.slice_name} binding drifted",
        )
        require(
            params["datasource"] == f"{dataset.id}__table",
            f"{chart.slice_name} datasource parameter drifted",
        )
        query_context = json.loads(chart.query_context)
        require(
            query_context["datasource"] == {"id": dataset.id, "type": "table"}
            and query_context["queries"][0]["columns"] == columns
            and query_context["queries"][0]["metrics"] == metrics,
            f"{chart.slice_name} query context drifted",
        )
        with override_user(admin):
            result = ChartDataCommand(
                ChartDataQueryContextSchema().load(query_context)
            ).run()
        require(
            len(result["queries"][0]["data"]) == row_count,
            f"{chart.slice_name} returned unexpected data",
        )
    require(json.loads(region_chart.params)["groupby"] == ["region"], "region chart drifted")
    require(
        json.loads(category_chart.params)["metrics"]
        == ["sum_revenue", "sum_cost", "gross_margin"],
        "category chart drifted",
    )

    require(
        {chart.id for chart in dashboard.slices} == {chart.id for chart in charts},
        "dashboard charts drifted",
    )
    position = json.loads(dashboard.position_json)
    require(
        position["TABS-main"]["children"] == ["TAB-region", "TAB-category"],
        "dashboard tabs drifted",
    )
    require(
        position["CHART-region"]["meta"]["chartId"] == region_chart.id
        and position["CHART-region"]["meta"]["width"] == 6
        and position["CHART-category"]["meta"]["chartId"] == category_chart.id
        and position["CHART-category-context"]["meta"]["chartId"]
        == category_chart.id
        and position["CHART-category-context"]["meta"]["width"] == 6
        and position["ROW-region"]["children"]
        == ["CHART-region", "CHART-category-context"],
        "dashboard chart IDs drifted",
    )
    metadata = json.loads(dashboard.json_metadata)
    native_filters = metadata["native_filter_configuration"]
    native_filters[0]["chartsInScope"] = [region_chart.id, category_chart.id]
    native_filters[0]["tabsInScope"] = ["TAB-region", "TAB-category"]
    metadata["cross_filters_enabled"] = True
    metadata["global_chart_configuration"] = {
        "scope": {"rootPath": ["ROOT_ID"], "excluded": []},
        "chartsInScope": [region_chart.id, category_chart.id],
    }
    metadata["chart_configuration"] = {
        str(region_chart.id): {
            "id": region_chart.id,
            "crossFilters": {
                "scope": "global",
                "chartsInScope": [category_chart.id],
            },
        }
    }
    dashboard.json_metadata = json.dumps(metadata)
    require(
        len(native_filters) == 1
        and native_filters[0]["id"] == "NATIVE_FILTER-region"
        and native_filters[0]["targets"]
        == [{"column": {"name": "region"}, "datasetId": dataset.id}],
        "native filter drifted",
    )
    require(
        native_filters[0]["chartsInScope"]
        == [region_chart.id, category_chart.id]
        and native_filters[0]["tabsInScope"] == ["TAB-region", "TAB-category"],
        "native filter scope drifted",
    )
    require(
        metadata["cross_filters_enabled"]
        and metadata["chart_configuration"][str(region_chart.id)]
        ["crossFilters"]["chartsInScope"] == [category_chart.id],
        "region cross-filter drifted",
    )

    gamma = security_manager.find_role("Gamma")
    require(gamma is not None, "Superset Gamma role is missing")
    samples_permission = security_manager.find_permission_view_menu("can_samples", "Datasource")
    require(samples_permission is not None, "Superset samples permission is missing")
    public = security_manager.find_role("Public")
    require(public is not None, "Superset Public role is missing")
    public.permissions = []
    datasource_permission = security_manager.find_permission_view_menu(
        "datasource_access", dataset.perm
    )
    if datasource_permission is None:
        datasource_permission = security_manager.add_permission_view_menu(
            "datasource_access", dataset.perm
        )
    require(datasource_permission is not None, "dataset permission is missing")

    analyst_role = security_manager.find_role(ANALYST_ROLE)
    if analyst_role is None:
        analyst_role = security_manager.add_role(ANALYST_ROLE)
    denied_role = security_manager.find_role(DENIED_ROLE)
    if denied_role is None:
        denied_role = security_manager.add_role(DENIED_ROLE)
    require(analyst_role is not None and denied_role is not None, "fixture roles missing")
    alpha_resources = [
        item
        for item in analyst_role.permissions
        if item.permission.name == "datasource_access"
        and item.view_menu.name.startswith("[twinbi_ws_alpha_")
    ]
    beta_resources = [
        item
        for item in denied_role.permissions
        if item.permission.name == "datasource_access"
        and item.view_menu.name.startswith("[twinbi_ws_beta_")
    ]
    analyst_role.permissions = list({
        permission.id: permission
        for permission in [*gamma.permissions, samples_permission, datasource_permission, *alpha_resources]
    }.values())
    denied_role.permissions = list({
        permission.id: permission
        for permission in [*gamma.permissions, samples_permission, *beta_resources]
    }.values())

    for legacy_username in ("user_alpha", "user_beta"):
        legacy_user = security_manager.find_user(username=legacy_username)
        if legacy_user is not None:
            legacy_user.active = False
            legacy_user.roles = []

    local_users = (
        ("fixture-alpha", "Alpha", "Analyst", "twinbi-local-alpha@localhost.invalid", analyst_role),
        ("fixture-beta", "Beta", "Analyst", "twinbi-local-beta@localhost.invalid", denied_role),
    )
    for subject, first_name, last_name, email, role in local_users:
        username = local_username(subject)
        user = security_manager.find_user(username=username)
        if user is None:
            user = security_manager.add_user(
                username,
                first_name,
                last_name,
                email,
                role,
                secrets.token_urlsafe(48),
            )
        require(user is not False, f"could not create {username}")
        user.active = True
        user.roles = [role]
    for username, role_name in QUERY_USERS.items():
        role = security_manager.find_role(role_name)
        user = security_manager.find_user(username=username)
        if user is None:
            user = security_manager.add_user(
                username,
                "TwinBI",
                "Query Principal",
                f"{username}@localhost.invalid",
                role,
                os.environ["SUPERSET_QUERY_PASSWORD"],
            )
        require(user is not False, f"could not create {username}")
        user.active = True
        user.roles = [role]
    db.session.commit()
    for username in QUERY_USERS:
        security_manager.reset_password(
            security_manager.find_user(username=username).id,
            os.environ["SUPERSET_QUERY_PASSWORD"],
        )
    require(
        {
            role.name
            for role in security_manager.find_user(
                username=local_username("fixture-alpha")
            ).roles
        }
        == {ANALYST_ROLE}
        and {
            role.name
            for role in security_manager.find_user(
                username=local_username("fixture-beta")
            ).roles
        }
        == {DENIED_ROLE},
        "standalone user roles drifted",
    )

    with psycopg2.connect(
        host="app-db",
        dbname="twinbi_app",
        user="twinbi",
        password=os.environ["POSTGRES_PASSWORD"],
        connect_timeout=10,
    ) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO workspace_dashboards (
                    workspace_id, superset_dashboard_id,
                    region_chart_id, category_chart_id
                ) VALUES (%s, %s, %s, %s)
                ON CONFLICT (workspace_id, kind) DO UPDATE SET
                    superset_dashboard_id = EXCLUDED.superset_dashboard_id,
                    region_chart_id = EXCLUDED.region_chart_id,
                    category_chart_id = EXCLUDED.category_chart_id
                """,
                ("ws_alpha", dashboard.id, region_chart.id, category_chart.id),
            )
            cursor.execute(
                "SELECT superset_dashboard_id, region_chart_id, category_chart_id "
                "FROM workspace_dashboards WHERE workspace_id = %s AND kind = 'mini_erp'",
                ("ws_alpha",),
            )
            binding = cursor.fetchone()
    require(
        binding == (dashboard.id, region_chart.id, category_chart.id),
        "workspace dashboard binding drifted",
    )

    return {
        "fixture": {"version": "mini_erp_v1", **fixture},
        "superset": {
            "database": {"id": database.id, "uuid": str(database.uuid)},
            "dataset": {"id": dataset.id, "uuid": str(dataset.uuid)},
            "charts": [
                {"id": chart.id, "uuid": str(chart.uuid), "name": chart.slice_name}
                for chart in charts
            ],
            "dashboard": {
                "id": dashboard.id,
                "uuid": str(dashboard.uuid),
                "native_filter_id": native_filters[0]["id"],
                "selection_chart_id": region_chart.id,
                "tab_ids": position["TABS-main"]["children"],
            },
            "standalone_users": {
                local_username("fixture-alpha"): ANALYST_ROLE,
                local_username("fixture-beta"): DENIED_ROLE,
            },
        },
    }


if __name__ == "__main__":
    from superset.app import create_app

    app = create_app()
    with app.app_context():
        manifest = bootstrap()
    print("TWINBI_MANIFEST " + json.dumps(manifest, sort_keys=True, separators=(",", ":")))
