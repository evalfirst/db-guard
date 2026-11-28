from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path

import pytest

from db_guard import engine
from db_guard.config import build_manifest, write_snapshot
from db_guard.runner import run_check

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "examples" / "sample-snapshot"


def make_project(
    directory: Path,
    *,
    now: datetime | None = None,
    stats_sql: str | None = None,
    planner_settings: dict[str, str] | None = None,
) -> Path:
    """Copy the example policy and a freshly stamped sample snapshot into `directory`."""
    directory.mkdir(parents=True, exist_ok=True)
    shutil.copy(ROOT / "examples" / "db-guard.yaml", directory / "db-guard.yaml")
    schema_sql = (SAMPLE / "schema.sql").read_bytes().decode("utf-8")
    stats_sql = stats_sql if stats_sql is not None else (SAMPLE / "stats.sql").read_bytes().decode("utf-8")
    manifest = build_manifest(
        schema_sql,
        stats_sql,
        server_version="16.4 (synthetic)",
        server_version_num=160004,
        planner_settings=planner_settings,
        now=now,
    )
    write_snapshot(directory / ".db-guard" / "snapshot", schema_sql, stats_sql, manifest)
    return directory / "db-guard.yaml"


def stop_project(config_path: Path) -> None:
    engine.remove_containers(engine.project_containers(engine.project_id(config_path)))


@pytest.fixture(scope="session")
def docker_required():
    # The gate has no fallback, so neither does its test suite.
    if not engine.docker_available():
        pytest.fail("Docker daemon is not running; db-guard's engine tests cannot run without it.")


@pytest.fixture(scope="session")
def project(tmp_path_factory, docker_required) -> Path:
    config_path = make_project(tmp_path_factory.mktemp("project"))
    yield config_path
    stop_project(config_path)


@pytest.fixture(scope="session")
def check(project):
    def run(payload: dict) -> tuple[dict, int]:
        return run_check(project, json.dumps(payload))

    return run


def failed_checks(report: dict) -> set[str]:
    names = set()
    for entry in report.get("results", []) + report.get("migrations", []):
        names |= {c["name"] for c in entry["checks"] if not c["pass"]}
    return names


def find_check(report: dict, name: str) -> dict:
    for entry in report.get("results", []) + report.get("migrations", []):
        for c in entry["checks"]:
            if c["name"] == name and not c["pass"]:
                return c
    raise AssertionError(f"no failing {name} check in report")
