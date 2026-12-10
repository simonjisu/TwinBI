"""Shared app-DB connection and live analysis ownership, without HTTP startup."""

import os
from dataclasses import dataclass
from uuid import UUID

import psycopg
from fastapi import HTTPException


def connect():
    return psycopg.connect(
        host=os.environ["DB_HOST"],
        dbname=os.environ["DB_NAME"],
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        connect_timeout=5,
    )


@dataclass(frozen=True)
class OwnedDashboard:
    session_id: str
    user_id: str
    workspace_id: str
    dashboard_id: int
    region_chart_id: int | None
    category_chart_id: int | None
    kind: str = "mini_erp"
    dataset_id: UUID | None = None
    binding: dict | None = None


def parse_resource_ids(session_id, dashboard_id):
    try:
        session_id, dashboard_id = str(UUID(session_id)), int(dashboard_id)
    except (ValueError, TypeError):
        raise HTTPException(404, "resource not found") from None
    if not 1 <= dashboard_id <= 2**63 - 1:
        raise HTTPException(404, "resource not found")
    return session_id, dashboard_id


def find_owned_dashboard(connection, cookie_id, workspace_id, session_id, dashboard_id):
    session_id, dashboard_id = parse_resource_ids(session_id, dashboard_id)
    if session_id != cookie_id:
        return None
    row = connection.execute(
        """
        SELECT session.session_id::text, session.user_id, session.workspace_id,
               dashboard.superset_dashboard_id, dashboard.region_chart_id,
               dashboard.category_chart_id, dashboard.kind, dashboard.dataset_id,
               dashboard.binding_json
        FROM browser_sessions AS session
        JOIN workspace_dashboards AS dashboard ON dashboard.workspace_id=session.workspace_id
        WHERE session.session_id=%s AND session.workspace_id=%s
          AND dashboard.superset_dashboard_id=%s AND session.issuer='twinbi-local'
          AND dashboard.kind IN ('mini_erp','cost')
          AND session.subject=session.user_id AND session.revoked_at IS NULL
          AND session.expires_at > now()
        """,
        (cookie_id, workspace_id, dashboard_id),
    ).fetchone()
    return OwnedDashboard(*row) if row else None
