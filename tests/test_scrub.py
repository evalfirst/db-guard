"""PII gate unit tests (no Docker needed)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from db_guard import scrub, snapshot
from db_guard.config import build_manifest

from .conftest import SAMPLE

REL = "SELECT pg_catalog.pg_restore_relation_stats('schemaname', 'public', 'relname', 't', 'relpages', 10::integer, 'reltuples', 1000::real, 'relallvisible', 0::integer);"
ATT = "SELECT pg_catalog.pg_restore_attribute_stats('schemaname', 'public', 'relname', 't', 'attname', 'c', 'inherited', false, 'null_frac', 0.1::real, 'avg_width', 8::integer, 'n_distinct', -1::real, 'correlation', 0.5::real);"


def test_sample_snapshot_is_clean():
    violations, parsed = scrub.verify_stats_sql((SAMPLE / "stats.sql").read_text(encoding="utf-8"))
    assert violations == []
    assert len(parsed.relations) == 16 and len(parsed.attributes) == 21
    assert scrub.verify_schema_sql((SAMPLE / "schema.sql").read_text(encoding="utf-8")) == []


def test_whitelisted_statements_parse():
    violations, parsed = scrub.verify_stats_sql(f"{scrub.STATS_HEADER}\n{REL}\n{ATT}\n")
    assert violations == []
    assert parsed.relations[0].reltuples == 1000 and parsed.attributes[0].values["n_distinct"] == -1


@pytest.mark.parametrize("field", sorted(scrub.FORBIDDEN_STATS))
def test_every_value_bearing_statistic_is_refused(field):
    line = ATT.replace("'null_frac', 0.1::real", f"'{field}', '{{a,b}}'::text, 'null_frac', 0.1::real")
    violations, parsed = scrub.verify_stats_sql(line)
    assert violations and field in violations[0]
    assert parsed.statements == []


@pytest.mark.parametrize(
    "line",
    [
        "INSERT INTO users VALUES (1, 'alice@example.com');",
        "-- alice@example.com",
        "SELECT 1;",
        ATT.replace("0.1::real", "'0.1'::real"),  # string where a number is required
        ATT.replace("'null_frac', 0.1::real", "'comment', 'alice@example.com'"),  # unknown argument
        ATT.replace("0.1::real", "(SELECT 1)::real"),  # expression
        ATT.replace(");", "); SELECT 2;"),  # trailing statement
        ATT.replace("8::integer", "8.5::integer"),
        REL.replace("'relpages'", "'relpages', 1::integer, 'relpages'"),  # duplicate argument
        REL.replace("pg_catalog.pg_restore_relation_stats", "pg_catalog.pg_restore_relation_stats_x"),
        "COPY public.users FROM stdin;",
    ],
)
def test_anything_outside_the_whitelist_is_refused(line):
    violations, parsed = scrub.verify_stats_sql(line)
    assert violations, line
    assert parsed.statements == []


def test_schema_gate_refuses_rows_and_statistics():
    assert scrub.verify_schema_sql("CREATE TABLE t (id int);\nCOPY public.t (id) FROM stdin;\n1\n\\.\n")
    assert scrub.verify_schema_sql("INSERT INTO t VALUES (1);")
    assert scrub.verify_schema_sql(REL)
    assert scrub.verify_schema_sql("CREATE TABLE t (id int);") == []


def test_manifest_cannot_be_built_from_poisoned_stats():
    poisoned = ATT.replace("'null_frac', 0.1::real", "'histogram_bounds', '{1,2,3}'::text")
    with pytest.raises(ValueError, match="PII-scrub"):
        build_manifest("CREATE TABLE t (c int);", poisoned, server_version="16", server_version_num=160000)


def test_exporter_lines_round_trip_through_the_gate():
    lines = [
        snapshot.relation_line("public", "it's", 537109, 2.1e6, 5),
        snapshot.attribute_line("my schema", 'we"ird', "col", True, 0.0, 16, -0.98, None),
        snapshot.attribute_line("public", "t", "c", False, None, None, 1e12, -0.5),
    ]
    violations, parsed = scrub.verify_stats_sql("\n".join(lines))
    assert violations == []
    assert parsed.relations[0].name == "it's" and parsed.relations[0].reltuples == 2_100_000
    assert parsed.attributes[0].inherited is True and "correlation" not in parsed.attributes[0].values


def test_snapshot_module_only_sends_fixed_catalog_queries():
    """Static proof for "never SELECTs user rows": one execute(), fed only from QUERIES."""
    source = Path(snapshot.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    executes = [
        n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("execute", "executemany", "copy")
    ]
    assert len(executes) == 1
    arg = executes[0].args[0]
    assert isinstance(arg, ast.Subscript) and arg.value.id == "QUERIES"

    forbidden = scrub.FORBIDDEN_STATS
    for name, sql in snapshot.QUERIES.items():
        assert not any(f in sql for f in forbidden), name
        # every relation referenced is a system catalog or a TimescaleDB information view
        import re

        for ref in re.findall(r"(?:FROM|JOIN)\s+([\w.]+)", sql):
            assert ref.startswith(("pg_catalog.", "timescaledb_information.")), (name, ref)
