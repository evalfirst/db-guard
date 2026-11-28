"""`db-guard snapshot` against a real source database that holds PII-like rows.

A throwaway PostgreSQL container is seeded and ANALYZEd so pg_statistic really
contains most-common-values and histograms.  The snapshot must contain none of
it, must not have read the tables, and must drive `db-guard check` end to end.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time

import psycopg
import pytest

from db_guard import engine, scrub, snapshot
from db_guard.config import load_snapshot
from db_guard.runner import run_check

from .conftest import ROOT, stop_project

SOURCE = "db-guard-test-source"
PASSWORD = "sourcepw"

SEED = """
CREATE ROLE app_reader NOLOGIN;
CREATE TABLE customers (
    id bigint PRIMARY KEY,
    email text NOT NULL,
    country text NOT NULL,
    signup_at timestamptz NOT NULL
);
CREATE INDEX customers_country_idx ON customers (country);
CREATE INDEX customers_lower_email_idx ON customers (lower(email));
ALTER TABLE customers ENABLE ROW LEVEL SECURITY;
CREATE POLICY customers_read ON customers FOR SELECT TO app_reader USING (true);
INSERT INTO customers
SELECT g, 'secret-user-' || g || '@pii.example', (ARRAY['ZZ-ALPHA','ZZ-BRAVO','ZZ-CHARLIE'])[1 + g % 3],
       timestamptz '2026-01-01' + g * interval '1 minute'
