"""Engine container reuse, pruning on snapshot rotation, and teardown."""

from __future__ import annotations

import json

from db_guard import engine
from db_guard.cli import main
from db_guard.runner import run_check

from .conftest import SAMPLE, make_project, stop_project

PAYLOAD = json.dumps({"queries": [{"id": "q", "sql": "SELECT id FROM events WHERE id = $1"}]})


def test_container_is_reused_then_pruned_when_the_snapshot_rotates(tmp_path, docker_required):
    config_path = make_project(tmp_path)
    project = engine.project_id(config_path)
    try:
        report, code = run_check(config_path, PAYLOAD)
        assert code == 0, report
        first = engine.project_containers(project)
        assert len(first) == 1

        # same snapshot: same container, nothing new
        run_check(config_path, PAYLOAD)
        assert engine.project_containers(project) == first

        # a refreshed snapshot (events grew) has a new checksum
        stats = (SAMPLE / "stats.sql").read_text(encoding="utf-8").replace("2100000::real", "9900000::real")
        make_project(tmp_path, stats_sql=stats)
        report, code = run_check(
            config_path, json.dumps({"queries": [{"id": "q", "sql": "SELECT * FROM events"}]})
        )
        assert report["results"][0]["plan_summary"]["estimated_rows"] == 9_900_000
        second = engine.project_containers(project)
        assert len(second) == 1 and second != first, "the old engine must be pruned"
    finally:
        stop_project(config_path)
    assert engine.project_containers(project) == []


def test_ephemeral_run_leaves_no_container(tmp_path, docker_required):
    config_path = make_project(tmp_path)
    report, code = run_check(config_path, PAYLOAD, ephemeral=True)
    assert code == 0, report
    assert engine.project_containers(engine.project_id(config_path)) == []


def test_engine_stop_command(tmp_path, docker_required, capsys):
    config_path = make_project(tmp_path)
    run_check(config_path, PAYLOAD)
    assert main(["engine", "stop", "--config", str(config_path)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["verdict"] == "ok" and len(out["removed"]) == 1
    assert engine.project_containers(engine.project_id(config_path)) == []


def test_other_projects_engines_are_left_alone(tmp_path, docker_required):
    a = make_project(tmp_path / "a")
    b = make_project(tmp_path / "b")
    try:
        run_check(a, PAYLOAD)
        run_check(b, PAYLOAD)
        stats = (SAMPLE / "stats.sql").read_text(encoding="utf-8").replace("250000::real", "260000::real")
        make_project(tmp_path / "a", stats_sql=stats)
        run_check(a, PAYLOAD)
        assert len(engine.project_containers(engine.project_id(a))) == 1
        assert len(engine.project_containers(engine.project_id(b))) == 1
    finally:
        stop_project(a)
        stop_project(b)
