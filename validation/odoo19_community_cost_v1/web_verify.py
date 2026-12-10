"""Verify authenticated Odoo web form RPC through a fresh browser-like session."""
import http.cookiejar
import http.client
import base64
import hashlib
import json
import secrets
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


base_url, password_file = sys.argv[1:]
if not base_url.startswith("http://127.0.0.1:"):
    raise RuntimeError("Refusing a non-loopback ERP URL")
cookies = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookies))
for attempt in range(60):
    try:
        with opener.open(base_url + "/web/login", timeout=3) as response:
            if response.status == 200:
                break
    except (urllib.error.URLError, TimeoutError):
        time.sleep(1)
else:
    raise RuntimeError("ERP HTTP did not become ready")
try:
    opener.open(base_url + "/web/database/manager", timeout=3)
except urllib.error.HTTPError as exc:
    if exc.code != 403:
        raise
else:
    raise AssertionError("ERP database manager should not be exposed")


def rpc(path, params):
    request = urllib.request.Request(base_url + path, data=json.dumps({"jsonrpc": "2.0", "method": "call", "params": params, "id": 1}).encode(),
                                     headers={"Content-Type": "application/json"})
    with opener.open(request, timeout=15) as response:
        payload = json.load(response)
    if "error" in payload:
        raise RuntimeError("ERP web RPC failed: " + payload["error"].get("message", "unknown error"))
    return payload["result"]


try:
    default_session = rpc("/web/session/authenticate", {"db": "twinbi_odoo19_community_cost_v1", "login": "admin", "password": "admin"})
except RuntimeError:
    pass
else:
    if default_session.get("uid"):
        raise AssertionError("Default ERP admin credential still works")
session = rpc("/web/session/authenticate", {"db": "twinbi_odoo19_community_cost_v1", "login": "twinbi_sandbox_admin", "password": Path(password_file).read_text().strip()})
if not session.get("uid"):
    raise AssertionError("Missing authenticated ERP user")
ids = rpc("/web/dataset/call_kw/account.move/search", {"model": "account.move", "method": "search", "args": [[["ref", "=", "A-FEB-HIGH"]]], "kwargs": {}})
rows = rpc("/web/dataset/call_kw/account.move/web_read", {"model": "account.move", "method": "web_read", "args": [ids], "kwargs": {"specification": {"name": {}, "ref": {}, "state": {}, "date": {}, "amount_untaxed": {}, "invoice_line_ids": {"fields": {"quantity": {}, "price_subtotal": {}}}}}})
if len(rows) != 1 or rows[0]["state"] != "posted" or rows[0]["date"] != "2026-02-10" or rows[0]["amount_untaxed"] != 12000:
    raise AssertionError("Web form did not match the committed invoice")
if rows[0]["invoice_line_ids"][0]["quantity"] != 60:
    raise AssertionError("Web form quantity did not match")
with opener.open(base_url + "/web", timeout=15) as response:
    html = response.read()
    if response.status != 200 or b"odoo" not in html:
        raise AssertionError("Authenticated ERP web client failed")
key = base64.b64encode(secrets.token_bytes(16)).decode()
connection = http.client.HTTPConnection(base_url.removeprefix("http://"), timeout=5)
connection.request("GET", "/websocket?version=19.0-2", headers={
    "Upgrade": "websocket", "Connection": "Upgrade", "Sec-WebSocket-Version": "13",
    "Sec-WebSocket-Key": key, "Origin": base_url,
    "Cookie": "; ".join(cookie.name + "=" + cookie.value for cookie in cookies),
})
response = connection.getresponse()
expected_accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
if response.status != 101 or response.getheader("Sec-WebSocket-Accept") != expected_accept:
    raise AssertionError("ERP real-time WebSocket upgrade failed: " + str(response.status))
connection.close()
print("E1_WEB: PASS; fresh authenticated session, invoice form RPC, WebSocket 101, posted A-FEB-HIGH quantity 60 / revenue 12000")
