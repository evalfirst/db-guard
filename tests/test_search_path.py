"""search_path from the source, and session_settings from db-guard.yaml.

The source mirrors the shape of the PostgresPro Airlines demo database: everything
lives in a non-public schema, the database sets search_path so applications use
unqualified names, and a view depends on a custom setting read with current_setting().
"""

from __future__ import annotations

import json
import time

import psycopg
import pytest
import yaml

from db_guard import engine, snapshot
from db_guard.runner import run_check

from .conftest import stop_project

SOURCE = "db-guard-test-searchpath"
PASSWORD = "sourcepw"

SEED = """
CREATE SCHEMA bookings;
ALTER DATABASE postgres SET search_path = bookings, public;
-- a setting an application sets per session; it must never reach the snapshot on its own
ALTER DATABASE postgres SET "bookings.api_secret" = 'hunter2-do-not-export';

CREATE FUNCTION bookings.lang() RETURNS text LANGUAGE sql STABLE
    AS $$ SELECT current_setting('bookings.lang') $$;

CREATE TABLE bookings.airport_names (
    airport_code char(3) NOT NULL,
    lang text NOT NULL,
    name text NOT NULL,
    PRIMARY KEY (airport_code, lang)
);
CREATE VIEW bookings.airports AS
    SELECT n.airport_code, n.name FROM bookings.airport_names n WHERE n.lang = bookings.lang();

CREATE TABLE bookings.flights (
    flight_id bigint PRIMARY KEY,
    departure_airport char(3) NOT NULL,
    scheduled_departure timestamptz NOT NULL
);
CREATE INDEX flights_departure_idx ON bookings.flights (departure_airport, scheduled_departure);

INSERT INTO bookings.airport_names
SELECT 'A' || lpad(g::text, 2, '0'), l, 'Airport ' || g
FROM generate_series(1, 90) g, unnest(ARRAY['en', 'ru']) l;
INSERT INTO bookings.flights
SELECT g, 'A' || lpad((1 + g % 90)::text, 2, '0'), timestamptz '2025-06-01' + g * interval '1 minute'
FROM generate_series(1, 200000) g;
ANALYZE;
"""

CONFIG = {
    "version": 1,
    "snapshot": {"path": ".db-guard/snapshot", "max_age_days": 7},
    "large_relation_threshold": {"min_rows": 100000, "min_bytes": 50000000},
    "ceilings": {
        "max_estimated_rows": 50000,
        "max_estimated_bytes": 52428800,
        "max_planner_cost": 10000,
        "max_nested_loop_outer_rows": 1000,
    },
}

FLIGHTS = (
    "SELECT flight_id FROM flights WHERE departure_airport = $1 "
    "AND scheduled_departure >= $2::timestamptz AND scheduled_departure < $3::timestamptz"
)
AIRPORT = "SELECT name FROM airports WHERE airport_code = $1"


def write_config(path, **extra):
    path.write_text(yaml.safe_dump({**CONFIG, **extra}), encoding="utf-8")
    return path


@pytest.fixture(scope="module")
def exported(docker_required, tmp_path_factory):
    tag = engine.ensure_image()
    engine.remove_containers([SOURCE])
    run = engine.docker(["run", "-d", "--name", SOURCE, "-e", f"POSTGRES_PASSWORD={PASSWORD}", "-p", "127.0.0.1::5432", tag])
    assert run.returncode == 0, run.stderr
    project = tmp_path_factory.mktemp("searchpath")
    config_path = write_config(project / "db-guard.yaml")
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
        manifest = snapshot.export(dsn, project / ".db-guard" / "snapshot")
        yield config_path, manifest
    finally:
        engine.remove_containers([SOURCE])
        stop_project(config_path)


def check(config_path, *queries):
    payload = {"queries": [{"id": f"q{i}", "sql": sql} for i, sql in enumerate(queries)]}
    return run_check(config_path, json.dumps(payload))


# ---- search_path -----------------------------------------------------------------------


def test_snapshot_captures_the_database_search_path(exported):
    _, manifest = exported
    assert manifest["search_path"] == "bookings, public"


def test_no_other_database_setting_reaches_the_snapshot(exported):
    config_path, _ = exported
    snap_dir = config_path.parent / ".db-guard" / "snapshot"
    everything = "".join((snap_dir / f).read_text(encoding="utf-8") for f in ("schema.sql", "stats.sql", "manifest.json"))
    assert "hunter2" not in everything and "api_secret" not in everything


