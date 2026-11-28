"""Statement analysis unit tests (no Docker needed)."""

from __future__ import annotations

import pytest

from db_guard.checks import AGGREGATE_NODES, analyse_statement, analysis_text, modified, query_shape


@pytest.mark.parametrize(
    "sql,expected",
    [
        ("SET enable_seqscan = off", "enable_seqscan"),
        ("set local ENABLE_NESTLOOP to off", "enable_nestloop"),
        ("SET SESSION random_page_cost = 1", "random_page_cost"),
        ("ALTER FUNCTION now() SET enable_seqscan = off", "enable_seqscan"),
        ("ALTER ROLE app SET work_mem = '1GB'", "work_mem"),
        ("ALTER DATABASE dbguard SET jit = off", "jit"),
        ("CREATE FUNCTION f() RETURNS int LANGUAGE sql SET enable_sort = off AS $$ SELECT 1 $$", "enable_sort"),
        ("SELECT set_config('enable_seqscan', 'off', true)", "enable_seqscan"),
        ("SELECT id FROM t WHERE set_config('cpu_tuple_cost', '0', true) IS NOT NULL", "cpu_tuple_cost"),
        ("SELECT set_config($1, $2, true)", "set_config(<dynamic name>)"),
        ("DO $$ BEGIN SET LOCAL enable_hashjoin = off; END $$", "enable_hashjoin"),
        ("DO $body$ BEGIN EXECUTE 'SET enable_seqscan = off'; END $body$", "enable_seqscan"),
    ],
)
def test_planner_setting_changes_are_detected(sql, expected):
    assert analyse_statement(sql).forbidden_guc == expected


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE kinds SET enable_sort = $1 WHERE kind = $2",
        "UPDATE t SET work_mem = work_mem + 1, jit = true",
        "INSERT INTO t (a) VALUES ($1) ON CONFLICT (a) DO UPDATE SET enable_seqscan = true",
        "MERGE INTO t USING s ON t.id = s.id WHEN MATCHED THEN UPDATE SET enable_sort = true",
        "WITH u AS (UPDATE t SET enable_sort = true RETURNING id) SELECT count(*) FROM u",
        "ALTER TABLE kinds ALTER COLUMN enable_sort SET NOT NULL",
        "ALTER TABLE kinds ALTER COLUMN work_mem SET DEFAULT 4",
        "ALTER TABLE kinds ADD COLUMN enable_sort boolean",
        "SELECT enable_sort, work_mem FROM kinds",
        "SELECT 'SET enable_seqscan = off'",
        "SELECT 'SET', 'enable_seqscan'",
        "SELECT set_config('app.org_id', $1, true)",
        "SET search_path = public",
        "SET LOCAL statement_timeout = '5s'",
        "COMMENT ON TABLE kinds IS 'SET enable_seqscan = off'",
    ],
)
def test_columns_and_literals_are_not_planner_settings(sql):
    assert analyse_statement(sql).forbidden_guc is None


def test_concurrently_is_only_the_keyword():
    st = analyse_statement("CREATE INDEX CONCURRENTLY i ON t (a)")
    assert st.concurrently and st.exec_sql == "CREATE INDEX  i ON t (a)"
    assert st.sql == "CREATE INDEX CONCURRENTLY i ON t (a)"

    for sql in (
        "CREATE INDEX i ON t (a) WHERE a <> 'CONCURRENTLY'",
        "CREATE INDEX i ON t (a) WHERE a <> $$CONCURRENTLY$$",
        'CREATE INDEX "CONCURRENTLY" ON t (a)',
        "COMMENT ON INDEX i IS 'rebuild concurrently next quarter'",
    ):
        st = analyse_statement(sql)
        assert not st.concurrently and st.exec_sql == sql, sql

    # keyword and literal together: only the keyword is removed
    st = analyse_statement("CREATE INDEX CONCURRENTLY i ON t (a) WHERE a <> 'CONCURRENTLY'")
    assert st.concurrently and st.exec_sql == "CREATE INDEX  i ON t (a) WHERE a <> 'CONCURRENTLY'"


