"""Evaluation privileges and manifest planner settings."""

from __future__ import annotations

import json

import psycopg
import pytest

from db_guard import engine
from db_guard.config import load_snapshot
from db_guard.runner import run_check

from .conftest import failed_checks, make_project, stop_project

RANGE_QUERY = "SELECT id, kind FROM events WHERE created_at >= $1::timestamptz AND created_at < $2::timestamptz"


@pytest.fixture(scope="module")
def eng(project):
    snap = load_snapshot(project.parent / ".db-guard" / "snapshot", max_age_days=1)
    return engine.acquire(snap, engine.project_id(project))


# ---- non-superuser evaluation role ---------------------------------------------


def test_check_path_connects_as_an_unprivileged_role(eng):
    with eng.connect() as conn:
        user, session_user, sup, createdb, createrole, bypassrls = conn.execute(
            "SELECT current_user, session_user, rolsuper, rolcreatedb, rolcreaterole, rolbypassrls "
            "FROM pg_roles WHERE rolname = current_user"
        ).fetchone()
    assert user == session_user == "db_guard_eval"  # a login role, not SET ROLE
    assert (sup, createdb, createrole, bypassrls) == (False, False, False, False)


def test_reset_role_cannot_escalate(eng):
    with eng.connect() as conn:
        conn.execute("RESET ROLE")
        conn.execute("RESET SESSION AUTHORIZATION")
        assert conn.execute("SELECT current_user, current_setting('is_superuser')").fetchone() == ("db_guard_eval", "off")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SET ROLE postgres")


@pytest.mark.parametrize(
    "statement",
    [
        "ALTER SYSTEM SET shared_preload_libraries = ''",
        "COPY events TO PROGRAM 'cat > /tmp/db-guard-escape'",
        "COPY (SELECT 1) TO PROGRAM 'touch /tmp/db-guard-escape'",
        "COPY events FROM PROGRAM 'echo'",
        "COPY events TO '/tmp/db-guard-escape'",
        "SELECT pg_read_file('/etc/passwd')",
        "CREATE ROLE intruder SUPERUSER",
        "CREATE EXTENSION file_fdw",  # present in the image, but not a trusted extension
        "CREATE FUNCTION sh() RETURNS int LANGUAGE c AS '/lib/x86_64-linux-gnu/libc.so.6', 'system'",
        "ALTER ROLE db_guard_eval SUPERUSER",
    ],
)
def test_privileged_statements_are_rejected_by_postgres(eng, statement):
    # autocommit: no transaction block, so the refusal is about privilege and nothing else
    with eng.connect() as conn:
        conn.autocommit = True
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(statement)


@pytest.mark.parametrize(
    "statement",
    ["ALTER SYSTEM SET shared_preload_libraries = ''", "COPY events TO PROGRAM 'cat > /tmp/db-guard-escape'"],
)
def test_privileged_statements_are_blocked_through_check(check, eng, statement):
    report, code = check({"migrations": [statement]})
    assert report["verdict"] == "blocked" and code == 2, report
    assert report["missing"][0]["code"] == "INVALID_SQL"
    # the engine is unharmed and still answers
    with eng.connect(admin=True) as conn:
        assert conn.execute("SHOW shared_preload_libraries").fetchone()[0] == ""
        assert conn.execute("SELECT count(*) FROM pg_ls_dir('/tmp') f WHERE f LIKE 'db-guard-escape%'").fetchone()[0] == 0
    report, code = check({"queries": [{"id": "q", "sql": "SELECT id FROM events WHERE id = $1"}]})
    assert code == 0


def test_eval_role_owns_the_schema_so_migrations_still_work(eng, check):
    with eng.connect(admin=True) as conn:
        owners = {
            r[0]
            for r in conn.execute(
                "SELECT pg_get_userbyid(c.relowner) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'v', 'm', 'S')"
            )
        }
        schema_owner = conn.execute("SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'public'").fetchone()[0]
    assert owners == {"db_guard_eval"} and schema_owner == "db_guard_eval"
    report, code = check(
        {
            "migrations": [
                "CREATE TABLE audit_notes (id bigint PRIMARY KEY, event_id bigint NOT NULL, note text)",
                "ALTER TABLE kinds ADD COLUMN sort_order int",
                "ALTER POLICY events_tenant_isolation ON events RENAME TO events_tenant_isolation_v2",
            ],
            "queries": [{"id": "q", "sql": "SELECT note FROM audit_notes WHERE id = $1"}],
        }
    )
    assert report["verdict"] == "fail"  # the policy is protected; the point is that all three statements ran
    assert [m["verdict"] for m in report["migrations"]] == ["pass", "pass", "fail"]


