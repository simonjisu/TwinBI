"""Closed transport adapter for the canonical MiniERP fixture, not source registration."""
import os
import re
from types import SimpleNamespace

from source_policy import SourceRejected, source_target

DATABASE_UUID = "2d713078-7c64-4c20-bc35-544b73af424f"
DATASET_UUID = "982d8f00-acde-4bd1-9463-50e1d09ecbcb"


def native_fixture():
    return os.environ.get("TWINBI_SOURCE_PROFILE") == "local-snapshot-v1"


def endpoint_identity():
    return (("127.0.0.1", 65379, "mini_erp_v1", "source_safe") if native_fixture()
            else ("fixture-db", 5432, "mini_erp_v1", "twinbi"))


def read_config():
    if native_fixture():
        password = os.environ.get("TWINBI_MINI_FIXTURE_PASSWORD", "")
        if not re.fullmatch(r"[0-9a-f]{64}", password):
            raise SourceRejected("fixture_credential_unavailable")
        host, port, database, username = endpoint_identity()
        mode = "verify-full"
    else:
        host, port, database, username = "fixture-db", 5432, "mini_erp_v1", "source_safe"
        password, mode = os.environ["DB_PASSWORD"], "disable"
    return SimpleNamespace(host=host, port=port, database=database, username=username,
        password=password, sslmode=mode, schema_name="public", table_name="sales_facts",
        require_rls_disabled=True)


def native_bi_binding(address, database_uuid, dataset_uuid, extra, encrypted_override, impersonate):
    if not native_fixture():
        return False
    if (str(database_uuid) != DATABASE_UUID or str(dataset_uuid) != DATASET_UUID
        or (address.host, address.port, address.database, address.username) != endpoint_identity()
        or extra != {} or encrypted_override or impersonate):
        return False
    target, _ = source_target("127.0.0.1", 65379, "verify-full")
    return dict(address.query) == {
        "hostaddr": target["hostaddr"], "sslmode": "verify-full",
        "sslrootcert": target["sslrootcert"],
    }
