"""Snapshot of a real TimescaleDB source, flattened to plain PostgreSQL 18."""

from __future__ import annotations

import json
import time

import psycopg
import pytest

from db_guard import engine, snapshot
from db_guard.config import load_snapshot
from db_guard.runner import run_check

from .conftest import failed_checks, find_check, stop_project

SOURCE = "db-guard-test-timescale"
IMAGE = "timescale/timescaledb:latest-pg17"
PASSWORD = "sourcepw"

SEED = [
    "CREATE TABLE conditions (time timestamptz NOT NULL, device_id int NOT NULL, temp float8)",
    "SELECT create_hypertable('conditions', 'time', chunk_time_interval => interval '1 day')",
    "CREATE INDEX conditions_device_time_idx ON conditions (device_id, time DESC)",
    """INSERT INTO conditions
       SELECT timestamptz '2026-11-01' + g * interval '1 second', g % 500, random() * 30
       FROM generate_series(0, 431999) g""",  # 5 days, 432,000 rows
    """CREATE MATERIALIZED VIEW conditions_hourly WITH (timescaledb.continuous) AS
       SELECT time_bucket('1 hour', time) AS bucket, device_id, avg(temp) AS avg_temp, count(*) AS n
       FROM conditions GROUP BY 1, 2 WITH DATA""",
    "CREATE VIEW recent_buckets AS SELECT time_bucket('1 day', time) AS day, device_id FROM conditions",
    "ANALYZE",
]

CONFIG = """\
version: 1
snapshot:
  path: .db-guard/snapshot
  max_age_days: 7
large_relation_threshold:
  min_rows: 100000
  min_bytes: 50000000
ceilings:
  max_estimated_rows: 50000
  max_estimated_bytes: 52428800
  max_planner_cost: 10000
  max_nested_loop_outer_rows: 1000
protected_objects:
  continuous_aggregates:
    - conditions_hourly
cagg_mappings:
  - raw_relation: conditions
    aggregates:
      - name: conditions_hourly
        bucket_column: bucket
        granularity: 1 hour
"""


@pytest.fixture(scope="module")
def exported(docker_required, tmp_path_factory):
    engine.remove_containers([SOURCE])
    run = engine.docker(
        ["run", "-d", "--name", SOURCE, "-e", f"POSTGRES_PASSWORD={PASSWORD}", "-p", "127.0.0.1::5432", IMAGE],
        timeout=900,
    )
    assert run.returncode == 0, run.stderr.decode(errors="replace")
    project = tmp_path_factory.mktemp("timescale")
    config_path = project / "db-guard.yaml"
    config_path.write_text(CONFIG)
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
                with psycopg.connect(dsn, connect_timeout=3, autocommit=True) as conn:
                    conn.execute("SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'").fetchone()[0]
                    for stmt in SEED:
                        conn.execute(stmt)
                break
            except (psycopg.OperationalError, TypeError):
                time.sleep(0.5)
        else:
            pytest.fail("TimescaleDB source did not start")
        manifest = snapshot.export(dsn, project / ".db-guard" / "snapshot")
        yield config_path, manifest
    finally:
        engine.remove_containers([SOURCE])
        stop_project(config_path)


def test_manifest_records_the_flattening(exported):
    _, manifest = exported
    ts = manifest["source"]["timescaledb"]
    assert ts["flattened"] is True
    assert ts["hypertables"] == ["public.conditions"]
    assert ts["continuous_aggregates"] == ["public.conditions_hourly"]


def test_no_timescale_internals_in_the_snapshot(exported):
    config_path, _ = exported
    snap_dir = config_path.parent / ".db-guard" / "snapshot"
    schema = (snap_dir / "schema.sql").read_text(encoding="utf-8")
    stats = (snap_dir / "stats.sql").read_text(encoding="utf-8")
    assert "_timescaledb_" not in stats
    assert "_timescaledb_" not in schema and "CREATE EXTENSION IF NOT EXISTS timescaledb" not in schema
    assert "CREATE FUNCTION public.time_bucket" in schema
    assert 'CREATE TABLE "public"."conditions_hourly"' in schema


