"""Fail-closed behaviour: every missing or broken prerequisite returns `blocked`."""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta, timezone

import pytest

from db_guard.cli import main
from db_guard.runner import run_check

from .conftest import ROOT, SAMPLE, make_project, stop_project

PAYLOAD = json.dumps({"queries": [{"id": "q", "sql": "SELECT id FROM events WHERE id = $1"}]})


def codes(report: dict) -> list[str]:
    return [m["code"] for m in report["missing"]]


def assert_blocked(report: dict, code: int, expected: str) -> dict:
    assert report["verdict"] == "blocked" and code == 2, report
    assert expected in codes(report), report
    item = next(m for m in report["missing"] if m["code"] == expected)
    assert item["detail"] and item["user_action"]
    return item


# ---- the five PRD blocked cases -------------------------------------------------


def test_blocked_missing_config(tmp_path):
    report, code = run_check(tmp_path / "db-guard.yaml", PAYLOAD)
    assert_blocked(report, code, "CONFIG_MISSING")


def test_blocked_missing_snapshot(tmp_path):
    shutil.copy(ROOT / "examples" / "db-guard.yaml", tmp_path / "db-guard.yaml")
    report, code = run_check(tmp_path / "db-guard.yaml", PAYLOAD)
    item = assert_blocked(report, code, "SNAPSHOT_MISSING")
    assert "db-guard snapshot --dsn" in item["user_action"]


def test_blocked_stale_snapshot(tmp_path):
    old = datetime.now(timezone.utc) - timedelta(days=8)
    config_path = make_project(tmp_path, now=old)
    report, code = run_check(config_path, PAYLOAD)
    item = assert_blocked(report, code, "SNAPSHOT_STALE")
    assert "8.0 days" in item["detail"]


def test_blocked_poisoned_snapshot_with_most_common_vals(tmp_path):
    config_path = make_project(tmp_path)
    stats = tmp_path / ".db-guard" / "snapshot" / "stats.sql"
    poisoned = stats.read_text(encoding="utf-8").replace(
        "'attname', 'email', 'inherited', false,",
        "'attname', 'email', 'inherited', false, 'most_common_vals', '{alice@example.com,bob@example.com}'::text,",
    )
    assert "most_common_vals" in poisoned
    stats.write_bytes(poisoned.encode("utf-8"))
    report, code = run_check(config_path, PAYLOAD)
    item = assert_blocked(report, code, "SNAPSHOT_POISONED")
    assert "most_common_vals" in item["detail"]
    # the values themselves are never echoed back
    assert "alice@example.com" not in json.dumps(report)


def test_blocked_invalid_placeholder(check):
    report, code = check({"queries": [{"id": "by_org", "sql": "SELECT id FROM events WHERE org_slug = ?"}]})
    item = assert_blocked(report, code, "INVALID_SQL")
    assert "by_org" in item["detail"]
    assert "$1" in item["user_action"]
    assert item["agent_fixable"] is True


# ---- further fail-closed paths --------------------------------------------------


@pytest.mark.parametrize("sql", ["SELECT id FROM events WHERE org_slug = %s", "SELECT id FROM events WHERE org_slug = :slug"])
def test_blocked_other_driver_placeholders(check, sql):
    report, code = check({"queries": [{"id": "q", "sql": sql}]})
    assert_blocked(report, code, "INVALID_SQL")


def test_blocked_unknown_table_and_column(check):
    report, code = check(
        {
            "queries": [
                {"id": "a", "sql": "SELECT * FROM no_such_table WHERE id = $1"},
                {"id": "b", "sql": "SELECT no_such_column FROM events WHERE id = $1"},
            ]
        }
    )
    assert report["verdict"] == "blocked" and code == 2
    details = " ".join(m["detail"] for m in report["missing"])
    assert "no_such_table" in details and "no_such_column" in details


def test_blocked_syntax_error_and_multiple_statements(check):
    report, code = check({"queries": [{"id": "q", "sql": "SELEC id FROM events"}]})
    assert_blocked(report, code, "INVALID_SQL")
    report, code = check({"queries": [{"id": "q", "sql": "SELECT 1; SELECT 2"}]})
    assert_blocked(report, code, "INVALID_SQL")


