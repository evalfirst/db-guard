"""Exporter unit tests (no Docker, no database)."""

from __future__ import annotations

from collections import defaultdict

import psycopg
import pytest

from db_guard import scrub, snapshot
from db_guard.config import Manifest, build_manifest

# ---- DSN options ---------------------------------------------------------------------

OURS = "-c default_transaction_read_only=on -c lock_timeout=5000"


@pytest.mark.parametrize(
    "dsn,expected",
    [
        ("postgresql://u:p@host/db", OURS),
        ("host=h dbname=d user=u", OURS),
        # Neon routes on this parameter; losing it breaks the connection
        ("postgresql://u:p@host/db?options=endpoint%3Dep-cool-darkness-123456", "endpoint=ep-cool-darkness-123456 " + OURS),
        ("postgresql://u:p@host/db?sslmode=require&options=-c%20search_path%3Dapp", "-c search_path=app " + OURS),
        ("host=h dbname=d options='-c statement_timeout=30000 -c application_name=snap'",
         "-c statement_timeout=30000 -c application_name=snap " + OURS),
    ],
)  # fmt: skip
def test_existing_dsn_options_are_preserved(dsn, expected):
    assert snapshot.session_options(dsn, 5000) == expected


def test_db_guard_options_come_last_so_they_win():
    # a DSN that tries to make the session writable or to wait forever on locks
    opts = snapshot.session_options(
        "postgresql://u@h/db?options=-c%20default_transaction_read_only%3Doff%20-c%20lock_timeout%3D0", 750
    )
    assert opts.endswith("-c default_transaction_read_only=on -c lock_timeout=750")
    assert opts.index("default_transaction_read_only=off") < opts.index("default_transaction_read_only=on")


def test_export_passes_the_combined_options_to_the_connection(monkeypatch, tmp_path):
    seen = {}

    def fake_connect(dsn, **kwargs):
        seen["dsn"], seen["kwargs"] = dsn, kwargs
        raise psycopg.OperationalError("stop here")

    monkeypatch.setattr(snapshot.psycopg, "connect", fake_connect)
    dsn = "postgresql://u:p@host/db?options=endpoint%3Dep-cool-darkness-123456"
    with pytest.raises(Exception) as err:
        snapshot.export(dsn, tmp_path / "s", lock_wait_timeout_ms=1234)
    assert err.value.items[0].code == "SOURCE_UNREACHABLE"
    assert seen["dsn"] == dsn
    assert seen["kwargs"]["options"] == (
        "endpoint=ep-cool-darkness-123456 -c default_transaction_read_only=on -c lock_timeout=1234"
    )


# ---- roles -----------------------------------------------------------------------------

DUMP = """
CREATE TABLE public.customers (id bigint NOT NULL);
CREATE POLICY customers_read ON public.customers FOR SELECT TO app_reader USING (true);
CREATE POLICY tenant ON public.customers TO "Tenant Role", reporting USING ((id > 0));
"""


def test_only_roles_named_in_the_dumped_schema_get_a_stub():
    candidates = ["app_reader", "Tenant Role", "reporting", "app", "alice.smith", "customers", "orphan_policy_role"]
    # "app" is a prefix of app_reader and "customers" is a table name used unquoted;
    # a role is kept only where its whole name appears.
    kept = snapshot.referenced_roles(candidates, DUMP)
    assert kept == ["app_reader", "Tenant Role", "reporting", "customers"]
    assert snapshot.referenced_roles(["alice.smith", "bob"], DUMP) == []


def test_role_query_reads_policy_roles_only():
    sql = snapshot.QUERIES["policy_roles"]
    assert "pg_catalog.pg_policy" in sql and "polroles" in sql
    assert "roles" not in snapshot.QUERIES, "the all-roles query must be gone"


# ---- TimescaleDB flattening -------------------------------------------------------------

# relation rows: (oid, schema, name, relkind, relpages, reltuples, relallvisible)
INT = "_timescaledb_internal"


def flatten(relations, col_stats, *, hypertables=(), caggs=(), inherits=(), indexes=(), view_columns=None):
    rel_by_name = {(r[1], r[2]): r for r in relations}
    rel_by_oid = {r[0]: r for r in relations}
    rel_stats, never = {}, set()
    for _oid, schema, name, kind, pages, tuples, allvis in relations:
        if kind not in "rmi":
            continue
        if tuples < 0:
            if kind in "rm":
                never.add((schema, name))
            continue
        rel_stats[(schema, name)] = [pages, tuples, allvis]
    att_stats = {(s, t, a, inh): vals for s, t, a, inh, *vals in col_stats}
    att_stats = {k: tuple(v) for k, v in att_stats.items()}
    ddl: list[str] = []
    info = snapshot._flatten_timescale(
        list(hypertables), list(inherits), list(caggs), rel_by_name, rel_by_oid, list(indexes),
        view_columns or defaultdict(list), rel_stats, att_stats, ddl, never,
    )  # fmt: skip
    return info, rel_stats, att_stats, ddl, never


