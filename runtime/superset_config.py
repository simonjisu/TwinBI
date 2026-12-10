import json
import hashlib
import hmac
import os
from urllib.parse import quote_plus
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

from flask import abort, g, redirect, request, session
from flask_login import login_user, logout_user
from flask_appbuilder.security.manager import AUTH_DB
from sqlalchemy import event
from sqlalchemy.engine import Engine

from source_policy import FIXTURE_HOSTS, SourceRejected, source_target
from odoo_cost_guard import APPLICATION as COST_APPLICATION, check_cost
from mini_erp_fixture import native_bi_binding
from psycopg2.extensions import connection as PostgresConnection, cursor as PostgresCursor


class CostCursor(PostgresCursor):
    def check(self):
        host,port,mode,target,ca_hash = self.connection.twinbi_source
        if source_target(host,port,mode) != (target,ca_hash):
            raise SourceRejected("source_policy_changed")
        with PostgresConnection.cursor(self.connection, cursor_factory=PostgresCursor) as guard:
            check_cost(guard)

    def execute(self, query, variables=None):
        self.check()
        return super().execute(query, variables)

    def executemany(self, query, variables):
        self.check()
        return super().executemany(query, variables)


class CostConnection(PostgresConnection):
    def cursor(self, *args, **kwargs):
        kwargs["cursor_factory"] = CostCursor
        return super().cursor(*args, **kwargs)


@event.listens_for(Engine, "do_connect")
def enforce_source_connection(dialect, record, args, params):
    if dialect.name != "postgresql":
        return
    # Only Superset's own exact metadata connection is outside source policy.
    if (
        not args and params.get("host") == "app-db"
        and str(params.get("port", 5432)) == "5432"
        and params.get("database") == "twinbi_superset"
        and params.get("user") == "twinbi"
    ):
        return
    if args:
        raise SourceRejected("host_not_allowed")
    host = params.get("host")
    port = int(params.get("port", 5432))
    mode = params.get("sslmode", "disable")
    target, ca_hash = source_target(host, port, mode)
    if params.get("hostaddr") != target["hostaddr"] and not (
        host in FIXTURE_HOSTS and "hostaddr" not in params
    ):
        raise SourceRejected("source_address_changed")
    params.update(target)
    record.info["twinbi_source"] = (host, port, mode, target, ca_hash)
    record.info["twinbi_cost"] = params.get("application_name") == COST_APPLICATION
    if record.info["twinbi_cost"]:
        # Superset chart queries also use engine.raw_connection(), bypassing
        # SQLAlchemy query events. Guard the DBAPI cursor itself for this mapping.
        params["connection_factory"] = CostConnection
        connection = dialect.dbapi.connect(*args, **params)
        connection.twinbi_source = record.info["twinbi_source"]
        return connection


@event.listens_for(Engine, "before_cursor_execute")
def recheck_source_connection(
    connection, cursor, statement, parameters, context, executemany,
):
    bound = connection.info.get("twinbi_source")
    if bound is not None:
        host, port, mode, target, ca_hash = bound
        if source_target(host, port, mode) != (target, ca_hash):
            raise SourceRejected("source_policy_changed")


def encrypted_connection_override(database):
    extra = database.get_encrypted_extra()
    return type(extra) is not dict or bool(extra)


def bi_session_endpoint():
    if os.environ.get("TWINBI_SOURCE_PROFILE") != "local-snapshot-v1":
        return "http://api:8000/internal/bi-session"
    if os.environ.get("TWINBI_API_INTERNAL_URL") != "http://127.0.0.1:65220":
        raise SourceRejected("bi_session_endpoint_invalid")
    return "http://127.0.0.1:65220/internal/bi-session"


