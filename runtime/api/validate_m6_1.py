"""Run only against an explicitly provisioned disposable TLS provider fixture."""
import json
import os
from uuid import uuid4

from validate_m2_2 import PASSWORD, client, request, require, source_body
from validate_m3_2 import EXPECTED_ROWS, candidate


def main():
    host = os.environ["TWINBI_TEST_PROVIDER_HOST"]
    password = os.environ.get("TWINBI_TEST_PROVIDER_PASSWORD", PASSWORD)
    alpha = client("user_alpha", "ws_alpha")
    _, session = request(alpha, "GET", "/api/session")
    path = "/api/workspaces/ws_alpha/sources/postgresql"
    body = source_body("TLS provider " + uuid4().hex[:8], host=host, password=password, sslmode="verify-full")
    for extra in ({"hostaddr": "127.0.0.1"}, {"sslrootcert": "/tmp/ca.pem"}):
        status, response = request(alpha, "POST", path, {**body, **extra})
        require(status == 422, "browser injected connection policy")
        require(password not in json.dumps(response), "credential in invalid response")
    for mode in ("disable", "require"):
        status, response = request(alpha, "POST", path, {**body, "sslmode": mode})
        require(status == 422 and response == {"detail": "tls_verify_full_required"}, "TLS downgraded")
    status, source = request(alpha, "POST", path, body)
    require(status == 201, f"TLS source failed: {status} {source}")
    try:
        require(password not in json.dumps(source), "source leaked credential")
        dataset = source["dataset"]["dataset_id"]
        dataset_path = f"/api/workspaces/ws_alpha/datasets/{dataset}"
        status, profile = request(alpha, "POST", dataset_path + "/profile")
        require(status == 200 and profile["method"] == "exact", f"profile failed {status} {profile}")
        status, discovery = request(alpha, "GET", dataset_path + "/candidates")
        require(status == 200, "discovery failed")
        selected = candidate(discovery, "region", "revenue")
        status, activation = request(alpha, "POST", dataset_path + "/workflow-activation", {"candidate_id": selected["candidate_id"]})
        require(status == 200 and activation["active"], "activation failed")
        run_path = f"/api/workspaces/ws_alpha/sessions/{session['session_id']}/dashboards/{session['dashboard']['superset_dashboard_id']}/workflow-runs"
        status, run = request(alpha, "POST", run_path)
        require(status == 200 and run["result"]["rows"] == EXPECTED_ROWS, f"provider oracle failed {status} {run}")
        require(run["evidence"]["principal"] == "source_safe" and run["evidence"]["row_set_equivalent"], "BI scope differs")
    finally:
        status, response = request(alpha, "DELETE", f"/api/workspaces/ws_alpha/sources/{source['source_id']}")
        require(status == 204, f"TLS fixture source cleanup failed {status} {response}")
    print("M6.1 synthetic TLS provider source/catalog/profile/workflow oracle and scoped BI query passed")


if __name__ == "__main__":
    main()
