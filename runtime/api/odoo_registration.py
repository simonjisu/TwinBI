"""Fail-closed reuse of an app registration or operator-attested recovery receipt."""
import json
import os
import stat
from urllib.parse import urlsplit
from uuid import UUID

from source_policy import SourceRejected


def require(condition):
    if not condition:
        raise SourceRejected("odoo_registration_conflict")


def recovery_receipt(workspace_id, name):
    path = os.environ.get("TWINBI_ODOO_REGISTRATION_RECEIPT")
    if not path:
        return None
    try:
        with open(path, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW)) as stream:
            info = os.fstat(stream.fileno())
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                    and stat.S_IMODE(info.st_mode) == 0o600 and info.st_size <= 65536)
            receipt = json.load(stream)
    except (OSError, ValueError, TypeError):
        raise SourceRejected("odoo_registration_receipt_invalid") from None
    require(isinstance(receipt, dict))
    if receipt.get("workspace_id") != workspace_id or receipt.get("name") != name:
        return None
    return receipt


def verify_registration(receipt, workspace_id, body, inspection, database, dataset, payload, *, require_uuids=False):
    """Receipt is server-owned. Live metadata and fresh read-scope inspection must agree."""
    require(receipt.get("workspace_id") == workspace_id and receipt.get("kind") == "odoo19"
            and receipt.get("status") == "ready" and inspection.get("status") == "validated")
    for key in ("name", "host", "port", "database", "username", "sslmode"):
        require(receipt.get(key) == getattr(body, key))
    require(receipt.get("hostaddr") == inspection["hostaddr"]
            and receipt.get("query_principal") == inspection["principal"] == body.username)
    source_id = UUID(receipt["source_id"])
    saved = receipt.get("dataset") or {}
    UUID(saved["dataset_id"])
    require(saved.get("schema") == body.schema_name == dataset.get("schema")
            and saved.get("table") == body.table_name == dataset.get("table_name")
            and saved.get("superset_dataset_id") == dataset.get("id")
            and saved.get("schema_fingerprint") == inspection["dataset_schema_fingerprint"])
    binding = receipt.get("binding")
    if require_uuids:
        require(isinstance(binding, dict)
                and UUID(receipt["superset_database_uuid"]) == UUID(database["uuid"])
                and UUID(saved["superset_uuid"]) == UUID(dataset["uuid"]))
    if binding is not None:
        # The previous workspace activation attests the full identities, including the
        # dataset UUID which survives a metadata copy. Numeric IDs alone can be reused.
        require(binding["source_id"] == str(source_id) and binding["dataset_id"] == saved["dataset_id"]
                and binding["database_id"] == database["id"]
                and binding["superset_dataset_id"] == dataset["id"]
                and UUID(binding["dataset_uuid"]) == UUID(dataset["uuid"])
                and binding["schema_fingerprint"] == saved["schema_fingerprint"])
    require(dataset["sql"] in (None, "") and dataset["catalog"] in (None, "", body.database)
            and dataset.get("is_sqllab_view") is not True)
    require(UUID(database["uuid"]) == UUID(dataset["database"]["uuid"]))
    mapping = receipt.get("mapping") or {}
    for key in ("mapping_id", "company_id", "company_name", "scope_proof"):
        require(mapping.get(key) == getattr(body, key) == inspection[key])
    for key in ("schema_hash", "module_hash", "visible_scope", "view_equivalent"):
        require(mapping.get(key) == inspection[key])
    require(mapping.get("status") == "validated" and mapping.get("reasons") == []
            and inspection.get("reasons") == [] and inspection.get("view_equivalent") is True)
    require(database.get("database_name") == f"twinbi_{workspace_id}_{source_id.hex[:12]}"
            and database.get("id") == dataset.get("database", {}).get("id")
            and receipt.get("superset_database_id") == database.get("id"))
    uri = urlsplit(database.get("sqlalchemy_uri", ""))
    expected_uri = urlsplit(payload["sqlalchemy_uri"])
    # Compare encoded components without decoding '+' or exposing any password.
    require((uri.scheme, uri.hostname, uri.port, uri.username, uri.path, uri.query, uri.fragment) ==
            (expected_uri.scheme, expected_uri.hostname, expected_uri.port, expected_uri.username,
             expected_uri.path, expected_uri.query, expected_uri.fragment))
    extra = database["extra"]
    extra = json.loads(extra) if isinstance(extra, str) else extra
    require(extra == json.loads(payload["extra"]))
    require(not database.get("ssh_tunnel") and not database.get("server_cert")
            and database["masked_encrypted_extra"] in (None, "", "{}")
            and database.get("encrypted_extra") in (None, "", "{}", {}))
    require(all(database.get(key) is False for key in (
        "impersonate_user", "expose_in_sqllab", "allow_ctas", "allow_cvas", "allow_dml", "allow_file_upload",
    )))
    return source_id, UUID(saved["dataset_id"])