def configure_local_session(app):
    from flask_appbuilder.api import expose, protect
    from superset.daos.dataset import DatasetDAO
    from superset.views.base_api import BaseSupersetApi
    from sqlalchemy.engine.url import make_url

    class EvidenceBindingApi(BaseSupersetApi):
        """Existing Dataset read/access policy, internal metadata only."""
        route_base = "/internal/evidence-binding"
        resource_name = "twinbi_evidence_binding"
        class_permission_name = "Dataset"
        method_permission_name = {"get": "read"}
        include_route_methods = {"get"}
        allow_browser_login = False

        @expose("/<int:dataset_id>", methods=("GET",))
        @protect()
        def get(self, dataset_id):
            # DatasetDAO applies the same DatasourceFilter as DatasetRestApi.
            table = DatasetDAO.find_by_id(dataset_id)
            if table is None:
                return self.response_404()
            applied_rls = app.appbuilder.sm.get_rls_sorted(table)
            if any("{{" in rule.clause or "{%" in rule.clause for rule in applied_rls):
                return self.response_422(message="dynamic RLS unsupported for analytical evidence")
            access = {
                "principal": g.user.get_id(),
                "roles": sorted(role.id for role in app.appbuilder.sm.get_user_roles(g.user)),
                "rls": [[rule.id, rule.group_key, rule.clause] for rule in applied_rls],
            }
            access_fingerprint = hmac.new(
                app.config["SECRET_KEY"].encode(),
                json.dumps(access, sort_keys=True, separators=(",", ":")).encode(),
                hashlib.sha256,
            ).hexdigest()
            database = table.database
            address = make_url(database.sqlalchemy_uri)
            extra = json.loads(database.extra or "{}")
            connection_args = extra.get("engine_params", {}).get("connect_args", {})
            encrypted_override = encrypted_connection_override(database)
            identity_fields = {"host", "port", "database", "dbname", "user", "username", "password", "dsn", "service"}
            return self.response(200, result={
                "database_uuid": str(database.uuid), "dataset_uuid": str(table.uuid),
                "host": address.host, "port": address.port or 5432,
                "database": address.database, "username": address.username,
                "schema": table.schema, "table": table.table_name,
                "custom_connection": bool(address.query or extra.get("engine_params")
                    or encrypted_override or database.impersonate_user),
                "identity_override": bool(identity_fields.intersection(connection_args)
                    or identity_fields.intersection(address.query) or encrypted_override
                    or database.impersonate_user),
                **({"native_mini_fixture_binding": True} if native_bi_binding(address,
                    database.uuid, table.uuid, extra, encrypted_override,
                    database.impersonate_user) else {}),
                "access_fingerprint": access_fingerprint,
            })

    app.appbuilder.add_api(EvidenceBindingApi)
    session_endpoint = bi_session_endpoint()

    @app.before_request
    def bind_local_browser():
        cookie = request.cookies.get("twinbi_session")
        if not cookie:
            # Internal control/query Bearer clients retain standard API authentication.
            return None
        try:
            check = Request(
                session_endpoint,
                headers={"Cookie": "twinbi_session=" + cookie},
            )
            with urlopen(check, timeout=5) as response:
                identity = json.load(response)
        except (HTTPError, URLError, ValueError, TimeoutError):
            abort(401)
        user = app.appbuilder.sm.find_user(username=identity["username"])
        if user is None or not user.active:
            abort(403)
        expected_role = {
            "twinbi_local_alpha": "TwinBIAlphaAnalyst",
            "twinbi_local_beta": "TwinBIUnassigned",
        }
        if {role.name for role in user.roles} != {expected_role.get(user.username)}:
            abort(403)
        if (
            session.get("twinbi_session_id") != identity["session_id"]
            or g.user.get_id() != str(user.id)
        ):
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                abort(401)
            logout_user()
            session.clear()
            login_user(user, remember=False)
            g.user = user
            session["twinbi_session_id"] = identity["session_id"]
        if request.path in {"/login/", "/logout/"}:
            return redirect("/chat/")
        return None


SECRET_KEY = os.environ["SUPERSET_SECRET_KEY"]
AUTH_TYPE = AUTH_DB
AUTH_USER_REGISTRATION = False
FLASK_APP_MUTATOR = configure_local_session
ENABLE_PROXY_FIX = True
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SECURE = False
WTF_CSRF_ENABLED = True
SQLALCHEMY_DATABASE_URI = (
    "postgresql+psycopg2://twinbi:"
    f"{quote_plus(os.environ['POSTGRES_PASSWORD'])}@app-db:5432/twinbi_superset"
)
