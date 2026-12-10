import json
import os
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import Request

import psycopg

from validate_m2_2 import PASSWORD, client, request, require


BASE_URL = "http://gateway:8080"
PARQUET_FIXTURE = Path("/exchange/m2_5_fixture.parquet")


def upload(opener, filename, content_type, raw):
    headers = {"Content-Type": content_type, "Accept": "application/json", "Host": urlsplit(os.environ["TWINBI_PUBLIC_ORIGIN"]).netloc}
    if csrf := getattr(opener, "twinbi_csrf", None):
        headers["X-TwinBI-CSRF"] = csrf
    call = Request(
        f"{BASE_URL}/api/workspaces/ws_alpha/uploads?filename={quote(filename)}",
        data=raw,
        headers=headers,
        method="POST",
    )
    try:
        with opener.open(call, timeout=45) as response:
            status, content = response.status, response.read()
    except HTTPError as error:
        status, content = error.code, error.read()
    return status, json.loads(content) if content else None


def delete(opener, source):
    status, payload = request(
        opener,
        "DELETE",
        f"/api/workspaces/ws_alpha/sources/{source['source_id']}",
    )
    require(status == 204, f"managed cleanup failed: {status} {payload}")


def main():
    alpha = client("user_alpha", "ws_alpha")
    beta = client("user_beta", "ws_beta")
    sources = []
    csv_data = (
        b"order_id,region,revenue\n"
        b"1,Seoul,125.50\n"
        b"2,Busan,75.25\n"
        b"3,Seoul,25.00\n"
    )
    try:
        status, csv_source = upload(alpha, "orders.csv", "text/csv", csv_data)
        require(status == 201, f"CSV upload failed: {status} {csv_source}")
        sources.append(csv_source)
        require(csv_source["kind"] == "managed", "CSV source is not managed")
        require(csv_source["username"] == "twinbi_reader", "reader role drifted")
        require(PASSWORD not in json.dumps(csv_source), "database secret leaked")

        dataset_id = csv_source["dataset"]["dataset_id"]
        base = f"/api/workspaces/ws_alpha/datasets/{dataset_id}"
        status, catalog = request(alpha, "GET", base + "/catalog")
        require(status == 200, f"managed catalog failed: {status} {catalog}")
        require(
            [column["name"] for column in catalog["columns"]]
            == ["order_id", "region", "revenue"],
            f"managed schema drifted: {catalog}",
        )
        status, profile = request(alpha, "POST", base + "/profile")
        require(status == 200, f"managed profile failed: {status} {profile}")
        require(
            profile["method"] == "exact" and profile["verified_row_count"] == 3,
            f"managed data drifted: {profile}",
        )

        table_name = csv_source["dataset"]["table"]
        with psycopg.connect(
            host="managed-db",
            dbname="twinbi_managed",
            user="twinbi_reader",
            password=os.environ["MANAGED_READER_PASSWORD"],
        ) as reader:
            privileges = reader.execute(
                """
                SELECT current_user,
                       has_table_privilege(current_user, %s, 'SELECT'),
                       has_table_privilege(current_user, %s, 'INSERT')
                """,
                (f"managed.{table_name}", f"managed.{table_name}"),
            ).fetchone()
            require(privileges == ("twinbi_reader", True, False), "reader can write")

        parquet_data = PARQUET_FIXTURE.read_bytes()
        status, parquet_source = upload(
            alpha,
            "orders.parquet",
            "application/vnd.apache.parquet",
            parquet_data,
        )
        require(status == 201, f"Parquet upload failed: {status} {parquet_source}")
        sources.append(parquet_source)
        parquet_id = parquet_source["dataset"]["dataset_id"]
        status, probe = request(
            alpha,
            "GET",
            f"/api/workspaces/ws_alpha/datasets/{parquet_id}/probe",
        )
        require(status == 200 and probe["row_count"] == 2, "Parquet rows drifted")

        status, rejected = upload(
            alpha,
            "broken.parquet",
            "application/vnd.apache.parquet",
            b"not parquet",
        )
        require(
            status == 422
            and rejected == {"detail": "invalid_parquet_signature"},
            f"bad Parquet accepted: {status} {rejected}",
        )
        status, rejected = upload(alpha, "broken.csv", "text/csv", b"a\x00b")
        require(status == 422, f"NUL CSV accepted: {status} {rejected}")
        status, rejected = upload(
            alpha,
            "too-large.csv",
            "text/csv",
            b"x" * (10 * 1024 * 1024 + 1),
        )
        require(status == 413, f"oversized upload accepted: {status} {rejected}")

        cross = Request(
            f"{BASE_URL}/api/workspaces/ws_alpha/uploads?filename=cross.csv",
            data=b"id\n1\n",
            headers={
                "Host": urlsplit(os.environ["TWINBI_PUBLIC_ORIGIN"]).netloc,
                "Content-Type": "text/csv",
                "X-TwinBI-CSRF": beta.twinbi_csrf,
            },
            method="POST",
        )
        try:
            beta.open(cross, timeout=15)
            status = 200
        except HTTPError as error:
            status = error.code
        require(status == 404, f"cross-workspace upload exposed: {status}")
    finally:
        PARQUET_FIXTURE.unlink(missing_ok=True)
        for source in reversed(sources):
            delete(alpha, source)

    leftovers = [
        path.name
        for path in Path("/exchange").iterdir()
        if path.suffix in {".input", ".csv", ".parquet"}
    ]
    require(not leftovers, f"upload artifacts remain: {leftovers}")
    with psycopg.connect(
        host="managed-db",
        dbname="twinbi_managed",
        user="twinbi",
        password=PASSWORD,
    ) as connection:
        tables = connection.execute(
            """
            SELECT count(*) FROM pg_tables
            WHERE schemaname = 'managed' AND tablename LIKE 'upload_%'
            """
        ).fetchone()[0]
    require(tables == 0, "managed tables remain after source deletion")
    print("M2.5 isolated CSV/Parquet managed upload validation passed")


if __name__ == "__main__":
    main()