def test_glued_parameters_do_not_break_analysis_or_offsets():
    text, added = analysis_text("VALUES ($1,$2)")
    assert text == "VALUES ($1 ,$2 )" and added == [10, 14]
    assert analysis_text("WHERE a = $1 AND b = $2") == ("WHERE a = $1 AND b = $2", [])
    # the statement PostgreSQL receives is byte-for-byte the original, minus the keyword
    sql = "REFRESH MATERIALIZED VIEW CONCURRENTLY v /* ($1,$2) */"
    assert analyse_statement(sql).exec_sql == "REFRESH MATERIALIZED VIEW  v /* ($1,$2) */"
    for sql, stripped in (
        ("REINDEX INDEX CONCURRENTLY events_ts_idx", "REINDEX INDEX  events_ts_idx"),
        ("REINDEX (VERBOSE) TABLE CONCURRENTLY events", "REINDEX (VERBOSE) TABLE  events"),
        ("DROP INDEX CONCURRENTLY IF EXISTS i", "DROP INDEX  IF EXISTS i"),
        ("ALTER TABLE m DETACH PARTITION m_1 CONCURRENTLY", "ALTER TABLE m DETACH PARTITION m_1 "),
    ):
        st = analyse_statement(sql)
        assert st.concurrently and st.exec_sql == stripped, sql
    sql = "SELECT f($1,$2,$3) CONCURRENTLY"
    st = analyse_statement(sql)
    assert st.concurrently and st.exec_sql == "SELECT f($1,$2,$3) "
    assert analyse_statement("INSERT INTO t (a,b) VALUES ($1,$2)").forbidden_guc is None


@pytest.mark.parametrize(
    "sql,has_limit,ordered",
    [
        ("SELECT * FROM t", False, False),
        ("SELECT * FROM t ORDER BY a LIMIT 5", True, True),
        ("SELECT * FROM t LIMIT 5", True, False),
        ("SELECT * FROM t FETCH FIRST 5 ROWS ONLY", True, False),
        ("WITH x AS (SELECT * FROM events LIMIT 100) SELECT * FROM x", True, False),
        ("WITH x AS (SELECT * FROM events ORDER BY id LIMIT 100) SELECT * FROM x", True, True),
        ("SELECT * FROM (SELECT * FROM t LIMIT 5) s ORDER BY a LIMIT 1", True, False),
        ("SELECT * FROM t WHERE a IN (SELECT a FROM u LIMIT 3)", True, False),
        ("(SELECT a FROM t LIMIT 5) UNION ALL (SELECT a FROM u ORDER BY a LIMIT 5)", True, False),
        ("SELECT a FROM t UNION ALL SELECT a FROM u ORDER BY a LIMIT 5", True, True),
        ("DELETE FROM t WHERE id IN (SELECT id FROM t LIMIT 10)", True, False),
        ("DELETE FROM t WHERE id IN (SELECT id FROM t ORDER BY id LIMIT 10)", True, True),
        ("SELECT 1 WHERE EXISTS (SELECT 1 FROM t LIMIT 1)", False, False),
        ("SELECT * FROM t WHERE NOT EXISTS (SELECT 1 FROM u WHERE u.id = t.id LIMIT 1)", False, False),
        ("SELECT * FROM t WHERE EXISTS (SELECT 1 FROM u LIMIT 1) LIMIT 5", True, False),
    ],
)
def test_query_shape_sees_every_limit(sql, has_limit, ordered):
    shape = query_shape(sql)
    assert shape.parsed and shape.has_limit is has_limit
    if has_limit:
        assert shape.has_order_by is ordered


def test_window_agg_is_not_an_aggregate_node():
    assert "WindowAgg" not in AGGREGATE_NODES
    assert set(AGGREGATE_NODES) == {"Aggregate", "Group"}


def test_modified_measures_the_plan_feeding_modify_table():
    scan = {"Node Type": "Index Scan", "Plan Rows": 700000, "Plan Width": 38, "Parent Relationship": "Outer"}
    root = {"Node Type": "ModifyTable", "Operation": "Update", "Plan Rows": 0, "Plan Width": 0, "Plans": [scan]}
    assert modified(root) == (700000, 700000 * 38)
    assert modified(scan) is None  # a pure read

    # rows under a Gather are per worker; two workers => divisor 2.4
    parallel = {"Node Type": "Seq Scan", "Parallel Aware": True, "Plan Rows": 1000, "Plan Width": 10}
    gather = {"Node Type": "Gather", "Workers Planned": 2, "Plan Rows": 2400, "Plan Width": 10, "Plans": [parallel]}
    root = {"Node Type": "ModifyTable", "Operation": "Insert", "Plan Rows": 0, "Plan Width": 0, "Plans": [gather]}
    assert modified(root) == (2400, 24000)

    # a data-modifying CTE beneath a SELECT is still measured
    cte = {"Node Type": "ModifyTable", "Operation": "Delete", "Plan Rows": 5, "Plan Width": 8,
           "Parent Relationship": "InitPlan", "Plans": [{"Node Type": "Seq Scan", "Plan Rows": 52500, "Plan Width": 6}]}  # fmt: skip
    root = {"Node Type": "Aggregate", "Plan Rows": 1, "Plan Width": 8, "Plans": [cte]}
    assert modified(root) == (52500, 315000)