def test_cagg_statistics_are_limited_to_the_view_columns():
    relations = [
        (10, "public", "metrics_hourly", "v", 0, -1, 0),
        (20, INT, "_materialized_hypertable_2", "r", 0, 0, 0),
        (21, INT, "_hyper_2_1_chunk", "r", 100, 5000.0, 100),
        (22, INT, "_hyper_2_2_chunk", "r", 60, 3000.0, 60),
    ]
    stat = (0.0, 8, -1.0, 0.9)
    col_stats = []
    for chunk in ("_hyper_2_1_chunk", "_hyper_2_2_chunk"):
        col_stats += [
            (INT, chunk, "bucket", False, *stat),
            (INT, chunk, "device_id", False, 0.0, 4, 500.0, 0.1),
            # internal columns of the materialization that the user-facing view does not expose
            (INT, chunk, "agg_3_3", False, 0.0, 64, -1.0, 0.0),
            (INT, chunk, "chunk_id", False, 0.0, 4, 1.0, 1.0),
        ]
    info, rel_stats, att_stats, ddl, _ = flatten(
        relations,
        col_stats,
        caggs=[("public", "metrics_hourly", INT, "_materialized_hypertable_2")],
        inherits=[(20, 21), (20, 22)],
        view_columns={10: [("bucket", "timestamp with time zone"), ("device_id", "integer"), ("avg_temp", "double precision")]},
    )
    assert info["continuous_aggregates"] == ["public.metrics_hourly"]
    assert rel_stats[("public", "metrics_hourly")] == [160, 8000.0, 160]
    columns = sorted(k[2] for k in att_stats if k[:2] == ("public", "metrics_hourly"))
    assert columns == ["bucket", "device_id"], "internal chunk columns must not reach the flattened table"
    assert not any(INT in k[0] for k in list(rel_stats) + list(att_stats))
    assert 'CREATE TABLE "public"."metrics_hourly"' in ddl[0] and '"avg_temp" double precision' in ddl[0]

    # every statistics line this produces passes the gate and names a column the table has
    lines = [snapshot.attribute_line(s, t, a, inh, *vals) for (s, t, a, inh), vals in att_stats.items()]
    violations, parsed = scrub.verify_stats_sql("\n".join(lines))
    assert violations == [] and {a.column for a in parsed.attributes} == {"bucket", "device_id"}


def test_cagg_without_view_columns_emits_neither_table_nor_statistics():
    relations = [
        (20, INT, "_materialized_hypertable_2", "r", 0, 0, 0),
        (21, INT, "_hyper_2_1_chunk", "r", 100, 5000.0, 100),
    ]
    info, rel_stats, att_stats, ddl, _ = flatten(
        relations,
        [(INT, "_hyper_2_1_chunk", "bucket", False, 0.0, 8, -1.0, 0.9)],
        caggs=[("public", "gone_view", INT, "_materialized_hypertable_2")],
        inherits=[(20, 21)],
    )
    assert ddl == [] and rel_stats == {} and att_stats == {}
    assert info["continuous_aggregates"] == []


def test_hypertable_with_no_analyzed_chunk_is_unknown_not_empty():
    relations = [
        (30, "public", "readings", "r", 0, 0, 0),
        (31, INT, "_hyper_1_1_chunk", "r", 0, -1, 0),
        (32, INT, "_hyper_1_2_chunk", "r", 0, -1, 0),
        (40, "public", "mixed", "r", 0, 0, 0),
        (41, INT, "_hyper_4_1_chunk", "r", 50, 2000.0, 50),
        (42, INT, "_hyper_4_2_chunk", "r", 0, -1, 0),
    ]
    info, rel_stats, _, _, never = flatten(
        relations,
        [],
        hypertables=[("public", "readings"), ("public", "mixed")],
        inherits=[(30, 31), (30, 32), (40, 41), (40, 42)],
    )
    assert ("public", "readings") not in rel_stats
    assert never == {("public", "readings")}, "internal chunk names must not be reported"
    # a partly analyzed hypertable keeps what is known
    assert rel_stats[("public", "mixed")] == [50, 2000.0, 50]


# ---- manifest ---------------------------------------------------------------------------


def test_manifest_records_unanalyzed_relations_and_old_manifests_still_load():
    stats = snapshot.relation_line("public", "t", 10, 100, 10) + "\n"
    manifest = build_manifest(
        "CREATE TABLE t (id int);",
        stats,
        server_version="16",
        server_version_num=160000,
        unanalyzed_relations=["public.zeta", "public.alpha"],
    )
    assert manifest["unanalyzed_relations"] == ["public.alpha", "public.zeta"]
    assert "public.alpha" not in manifest["relations"]
    # a manifest written before this field existed
    del manifest["unanalyzed_relations"]
    assert Manifest.model_validate(manifest).unanalyzed_relations == []
