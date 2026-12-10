"""Explicit operator-only, rollback-only app-DB checks. Never call on import."""
import argparse
from contextlib import contextmanager
import json
import re
from uuid import UUID

import bootstrap_cost_dashboard as baseline


class InjectedArchiveFailure(RuntimeError):
    pass


@contextmanager
def rollback_only(connection):
    try:
        yield
    finally:
        connection.rollback()


def limits(cursor):
    cursor.execute("SET LOCAL statement_timeout='3s'")
    cursor.execute("SET LOCAL lock_timeout='200ms'")


def pinned_row(cursor, workspace, source_id, dataset_id, dashboard_id, expected_row):
    row = baseline.active_cost_row(cursor, workspace)
    cursor.execute("SELECT source_id::text,workspace_id FROM source_datasets WHERE dataset_id=%s", (dataset_id,))
    owner = cursor.fetchone()
    if (row["dataset_id"] != dataset_id or row["superset_dashboard_id"] != dashboard_id
            or row["binding_json"].get("source_id") != source_id
            or owner != (source_id, workspace) or baseline.binding_digest(row) != expected_row):
        raise RuntimeError("active row pins changed; no archive permitted")
    return row


def freshness_cases(cursor):
    # Freeze only the fixture clock, not any stored source timestamp.
    expression = baseline.REGISTRATION_FRESH_SQL.replace("clock_timestamp()", "sample_now")
    cursor.execute(f"""WITH observation AS MATERIALIZED (SELECT clock_timestamp() AS sample_now),
        cases(created_at,decision_at,query_at,expected) AS (
          SELECT sample_now-interval '299 seconds',sample_now,sample_now,true FROM observation UNION ALL
          SELECT sample_now-interval '300 seconds',sample_now,sample_now,false FROM observation UNION ALL
          SELECT sample_now-interval '301 seconds',sample_now,sample_now,false FROM observation UNION ALL
          SELECT sample_now+interval '1 second',sample_now,sample_now,false FROM observation UNION ALL
          SELECT sample_now-interval '1 second',sample_now-interval '1 year',sample_now+interval '1 year',true FROM observation
        ) SELECT ({expression}),expected FROM cases s CROSS JOIN observation""")
    rows = cursor.fetchall()
    if len(rows) != 5 or any(observed is not expected for observed, expected in rows):
        raise RuntimeError("registration created_at freshness boundary failed")
    return {"status": "PASS", "cases": len(rows), "stored_timestamp_writes": 0}


