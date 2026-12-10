import json
import os
from urllib.parse import quote_plus
from uuid import uuid4

from superset_client import SupersetClient


name = f"m2_1_contract_{uuid4().hex[:10]}"
password = quote_plus(os.environ["DB_PASSWORD"])
payload = {
    "database_name": name,
    "sqlalchemy_uri": (
        f"postgresql+psycopg2://twinbi:{password}"
        "@fixture-db:5432/mini_erp_v1"
    ),
    "expose_in_sqllab": False,
    "allow_ctas": False,
    "allow_cvas": False,
    "allow_dml": False,
    "extra": json.dumps(
        {
            "engine_params": {
                "connect_args": {"options": "-c statement_timeout=3000"}
            }
        },
        separators=(",", ":"),
    ),
}
client = SupersetClient(
    os.environ["SUPERSET_INTERNAL_URL"],
    os.environ["SUPERSET_CONTROL_USERNAME"],
    os.environ["SUPERSET_CONTROL_PASSWORD"],
).authenticate()

database_id = None
dataset_id = None
try:
    client.test_database(payload)
    database_id = client.create_database(payload)["id"]
    client.grant_database("TwinBIControl", name, database_id)
    if "public" not in client.schemas(database_id):
        raise RuntimeError("public schema missing")
    tables = client.tables(database_id, "public")
    names = {
        item.get("value") if isinstance(item, dict) else item
        for item in tables
    }
    if "sales_facts" not in names:
        raise RuntimeError(f"sales_facts missing: {tables}")
    dataset_id = client.create_dataset(
        database_id,
        "public",
        "sales_facts",
    )["id"]
    dataset = client.get_dataset(dataset_id)
    if dataset.get("table_name") != "sales_facts":
        raise RuntimeError("dataset binding drifted")
    client.update_database(database_id, {"database_name": name + "_updated"})
finally:
    if dataset_id is not None:
        client.delete_dataset(dataset_id)
    if database_id is not None:
        client.delete_database(database_id)

print("M2.1 SupersetClient CRUD/metadata contract validation passed")