def test_engine_state_changed_is_not_agent_fixable(tmp_path, docker_required, monkeypatch):
    config_path = make_project(tmp_path)
    project = engine.project_id(config_path)
    real_load_state = engine.load_state
    calls = {"n": 0}

    def drifting(conn):
        state = real_load_state(conn)
        calls["n"] += 1
        if calls["n"] == 1:  # make the initial snapshot of the catalog differ from the final one
            state.views[-1] = "simulated drift"
        return state

    try:
        run_check(config_path, json.dumps({"queries": [{"id": "q", "sql": "SELECT 1"}]}))
        assert len(engine.project_containers(project)) == 1
        monkeypatch.setattr(engine, "load_state", drifting)
        report, code = run_check(config_path, json.dumps({"queries": [{"id": "q", "sql": "SELECT 1"}]}))
        assert report["verdict"] == "blocked" and code == 2
        item = report["missing"][0]
        assert item["code"] == "ENGINE_STATE_CHANGED" and item["agent_fixable"] is False
        assert report["reason"] == "missing_prerequisites"
        assert engine.project_containers(project) == [], "the engine must be discarded"
    finally:
        monkeypatch.undo()
        stop_project(config_path)


# ---- manifest planner settings ---------------------------------------------------


def test_manifest_planner_settings_take_effect(tmp_path, check, docker_required):
    # baseline: the session fixture's manifest carries no planner settings (PostgreSQL default 4.0)
    payload = {
        "queries": [
            {"id": "correlated_range", "sql": RANGE_QUERY},
            # org_id has correlation 0.01: every heap fetch is a random page
            {"id": "uncorrelated_lookup", "sql": "SELECT id, email FROM users WHERE org_id = $1::uuid"},
        ]
    }
    base, _ = check(payload)
    assert base["planner_settings"] == {}
    base_by = {r["query_id"]: r["plan_summary"] for r in base["results"]}

    config_path = make_project(tmp_path, planner_settings={"random_page_cost": "1.1", "work_mem": "64MB"})
    try:
        report, code = run_check(config_path, json.dumps(payload))
        assert code == 0, report
        assert report["planner_settings"] == {"random_page_cost": "1.1", "work_mem": "64MB"}
        # manifest settings are not an override by the agent
        assert "planner_guc_override" not in failed_checks(report)
        tuned_by = {r["query_id"]: r["plan_summary"] for r in report["results"]}
        for qid in tuned_by:
            assert tuned_by[qid]["estimated_rows"] == base_by[qid]["estimated_rows"]  # only pricing changes
            assert tuned_by[qid]["planner_cost"] < base_by[qid]["planner_cost"], (qid, tuned_by[qid], base_by[qid])
        # random heap fetches priced at 1.1 instead of 4.0
        lookup, lookup_base = tuned_by["uncorrelated_lookup"], base_by["uncorrelated_lookup"]
        assert lookup["planner_cost"] < lookup_base["planner_cost"] * 0.5, (lookup, lookup_base)

        # and the agent still cannot set the very same parameter itself
        report, code = run_check(
            config_path,
            json.dumps({"migrations": ["SET random_page_cost = 1.1"], "queries": [{"id": "q", "sql": RANGE_QUERY}]}),
        )
        assert code == 1 and "planner_guc_override" in failed_checks(report)
    finally:
        stop_project(config_path)


def test_manifest_rejects_unknown_or_malformed_planner_settings(tmp_path):
    for settings in ({"enable_seqscan": "off"}, {"random_page_cost": "1.1; DROP TABLE x"}):
        with pytest.raises(Exception):
            make_project(tmp_path, planner_settings=settings)
