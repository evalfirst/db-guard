"""Policy and manifest validation for search_path and session_settings (no Docker)."""

from __future__ import annotations

import pytest
import yaml

from db_guard import snapshot
from db_guard.config import (
    FORBIDDEN_GUCS,
    Manifest,
    build_manifest,
    check_session_setting,
    load_config,
    valid_search_path,
)
from db_guard.report import Blocked

from .conftest import ROOT


@pytest.mark.parametrize(
    "value",
    ["public", "bookings, public", '"$user", public', "$user,public", 'app, "My Schema", public', "a,b,c", "schéma, public"],
)
def test_plain_search_paths_are_accepted(value):
    assert valid_search_path(value)


@pytest.mark.parametrize(
    "value",
    ["", " ", "a,,b", "a; DROP TABLE x", "public, 'x'", "a b", "public)", "1abc", 'a, "b"c"', "pg_catalog, $other", "a\nb"],
)
def test_anything_else_is_not_a_search_path(value):
    assert not valid_search_path(value)


@pytest.mark.parametrize(
    "name,value",
    [("bookings.lang", "en"), ("app.tenant_id", "42"), ("app.flags.beta", "on"), ("search_path", "bookings, public"), ("SEARCH_PATH", "app")],
)
def test_allowed_session_settings(name, value):
    assert check_session_setting(name, value) is None


@pytest.mark.parametrize("name", sorted(FORBIDDEN_GUCS))
def test_every_planner_setting_is_refused(name):
    problem = check_session_setting(name, "off")
    assert problem and "planner setting" in problem
    assert check_session_setting(name.upper(), "off"), "the check must not be case-sensitive"


@pytest.mark.parametrize(
    "name,value,why",
    [
        ("statement_timeout", "0", "server setting"),
        ("session_authorization", "postgres", "server setting"),
        ("role", "postgres", "server setting"),
        ("default_transaction_read_only", "off", "server setting"),
        ("row_security", "off", "server setting"),
        ("db_guard.hook", "off", "reserved"),
        ("search_path", "public; SET role postgres", "search_path must be"),
        ("app.x", "v" * 1001, "too long"),
        ("app. x", "1", "server setting"),
        ("app.x; y", "1", "server setting"),
    ],
)
def test_refused_session_settings(name, value, why):
    assert why in check_session_setting(name, value)


def _config(tmp_path, extra: dict):
    doc = yaml.safe_load((ROOT / "examples" / "db-guard.yaml").read_text(encoding="utf-8"))
    doc.update(extra)
    path = tmp_path / "db-guard.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return path


def test_config_accepts_declared_session_settings(tmp_path):
    cfg = load_config(_config(tmp_path, {"session_settings": {"bookings.lang": "en", "search_path": "bookings, public"}}))
    assert cfg.session_settings == {"bookings.lang": "en", "search_path": "bookings, public"}
    assert load_config(_config(tmp_path, {})).session_settings == {}


@pytest.mark.parametrize(
    "settings,expected",
    [
        ({"enable_seqscan": "off"}, "planner setting"),
        ({"bookings.lang": "en", "random_page_cost": "0.01"}, "planner setting"),
        ({"work_mem": "10GB"}, "planner setting"),
        ({"statement_timeout": "0"}, "only search_path and custom"),
        ({"search_path": "x'; --"}, "search_path must be"),
        ({"bookings.lang": 5}, "valid string"),
    ],
)
def test_config_rejects_other_session_settings(tmp_path, settings, expected):
    with pytest.raises(Blocked) as err:
        load_config(_config(tmp_path, {"session_settings": settings}))
    item = err.value.items[0]
    assert item.code == "CONFIG_INVALID" and "session_settings" in item.detail and expected in item.detail


def test_manifest_search_path_is_validated_and_optional():
    stats = snapshot.relation_line("public", "t", 10, 100, 10) + "\n"
    kwargs = dict(server_version="16", server_version_num=160000)
    manifest = build_manifest("CREATE TABLE t (id int);", stats, search_path="bookings, public", **kwargs)
    assert manifest["search_path"] == "bookings, public"
    assert build_manifest("CREATE TABLE t (id int);", stats, **kwargs)["search_path"] is None

    with pytest.raises(Exception, match="search_path"):
        build_manifest("CREATE TABLE t (id int);", stats, search_path="public; DROP", **kwargs)
    # a manifest written before the field existed still loads
    del manifest["search_path"]
    assert Manifest.model_validate(manifest).search_path is None


def test_snapshot_reads_search_path_and_nothing_else_from_settings():
    assert snapshot.QUERIES["search_path"] == "SELECT pg_catalog.current_setting('search_path')"
    sql = " ".join(snapshot.QUERIES.values())
    # custom settings stored per database or role can hold secrets; they are never read
    assert "pg_db_role_setting" not in sql and "setconfig" not in sql and "pg_file_settings" not in sql