def run_checks(workspace, source_id, dataset_id, dashboard_id, expected_row):
    connections, report = [], {"status": "PASS", "data_commits": 0, "deletes": 0}
    try:
        for _ in range(2):
            connection = baseline.connect_app()
            connections.append(connection)
            if connection.autocommit:
                raise RuntimeError("rollback-only check requires autocommit disabled")
        first, second = connections
        a, b = first.cursor(), second.cursor()
        identities = []
        for cursor in (a, b):
            limits(cursor)
            cursor.execute("SELECT current_database(),current_user,pg_backend_pid()")
            identities.append(cursor.fetchone())
        if any(row[:2] != ("twinbi_app", "twinbi") for row in identities) or identities[0][2] == identities[1][2]:
            raise RuntimeError("two distinct normal app sessions required")
        original = pinned_row(a, workspace, source_id, dataset_id, dashboard_id, expected_row)
        pinned_row(b, workspace, source_id, dataset_id, dashboard_id, expected_row)
        current = baseline.lock_cost_binding(a, workspace)
        try:
            baseline.lock_cost_binding(b, workspace)
        except RuntimeError as error:
            if str(error) != "cost baseline operation busy":
                raise
        else:
            raise RuntimeError("second session acquired the occupied advisory lock")
        second.rollback()
        limits(b)
        try:
            b.execute("SELECT 1 FROM workspace_dashboards WHERE workspace_id=%s AND kind='cost' FOR UPDATE NOWAIT", (workspace,))
        except baseline.psycopg2.Error as error:
            if getattr(error, "sqlstate", getattr(error, "pgcode", None)) != "55P03":
                raise RuntimeError("unexpected row-lock failure") from None
        else:
            raise RuntimeError("second session acquired the occupied row lock")
        second.rollback()
        first.rollback()
        limits(b)
        baseline.lock_cost_binding(b, workspace)
        second.rollback()
        report["two_session_contention"] = {"status": "PASS", "advisory_busy": True,
                                             "row_nowait_sqlstate": "55P03", "released_lock_reacquired": True}
        try:
            with rollback_only(first):
                limits(a)
                current = baseline.lock_cost_binding(a, workspace)
                pinned_row(a, workspace, source_id, dataset_id, dashboard_id, expected_row)
                # Prevent trigger/rule DDL racing the safety check before UPDATE.
                a.execute("LOCK TABLE workspace_dashboards IN ROW EXCLUSIVE MODE")
                a.execute("SELECT count(*) FROM pg_trigger WHERE tgrelid='workspace_dashboards'::regclass AND NOT tgisinternal")
                triggers = a.fetchone()[0]
                a.execute("SELECT count(*) FROM pg_rewrite WHERE ev_class='workspace_dashboards'::regclass AND rulename<>'_RETURN'")
                rules = a.fetchone()[0]
                a.execute("SELECT relkind FROM pg_class WHERE oid='workspace_dashboards'::regclass")
                ordinary = a.fetchone() == ("r",)
                if triggers or rules or not ordinary:
                    report.update(status="BLOCKED", archive_failure_rollback={"status": "BLOCKED",
                        "noninternal_triggers": triggers, "rewrite_rules": rules, "ordinary_table": ordinary})
                    raise InjectedArchiveFailure
                baseline.archive_current(a, workspace, current)
                a.execute("SELECT kind FROM workspace_dashboards WHERE workspace_id=%s AND superset_dashboard_id=%s",
                          (workspace, dashboard_id))
                if a.fetchone() != (baseline.archived_kind(dashboard_id),):
                    raise RuntimeError("archive was not visible in owner transaction")
                limits(b)
                if pinned_row(b, workspace, source_id, dataset_id, dashboard_id, expected_row) != original:
                    raise RuntimeError("session B observed uncommitted archive")
                second.rollback()
                report["archive_failure_rollback"] = {"status": "PASS", "session_b_saw_committed_only": True,
                    "injection": "after_archive_before_insert", "noninternal_triggers": 0}
                raise InjectedArchiveFailure
        except InjectedArchiveFailure:
            pass
        finally:
            first.rollback()
        limits(b)
        restored = pinned_row(b, workspace, source_id, dataset_id, dashboard_id, expected_row)
        if restored != original:
            raise RuntimeError("archive rollback did not restore original full row")
        report["original_full_row_restored"] = baseline.binding_digest(restored) == expected_row
        report["created_at_freshness"] = freshness_cases(b)
        second.rollback()
        return report
    finally:
        cleanup_failed = False
        for connection in reversed(connections):
            try:
                connection.rollback()
            except Exception:
                cleanup_failed = True
            finally:
                try:
                    connection.close()
                except Exception:
                    cleanup_failed = True
        if cleanup_failed:
            raise RuntimeError("rollback or close outcome uncertain; independent state check required") from None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rollback-only", action="store_true", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--source-id", type=lambda value: str(UUID(value)), required=True)
    parser.add_argument("--dataset-id", type=lambda value: str(UUID(value)), required=True)
    parser.add_argument("--dashboard-id", type=int, required=True)
    parser.add_argument("--expected-row", required=True)
    args = parser.parse_args()
    if args.dashboard_id <= 0 or not re.fullmatch(r"sha256:[0-9a-f]{64}", args.expected_row):
        parser.error("positive dashboard ID and full-row digest required")
    try:
        result = run_checks(args.workspace, args.source_id, args.dataset_id, args.dashboard_id, args.expected_row)
    except (RuntimeError, baseline.psycopg2.Error, KeyError, ValueError, TypeError, OSError):
        result = {"status": "FAILED_OR_UNCERTAIN", "reason": "rollback-only check failed; inspect original pins before retry",
                  "data_commits": 0, "deletes": 0, "retry_allowed": False}
    print(json.dumps(result, sort_keys=True))
    raise SystemExit(0 if result["status"] == "PASS" else 2 if result["status"] == "BLOCKED" else 1)