def test_blocked_no_input(project):
    for text in (None, "", '{"migrations": [], "queries": []}'):
        report, code = run_check(project, text)
        assert_blocked(report, code, "NO_INPUT")


def test_blocked_malformed_input(project):
    report, code = run_check(project, '{"queries": [{"sql": "SELECT 1"}]}')
    assert_blocked(report, code, "INPUT_INVALID")
    report, code = run_check(project, "not json")
    assert_blocked(report, code, "INPUT_INVALID")


def test_blocked_transaction_control(check):
    for stmt in ("COMMIT", "ROLLBACK", "BEGIN"):
        report, code = check({"migrations": [stmt, "DROP INDEX events_ts_idx"]})
        assert_blocked(report, code, "INVALID_SQL")


def test_blocked_invalid_config(tmp_path):
    config_path = make_project(tmp_path)
    config_path.write_text(config_path.read_text().replace("max_planner_cost: 10000", "max_planner_cost: lots"))
    report, code = run_check(config_path, PAYLOAD)
    assert_blocked(report, code, "CONFIG_INVALID")
    config_path.write_text((ROOT / "examples" / "db-guard.yaml").read_text() + "\nfallback_mode: heuristic\n")
    report, code = run_check(config_path, PAYLOAD)
    assert_blocked(report, code, "CONFIG_INVALID")


def test_blocked_snapshot_file_missing_or_tampered(tmp_path):
    config_path = make_project(tmp_path)
    snap = tmp_path / ".db-guard" / "snapshot"
    schema = snap / "schema.sql"
    schema.write_bytes(schema.read_bytes() + b"\nCREATE TABLE public.extra (id int);\n")
    report, code = run_check(config_path, PAYLOAD)
    assert_blocked(report, code, "SNAPSHOT_CORRUPT")
    (snap / "stats.sql").unlink()
    report, code = run_check(config_path, PAYLOAD)
    item = assert_blocked(report, code, "SNAPSHOT_MISSING")
    assert "stats.sql" in item["detail"]


def test_blocked_runtime_unavailable(tmp_path, monkeypatch):
    config_path = make_project(tmp_path)
    monkeypatch.setenv("DB_GUARD_DOCKER", "db-guard-no-such-docker-binary")
    report, code = run_check(config_path, PAYLOAD)
    assert_blocked(report, code, "POSTGRES_RUNTIME_UNAVAILABLE")


def test_all_missing_prerequisites_are_reported_together(tmp_path, monkeypatch):
    shutil.copy(ROOT / "examples" / "db-guard.yaml", tmp_path / "db-guard.yaml")
    monkeypatch.setenv("DB_GUARD_DOCKER", "db-guard-no-such-docker-binary")
    report, code = run_check(tmp_path / "db-guard.yaml", PAYLOAD)
    assert code == 2 and report["reason"] == "missing_prerequisites"
    assert codes(report) == ["SNAPSHOT_MISSING", "POSTGRES_RUNTIME_UNAVAILABLE"]


def test_blocked_config_names_object_absent_from_snapshot(tmp_path, docker_required):
    config_path = make_project(tmp_path)
    config_path.write_text(config_path.read_text().replace("- events_ts_idx", "- events_missing_idx"))
    try:
        report, code = run_check(config_path, PAYLOAD)
        item = assert_blocked(report, code, "CONFIG_OBJECT_NOT_IN_SNAPSHOT")
        assert "events_missing_idx" in item["detail"]
    finally:
        stop_project(config_path)


def test_cli_exit_codes_and_json(tmp_path, capsys):
    assert main(["check", "--config", str(tmp_path / "db-guard.yaml"), "--input", str(tmp_path / "nope.json")]) == 2
    assert json.loads(capsys.readouterr().out)["verdict"] == "blocked"
    assert main(["verify-snapshot", "--snapshot", str(SAMPLE), "--max-age-days", "36500"]) == 0
    assert json.loads(capsys.readouterr().out)["verdict"] == "ok"