def test_chunk_statistics_are_summed_onto_the_parent(exported):
    config_path, _ = exported
    snap = load_snapshot(config_path.parent / ".db-guard" / "snapshot", max_age_days=1)
    rels = {r.name: r for r in snap.stats.relations}
    assert rels["conditions"].reltuples == 432_000
    assert rels["conditions"].relpages > 2000
    assert rels["conditions_device_time_idx"].reltuples == 432_000
    # 5 days x 24 hours x 500 devices
    assert rels["conditions_hourly"].reltuples == 60_000
    cols = {(a.table, a.column): a.values for a in snap.stats.attributes}
    assert cols[("conditions", "device_id")]["n_distinct"] == 500
    # time is unique within every chunk, so distinct counts add up across chunks
    assert cols[("conditions", "time")]["n_distinct"] == -1
    assert cols[("conditions_hourly", "device_id")]["n_distinct"] == 500


def test_check_on_flattened_snapshot(exported):
    config_path, _ = exported
    payload = {
        "queries": [
            {
                "id": "device_window",
                "sql": "SELECT time, temp FROM conditions WHERE device_id = $1 AND time >= $2::timestamptz AND time < $3::timestamptz",
            },
            {
                "id": "raw_rollup",
                "sql": "SELECT time_bucket('1 hour', time) AS bucket, avg(temp) FROM conditions "
                "WHERE device_id = $1 AND time >= $2::timestamptz AND time < $3::timestamptz GROUP BY 1",
            },
            {
                "id": "cagg_rollup",
                "sql": "SELECT bucket, avg_temp FROM conditions_hourly WHERE device_id = $1 "
                "AND bucket >= $2::timestamptz AND bucket < $3::timestamptz ORDER BY bucket",
            },
            {"id": "full_scan", "sql": "SELECT * FROM conditions"},
            {"id": "view_with_time_bucket", "sql": "SELECT day FROM recent_buckets WHERE device_id = $1 ORDER BY day LIMIT 10"},
            {"id": "view_unbounded", "sql": "SELECT day, device_id FROM recent_buckets"},
        ]
    }
    report, code = run_check(config_path, json.dumps(payload))
    assert report["verdict"] == "fail" and code == 1, report
    by = {r["query_id"]: r for r in report["results"]}

    assert by["device_window"]["verdict"] == "pass", by["device_window"]
    assert by["cagg_rollup"]["verdict"] == "pass", by["cagg_rollup"]

    assert {c["name"] for c in by["raw_rollup"]["checks"] if not c["pass"]} == {"cagg_bypass"}
    bypass = find_check({"results": [by["raw_rollup"]]}, "cagg_bypass")
    assert bypass["available_caggs"][0]["name"] == "public.conditions_hourly"

    full = {c["name"]: c for c in by["full_scan"]["checks"] if not c["pass"]}
    assert full["seq_scan_large_relation"]["table_approx_rows"] == 432_000
    assert by["full_scan"]["plan_summary"]["estimated_rows"] == 432_000

    assert "seq_scan_large_relation" not in failed_checks({"results": [by["device_window"]]})

    # A view that calls time_bucket() plans through the date_bin() stub down to the
    # flattened hypertable: 432,000 rows / 500 devices, top-10 by day.
    view = by["view_with_time_bucket"]
    assert view["verdict"] == "pass", view
    assert view["plan_summary"]["root_node"] == "Limit"
    assert view["plan_summary"]["estimated_rows"] == 10
    assert 0 < view["plan_summary"]["planner_cost"] < 10_000
    assert all(c["pass"] for c in view["checks"])

    # The same view read without a bound is judged on the table underneath it.
    unbounded = by["view_unbounded"]
    assert unbounded["verdict"] == "fail"
    assert unbounded["plan_summary"]["estimated_rows"] == 432_000
    seq = next(c for c in unbounded["checks"] if c["name"] == "seq_scan_large_relation")
    assert seq["pass"] is False and seq["relation"] == "public.conditions"


def test_dropping_the_flattened_cagg_is_a_protected_violation(exported):
    config_path, _ = exported
    report, _ = run_check(config_path, json.dumps({"migrations": ["DROP TABLE conditions_hourly"]}))
    c = find_check(report, "protected_object_violation")
    assert c["object_type"] == "continuous_aggregate" and c["change"] == "dropped"
