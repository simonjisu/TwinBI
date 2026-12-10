import json
import os
from http.cookiejar import CookieJar
from urllib.error import HTTPError
from urllib.parse import urlsplit
from validation_sessions import issue_beta, install_cookies
from urllib.request import HTTPRedirectHandler, HTTPCookieProcessor, Request, build_opener


BASE_URL = "http://gateway:8080"
PASSWORD = os.environ["DB_PASSWORD"]


class RuntimeRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, url):
        parsed = urlsplit(url)
        if parsed.path in {"/chat/", "/sources/"}:
            url = BASE_URL + "/api/session"
        elif parsed.hostname == "localhost":
            url = BASE_URL + parsed.path
            if parsed.query:
                url += "?" + parsed.query
        return super().redirect_request(
            request, file_pointer, code, message, headers, url
        )


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def request(opener, method, path, body=None):
    raw = None if body is None else json.dumps(body).encode()
    headers = {"Accept": "application/json", "Host": urlsplit(os.environ["TWINBI_PUBLIC_ORIGIN"]).netloc}
    if raw is not None:
        headers["Content-Type"] = "application/json"
    csrf = getattr(opener, "twinbi_csrf", None)
    if csrf and method not in {"GET", "HEAD", "OPTIONS"}:
        headers["X-TwinBI-CSRF"] = csrf
    call = Request(BASE_URL + path, data=raw, headers=headers, method=method)
    try:
        with opener.open(call, timeout=30) as response:
            status, content = response.status, response.read()
    except HTTPError as error:
        status, content = error.code, error.read()
    return status, json.loads(content) if content else None


def client(user_id, workspace_id):
    opener = build_opener(HTTPCookieProcessor(CookieJar()), RuntimeRedirect())
    if user_id == "user_beta":
        install_cookies(opener, issue_beta(), "gateway.local")
    status, payload = request(opener, "GET", "/api/session")
    require(status == 200, f"session failed: {status} {payload}")
    require(payload["workspace_id"] == workspace_id, "local workspace mapping drifted")
    opener.twinbi_csrf = payload["csrf_token"]
    return opener


def source_body(name, username="source_safe", table="sales_facts", **changes):
    body = {
        "name": name,
        "host": "fixture-db",
        "port": 5432,
        "database": "mini_erp_v1",
        "username": username,
        "password": PASSWORD,
        "schema_name": "public",
        "table_name": table,
        "sslmode": "disable",
    }
    body.update(changes)
    return body


def assert_rejected(opener, name, reason, **changes):
    status, payload = request(
        opener,
        "POST",
        "/api/workspaces/ws_alpha/sources/postgresql",
        source_body(name, **changes),
    )
    require(status == 422, f"{name}: expected 422, got {status} {payload}")
    require(payload == {"detail": reason}, f"{name}: wrong reason {payload}")


def main():
    alpha = client("user_alpha", "ws_alpha")
    beta = client("user_beta", "ws_beta")
    body = source_body("Fixture sales")

    status, created = request(
        alpha,
        "POST",
        "/api/workspaces/ws_alpha/sources/postgresql",
        body,
    )
    require(status == 201, f"safe source rejected: {status} {created}")
    encoded = json.dumps(created)
    require(PASSWORD not in encoded, "source password leaked in create response")
    require(
        not any(key in encoded for key in ("encrypted_password", "sqlalchemy_uri")),
        "source secret material leaked in create response",
    )
    require(created["kind"] == "postgresql", "wrong source kind")
    require(created["status"] == "ready", "source not ready")
    require(created["username"] == "source_safe", "wrong query principal")
    require(created["dataset"]["table"] == "sales_facts", "wrong dataset")
    source_id = created["source_id"]

    status, listed = request(alpha, "GET", "/api/workspaces/ws_alpha/sources")
    require(status == 200 and len(listed["sources"]) == 1, "source list drifted")
    require(PASSWORD not in json.dumps(listed), "source password leaked in list")

    status, rotated = request(
        alpha,
        "PUT",
        f"/api/workspaces/ws_alpha/sources/{source_id}",
        {**body, "name": "Fixture sales rotated"},
    )
    require(status == 200, f"credential rotation failed: {status} {rotated}")
    require(rotated["name"] == "Fixture sales rotated", "rotation did not persist")

    status, hidden = request(beta, "GET", "/api/workspaces/ws_alpha/sources")
    require(status == 404, f"cross-workspace list exposed: {status} {hidden}")

    assert_rejected(
        alpha, "Unsafe superuser", "privileged_role", username="source_unsafe_super"
    )
    assert_rejected(
        alpha,
        "Unsafe writer",
        "table_write_capability",
        username="source_unsafe_writer",
    )
    assert_rejected(
        alpha,
        "Unsafe inherited writer",
        "table_write_capability",
        username="source_unsafe_inherited",
    )
    assert_rejected(
        alpha,
        "Unsafe schema creator",
        "schema_write_capability",
        username="source_unsafe_creator",
    )
    assert_rejected(
        alpha,
        "Unsafe owner",
        "relation_owned",
        username="source_unsafe_owner",
        table="unsafe_owned",
    )
    assert_rejected(
        alpha, "Unsafe view", "relation_kind_not_allowed", table="sales_view"
    )
    assert_rejected(
        alpha, "Unsafe host", "host_not_allowed", host="127.0.0.1"
    )

    invalid = {**source_body("Unknown field"), "allow_dml": True}
    status, payload = request(
        alpha,
        "POST",
        "/api/workspaces/ws_alpha/sources/postgresql",
        invalid,
    )
    require(status == 422, f"unknown field accepted: {status} {payload}")

    status, payload = request(
        alpha,
        "DELETE",
        f"/api/workspaces/ws_alpha/sources/{source_id}",
    )
    require(status == 204 and payload is None, f"delete failed: {status} {payload}")
    status, listed = request(alpha, "GET", "/api/workspaces/ws_alpha/sources")
    require(status == 200 and listed == {"sources": []}, "source cleanup failed")
    print("M2.2 PostgreSQL onboarding and negative permission matrix passed")


if __name__ == "__main__":
    main()