def test_unqualified_names_resolve_through_the_captured_search_path(exported):
    config_path, _ = exported
    write_config(config_path)
    report, code = check(config_path, FLIGHTS)
    assert report["verdict"] == "pass" and code == 0, report
    assert report["session_settings"] == {"search_path": "bookings, public"}
    assert report["results"][0]["plan_summary"]["root_node"] in ("Index Only Scan", "Index Scan", "Bitmap Heap Scan")

    # a migration's unqualified table lands in the first schema of the path, as on the source
    report, code = run_check(
        config_path,
        json.dumps(
            {
                "migrations": ["CREATE TABLE seats (flight_id bigint NOT NULL, seat_no text NOT NULL)"],
                "queries": [{"id": "q", "sql": "SELECT seat_no FROM bookings.seats WHERE flight_id = $1"}],
            }
        ),
    )
    assert report["verdict"] == "pass", report


def test_without_the_search_path_the_same_query_does_not_resolve(exported, tmp_path):
    """Proof that the setting, not luck, is what makes the unqualified name resolve."""
    config_path, _ = exported
    snap_dir = config_path.parent / ".db-guard" / "snapshot"
    original = (snap_dir / "manifest.json").read_text(encoding="utf-8")
    manifest = json.loads(original)
    manifest["search_path"] = None  # as a snapshot from db-guard 0.1 would be
    (snap_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    try:
        report, code = check(write_config(config_path), FLIGHTS)
        assert report["verdict"] == "blocked" and code == 2, report
        assert report["missing"][0]["code"] == "INVALID_SQL"
        assert 'relation "flights" does not exist' in report["missing"][0]["detail"]

        # declaring it in db-guard.yaml is the documented way to supply or override it
        report, code = check(write_config(config_path, session_settings={"search_path": "bookings"}), FLIGHTS)
        assert report["verdict"] == "pass", report
        assert report["session_settings"] == {"search_path": "bookings"}
    finally:
        (snap_dir / "manifest.json").write_text(original, encoding="utf-8")
        write_config(config_path)


def test_declared_search_path_overrides_the_captured_one(exported):
    config_path, _ = exported
    try:
        report, code = check(write_config(config_path, session_settings={"search_path": "public"}), FLIGHTS)
        assert report["verdict"] == "blocked" and 'relation "flights" does not exist' in report["missing"][0]["detail"]
    finally:
        write_config(config_path)


# ---- session_settings -------------------------------------------------------------------


def test_view_that_reads_a_custom_setting_needs_it_declared(exported):
    config_path, _ = exported
    write_config(config_path)
    report, code = check(config_path, AIRPORT)
    assert report["verdict"] == "blocked" and code == 2, report
    item = report["missing"][0]
    assert item["code"] == "INVALID_SQL" and "bookings.lang" in item["detail"]

    try:
        report, code = check(write_config(config_path, session_settings={"bookings.lang": "en"}), AIRPORT)
        assert report["verdict"] == "pass" and code == 0, report
        assert report["session_settings"] == {"search_path": "bookings, public", "bookings.lang": "en"}
        assert report["results"][0]["plan_summary"]["estimated_rows"] == 1
    finally:
        write_config(config_path)


def test_declared_setting_is_local_to_the_evaluation(exported):
    config_path, _ = exported
    try:
        check(write_config(config_path, session_settings={"bookings.lang": "en"}), AIRPORT)
    finally:
        write_config(config_path)
    # the next run, without the declaration, must not see a left-over value
    report, _ = check(config_path, AIRPORT)
    assert report["verdict"] == "blocked" and "bookings.lang" in report["missing"][0]["detail"]


@pytest.mark.parametrize(
    "settings,expected",
    [
        ({"enable_seqscan": "off"}, "planner setting"),
        ({"random_page_cost": "0.01"}, "planner setting"),
        ({"bookings.lang": "en", "work_mem": "10GB"}, "planner setting"),
        ({"statement_timeout": "0"}, "only search_path and custom"),
        ({"db_guard.hook": "off"}, "reserved"),
    ],
)
def test_forbidden_settings_in_session_settings_block_the_gate(exported, settings, expected):
    config_path, _ = exported
    try:
        report, code = check(write_config(config_path, session_settings=settings), FLIGHTS)
    finally:
        write_config(config_path)
    assert report["verdict"] == "blocked" and code == 2, report
    item = report["missing"][0]
    assert item["code"] == "CONFIG_INVALID" and item["agent_fixable"] is False
    assert expected in item["detail"]


def test_agent_still_cannot_set_planner_settings_when_session_settings_exist(exported):
    config_path, _ = exported
    try:
        write_config(config_path, session_settings={"bookings.lang": "en"})
        report, code = run_check(
            config_path,
            json.dumps({"migrations": ["SET enable_seqscan = off"], "queries": [{"id": "q", "sql": AIRPORT}]}),
        )
    finally:
        write_config(config_path)
    assert code == 1
    assert any(c["name"] == "planner_guc_override" and not c["pass"] for c in report["migrations"][0]["checks"])
