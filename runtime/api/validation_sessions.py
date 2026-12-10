"""Internal fixture setup only. Never exposed through an HTTP route."""
from http.cookiejar import Cookie
import json
import secrets
from uuid import uuid4


def issue_beta():
    from app import connect, csrf_digest, sign_session
    session_id, csrf = uuid4(), secrets.token_urlsafe(32)
    with connect() as connection:
        connection.execute(
            "INSERT INTO browser_sessions (session_id, user_id, workspace_id, issuer, subject, csrf_digest) "
            "VALUES (%s, 'user_beta', 'ws_beta', 'twinbi-local', 'user_beta', %s)",
            (session_id, csrf_digest(csrf)),
        )
    return {"twinbi_session": sign_session(session_id), "twinbi_csrf": csrf}


def install_cookies(opener, values, domain):
    for handler in opener.handlers:
        jar = getattr(handler, "cookiejar", None)
        if jar is not None:
            for name, value in values.items():
                jar.set_cookie(Cookie(0, name, value, None, False, domain, False, False,
                                      "/", True, False, None, True, None, None, {}))


if __name__ == "__main__":
    print(json.dumps(issue_beta()))