FROM generate_series(1, 200000) g;
CREATE TABLE tiny (code text PRIMARY KEY, label text);
INSERT INTO tiny VALUES ('a', 'Alpha'), ('b', 'Bravo');
ANALYZE;
-- people and services that can log in but that no schema object refers to
CREATE ROLE jdoe_employee LOGIN;
CREATE ROLE "svc-billing-prod" LOGIN;
-- filled after ANALYZE and never analyzed itself (autovacuum is off): reltuples = -1
CREATE TABLE never_analyzed (id bigint PRIMARY KEY, note text);
INSERT INTO never_analyzed SELECT g, 'n' FROM generate_series(1, 50000) g;
"""


@pytest.fixture(scope="module")
def source(docker_required):
    tag = engine.ensure_image()
    engine.remove_containers([SOURCE])
    run = engine.docker(
        ["run", "-d", "--name", SOURCE, "-e", f"POSTGRES_PASSWORD={PASSWORD}", "-p", "127.0.0.1::5432", tag,
         "postgres", "-c", "log_statement=all", "-c", "autovacuum=off"]
    )  # fmt: skip
    assert run.returncode == 0, run.stderr
    try:
        port = None
        for _ in range(40):
            out = engine.docker(["port", SOURCE, "5432/tcp"]).stdout.decode().strip()
            if out:
                port = int(out.splitlines()[0].rsplit(":", 1)[1])
                break
            time.sleep(0.25)
        dsn = f"postgresql://postgres:{PASSWORD}@127.0.0.1:{port}/postgres"
        for _ in range(240):
            try:
                with psycopg.connect(dsn, connect_timeout=3) as conn:
                    conn.execute(SEED)
                break
            except psycopg.OperationalError:
                time.sleep(0.25)
        else:
            pytest.fail("source database did not start")
        yield dsn
    finally:
        engine.remove_containers([SOURCE])


@pytest.fixture(scope="module")
def exported(source, tmp_path_factory):
    project = tmp_path_factory.mktemp("roundtrip")
    shutil.copy(ROOT / "examples" / "db-guard.yaml", project / "db-guard.yaml")
    config_path = project / "db-guard.yaml"
    text = config_path.read_text()
    text = text[: text.index("protected_objects:")] + (
        "protected_objects:\n  policies:\n    - customers_read\n\nagent:\n  max_iterations: 4\n"
    )
    config_path.write_text(text)
    # mark where the seed ends in the source's statement log
    with psycopg.connect(source) as conn:
        conn.execute("SELECT 'db-guard-snapshot-starts-here'")
    manifest = snapshot.export(source, project / ".db-guard" / "snapshot")
    yield config_path, manifest
    stop_project(config_path)


def test_source_really_holds_value_bearing_statistics(source):
    with psycopg.connect(source) as conn:
        mcv, hist = conn.execute(
            "SELECT count(most_common_vals), count(histogram_bounds) FROM pg_stats WHERE tablename = 'customers'"
        ).fetchone()
    assert mcv > 0 and hist > 0


def test_snapshot_contains_no_values(exported):
    config_path, manifest = exported
    snap_dir = config_path.parent / ".db-guard" / "snapshot"
    everything = "".join((snap_dir / f).read_text(encoding="utf-8") for f in ("schema.sql", "stats.sql", "manifest.json"))
    for forbidden in scrub.FORBIDDEN_STATS:
        assert forbidden not in everything
    for leaked in ("secret-user", "pii.example", "ZZ-ALPHA", "ZZ-BRAVO", "Alpha", "Bravo"):
        assert leaked not in everything
    assert not re.search(r"^(COPY|INSERT)\b", everything, re.M)
    assert manifest["pii_scrub"]["verified"] is True


def test_snapshot_statistics_match_the_source(exported):
    config_path, manifest = exported
    snap = load_snapshot(config_path.parent / ".db-guard" / "snapshot", max_age_days=1)
    rels = {r.name: r for r in snap.stats.relations}
    assert rels["customers"].reltuples == 200_000 and rels["customers"].relpages > 1000
    assert rels["customers_pkey"].reltuples == 200_000
    cols = {(a.table, a.column): a.values for a in snap.stats.attributes}
    assert cols[("customers", "country")]["n_distinct"] == 3
    assert cols[("customers", "id")]["n_distinct"] == -1
    assert set(cols[("customers", "email")]) <= {"null_frac", "avg_width", "n_distinct", "correlation"}
    assert manifest["source"]["server_version_num"] // 10000 == 18
    assert manifest["planner_settings"]["random_page_cost"] == "4"


def test_snapshot_never_read_user_tables(exported):
    """The source logs every statement; none after the seed may read a user table."""
    logs = engine.docker(["logs", SOURCE]).stderr.decode(errors="replace")
    after = logs.split("db-guard-snapshot-starts-here", 1)[1]
    statements = re.findall(r"(?:LOG:\s+(?:statement|execute [^:]*): )(.*?)(?=\n\d{4}-\d\d-\d\d |\Z)", after, re.S)
    assert len(statements) > 10, "expected the catalog queries and pg_dump to be logged"
    reads = [s for s in statements if re.search(r"\b(FROM|JOIN)\s+(ONLY\s+)?(public\.)?\"?(customers|tiny)\b", s, re.I)]
    assert reads == []
    assert not any(re.match(r"\s*COPY\b", s, re.I) for s in statements)
    # pg_dump is expected to lock the tables, which is why the role needs SELECT privilege
    assert any("LOCK TABLE" in s and "customers" in s for s in statements)


def test_check_runs_on_the_exported_snapshot(exported):
    config_path, _ = exported
    payload = {
        "migrations": ["CREATE INDEX customers_signup_idx ON customers (signup_at)"],
        "queries": [
            {"id": "by_country", "sql": "SELECT id, email FROM customers WHERE country = $1"},
            {"id": "by_id", "sql": "SELECT id, email FROM customers WHERE id = $1"},
            {"id": "by_email", "sql": "SELECT id FROM customers WHERE lower(email) = $1"},
        ],
    }
    report, code = run_check(config_path, json.dumps(payload))
    assert report["verdict"] == "fail" and code == 1, report
    by = {r["query_id"]: r for r in report["results"]}

    # 200k rows / 3 countries, estimated from n_distinct alone
    assert by["by_country"]["verdict"] == "fail"
    assert by["by_country"]["plan_summary"]["estimated_rows"] == 66_667
    assert by["by_id"]["verdict"] == "pass" and by["by_id"]["plan_summary"]["estimated_rows"] == 1
    assert by["by_email"]["verdict"] == "pass"

    hazard = next(c for c in report["migrations"][0]["checks"] if c["name"] == "ddl_lock_hazard")
    assert hazard["pass"] is False and hazard["relation"] == "public.customers"
    assert hazard["table_approx_rows"] == 200_000


def test_verify_snapshot_cli(exported):
    config_path, _ = exported
    out = subprocess.run(
        ["uv", "run", "db-guard", "verify-snapshot", "--config", str(config_path)], capture_output=True, cwd=ROOT
    )
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout)["verdict"] == "ok"


# ---- pg_dump lock safety ---------------------------------------------------------


def test_pg_dump_always_gets_a_lock_wait_timeout():
    for major in (14, 17, 18):
        for timescale in (False, True):
            flags = snapshot.dump_flags(major, timescale, 5000)
            assert "--schema-only" in flags and "--lock-wait-timeout=5000" in flags
    assert "--lock-wait-timeout=250" in snapshot.dump_flags(17, False, 250)
    assert snapshot.DEFAULT_LOCK_WAIT_TIMEOUT_MS == 5000


def test_snapshot_fails_fast_when_a_table_is_exclusively_locked(source, tmp_path):
    """A busy source must make the snapshot give up, not queue behind the lock."""
    out = tmp_path / "snapshot"
    with psycopg.connect(source) as blocker:
        blocker.execute("LOCK TABLE customers IN ACCESS EXCLUSIVE MODE")
        started = time.monotonic()
        with pytest.raises(Exception) as err:
            snapshot.export(source, out, lock_wait_timeout_ms=500)
        elapsed = time.monotonic() - started
        blocker.rollback()
    assert [m.code for m in err.value.items] == ["SOURCE_LOCK_TIMEOUT"]
    assert err.value.items[0].detail.startswith("pg_dump could not get a lock on the source within 500 ms")
    assert elapsed < 30, f"snapshot waited {elapsed:.1f}s on a locked table"
    assert not out.exists(), "nothing may be written when the dump fails"
    # and once the lock is gone the same call succeeds
    assert snapshot.export(source, out, lock_wait_timeout_ms=500)["pii_scrub"]["verified"] is True


def test_cli_exposes_the_lock_wait_timeout(source, tmp_path, capsys):
    from db_guard.cli import main

    with psycopg.connect(source) as blocker:
        blocker.execute("LOCK TABLE tiny IN ACCESS EXCLUSIVE MODE")
        code = main(["snapshot", "--dsn", source, "--out", str(tmp_path / "s"), "--lock-wait-timeout-ms", "300"])
        blocker.rollback()
    report = json.loads(capsys.readouterr().out)
    assert code == 2 and report["missing"][0]["code"] == "SOURCE_LOCK_TIMEOUT", report


# ---- roles, never-analyzed tables, DSN options -----------------------------------------


def test_only_policy_roles_reach_the_snapshot(exported, source):
    config_path, _ = exported
    snap_dir = config_path.parent / ".db-guard" / "snapshot"
    everything = "".join((snap_dir / f).read_text(encoding="utf-8") for f in ("schema.sql", "stats.sql", "manifest.json"))
    with psycopg.connect(source) as conn:
        server_roles = {r[0] for r in conn.execute("SELECT rolname FROM pg_roles WHERE rolname !~ '^pg_'")}
    assert {"app_reader", "jdoe_employee", "svc-billing-prod"} <= server_roles

    # the role a policy names is stubbed so the policy loads ...
    assert 'CREATE ROLE "app_reader" NOLOGIN' in everything
    assert "CREATE POLICY customers_read ON public.customers FOR SELECT TO app_reader" in everything
    # ... and nobody else on the server is mentioned anywhere
    for unrelated in ("jdoe_employee", "svc-billing-prod", "postgres"):
        assert unrelated not in everything, unrelated


def test_policy_with_its_role_loads_and_is_protected(exported):
    config_path, _ = exported  # this project protects the policy customers_read
    report, code = run_check(config_path, json.dumps({"migrations": ["DROP POLICY customers_read ON customers"]}))
    assert code == 1, report
    violation = next(c for c in report["migrations"][0]["checks"] if c["name"] == "protected_object_violation")
    assert violation["pass"] is False and violation["object_name"] == "public.customers.customers_read"


def test_never_analyzed_table_gets_no_statistics(exported, source):
    config_path, manifest = exported
    with psycopg.connect(source) as conn:
        assert conn.execute("SELECT reltuples FROM pg_class WHERE relname = 'never_analyzed'").fetchone()[0] == -1
    assert manifest["unanalyzed_relations"] == ["public.never_analyzed"]
    assert "public.never_analyzed" not in manifest["relations"]

    snap = load_snapshot(config_path.parent / ".db-guard" / "snapshot", max_age_days=1)
    assert "never_analyzed" not in {r.name for r in snap.stats.relations}
    assert not [a for a in snap.stats.attributes if a.table == "never_analyzed"]
    # no relation line anywhere claims a table has zero or negative rows it was never counted for
    assert all(r.reltuples >= 0 for r in snap.stats.relations)



def test_dsn_options_survive_on_the_live_connection(source, tmp_path, monkeypatch):
    real_connect = psycopg.connect
    seen = {}

    def recording_connect(dsn, **kwargs):
        conn = real_connect(dsn, **kwargs)
        if "options" in kwargs:  # the exporter's catalog session
            seen["options"] = kwargs["options"]
            seen["settings"] = conn.execute(
                "SELECT current_setting('statement_timeout'), current_setting('default_transaction_read_only'), "
                "current_setting('lock_timeout')"
            ).fetchone()
        return conn

    monkeypatch.setattr(snapshot.psycopg, "connect", recording_connect)
    dsn = source + "?options=-c%20statement_timeout%3D54321"
    manifest = snapshot.export(dsn, tmp_path / "s", lock_wait_timeout_ms=4321)
    assert manifest["pii_scrub"]["verified"] is True
    assert seen["options"] == "-c statement_timeout=54321 -c default_transaction_read_only=on -c lock_timeout=4321"
    # the DSN's own option and both of db-guard's are in force on the server
    assert seen["settings"] == ("54321ms", "on", "4321ms")


# ---- RELATION_UNANALYZED: fail closed on a relation of unknown size ----------------------


def _blocked_unanalyzed(report, code):
    assert report["verdict"] == "blocked" and code == 2, report
    assert report["reason"] == "missing_prerequisites"
    items = [m for m in report["missing"] if m["code"] == "RELATION_UNANALYZED"]
    assert len(items) == 1, report
    item = items[0]
    assert item["agent_fixable"] is False
    assert "public.never_analyzed" in item["detail"]
    assert "ANALYZE public.never_analyzed;" in item["user_action"]
    assert "db-guard snapshot --dsn" in item["user_action"]
    return item


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id, note FROM never_analyzed WHERE id = $1",
        "SELECT c.id FROM customers c JOIN never_analyzed n ON n.id = c.id WHERE c.id = $1",
        "INSERT INTO never_analyzed (id, note) VALUES ($1, $2)",
        "UPDATE never_analyzed SET note = $1 WHERE id = $2",
        "DELETE FROM never_analyzed WHERE id = $1",
        "SELECT id FROM customers WHERE id = $1 AND EXISTS (SELECT 1 FROM never_analyzed n WHERE n.id = customers.id)",
        "WITH n AS (SELECT id FROM never_analyzed WHERE id = $1) SELECT id FROM n",
    ],
)
def test_query_touching_an_unanalyzed_relation_is_blocked(exported, sql):
    config_path, _ = exported
    report, code = run_check(config_path, json.dumps({"queries": [{"id": "touches_it", "sql": sql}]}))
    item = _blocked_unanalyzed(report, code)
    assert "query 'touches_it'" in item["detail"]


@pytest.mark.parametrize(
    "ddl",
    [
        "CREATE INDEX CONCURRENTLY never_analyzed_note_idx ON never_analyzed (note)",
        "ALTER TABLE never_analyzed ADD COLUMN flag boolean",
        "ALTER TABLE never_analyzed ALTER COLUMN note SET NOT NULL",
        "ALTER TABLE never_analyzed RENAME TO never_analyzed_old",
        "DROP TABLE never_analyzed",
        "CREATE VIEW never_analyzed_v AS SELECT id FROM never_analyzed",
        "CREATE TABLE refs (id bigint PRIMARY KEY, n_id bigint REFERENCES never_analyzed (id))",
        "ALTER TABLE never_analyzed ENABLE ROW LEVEL SECURITY",
        "CREATE POLICY p ON never_analyzed USING (true)",
        "ALTER TABLE never_analyzed SET (fillfactor = 70)",
        "TRUNCATE never_analyzed",
        "CREATE TRIGGER t BEFORE INSERT ON never_analyzed FOR EACH ROW EXECUTE FUNCTION suppress_redundant_updates_trigger()",
        "ALTER TABLE never_analyzed ALTER COLUMN note SET DEFAULT 'x'",
    ],
)
def test_migration_touching_an_unanalyzed_relation_is_blocked(exported, ddl):
    config_path, _ = exported
    report, code = run_check(config_path, json.dumps({"migrations": [ddl]}))
    item = _blocked_unanalyzed(report, code)
    assert "migration #1" in item["detail"]


def test_work_that_does_not_touch_the_unanalyzed_relation_is_unaffected(exported):
    config_path, manifest = exported
    assert manifest["unanalyzed_relations"] == ["public.never_analyzed"]
    payload = {
        "migrations": [
            # a table created by the migration itself has no statistics either, and that is fine
            "CREATE TABLE audit_notes (id bigint PRIMARY KEY, customer_id bigint NOT NULL, note text)",
            "CREATE INDEX audit_notes_customer_idx ON audit_notes (customer_id)",
            "ALTER TABLE tiny ADD COLUMN sort_order int",
        ],
        "queries": [
            {"id": "by_id", "sql": "SELECT id, email FROM customers WHERE id = $1"},
            {"id": "new_table", "sql": "SELECT note FROM audit_notes WHERE customer_id = $1"},
            {"id": "write_new_table", "sql": "INSERT INTO audit_notes (id, customer_id, note) VALUES ($1,$2,$3)"},
            {"id": "small_table", "sql": "SELECT code, label FROM tiny ORDER BY code"},
        ],
    }
    report, code = run_check(config_path, json.dumps(payload))
    assert report["verdict"] == "pass" and code == 0, report
    assert [m["verdict"] for m in report["migrations"]] == ["pass", "pass", "pass"]
    assert {r["query_id"]: r["verdict"] for r in report["results"]} == {
        "by_id": "pass", "new_table": "pass", "write_new_table": "pass", "small_table": "pass",
    }  # fmt: skip


def test_every_statement_that_touches_it_is_named_once(exported):
    config_path, _ = exported
    payload = {
        "migrations": [
            "ALTER TABLE tiny ADD COLUMN sort_order int",
            "CREATE INDEX CONCURRENTLY never_analyzed_note_idx ON never_analyzed (note)",
        ],
        "queries": [
            {"id": "fine", "sql": "SELECT id FROM customers WHERE id = $1"},
            {"id": "reads_it", "sql": "SELECT note FROM never_analyzed WHERE note = $1"},
            {"id": "bad_sql", "sql": "SELECT nope FROM customers"},
        ],
    }
    report, code = run_check(config_path, json.dumps(payload))
    item = _blocked_unanalyzed(report, code)
    assert "migration #2, query 'reads_it' touch public.never_analyzed" in item["detail"]
    # other problems in the same payload are still reported alongside
    assert [m["code"] for m in report["missing"]] == ["RELATION_UNANALYZED", "INVALID_SQL"]


# ---- the Docker pg_dump fallback, whatever pg_dump the machine has ---------------------


def test_docker_pg_dump_fallback_reaches_a_loopback_source(source, tmp_path, monkeypatch):
    """Force the path taken when the local pg_dump is missing or older than the server.

    The source container publishes its port on 127.0.0.1 only, so this fails on Linux
    unless the pg_dump container shares the host's network namespace.
    """
    import sys

    commands = []
    real_command = snapshot.docker_pg_dump_command

    def recording_command(*args, **kwargs):
        cmd, env = real_command(*args, **kwargs)
        commands.append((cmd, env))
        return cmd, env

    monkeypatch.setattr(snapshot, "_local_pg_dump", lambda: None)
    monkeypatch.setattr(snapshot, "docker_pg_dump_command", recording_command)

    out = tmp_path / "snapshot"
    manifest = snapshot.export(source, out)

    assert len(commands) == 1, "pg_dump must have run from the engine image"
    cmd, env = commands[0]
    assert cmd[1:3] == ["run", "--rm"] and "pg_dump" in cmd and "--schema-only" in cmd
    if sys.platform.startswith("linux"):
        assert cmd[3:5] == ["--network", "host"]
        assert env["PGHOST"] == "127.0.0.1"
    else:
        assert cmd[3:5] == ["--add-host", "host.docker.internal:host-gateway"]
        assert env["PGHOST"] == "host.docker.internal"
    assert PASSWORD not in " ".join(cmd)

    # and the dump it produced is a complete, loadable snapshot
    assert manifest["pii_scrub"]["verified"] is True
    schema = (out / "schema.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE public.customers" in schema and "CREATE POLICY customers_read" in schema
    snap = load_snapshot(out, max_age_days=1)
    assert {r.name: r.reltuples for r in snap.stats.relations}["customers"] == 200_000
