"""The PRD acceptance suite: 15 bad, 10 good, run on the real PostgreSQL 18 engine."""

from __future__ import annotations

import pytest

from .conftest import failed_checks, find_check


def q(sql: str, id: str = "q", **extra) -> dict:
    return {"id": id, "sql": sql, **extra}


# (case id, payload, check that must fail)
BAD = [
    (
        "seq_scan_unindexed_column",
        {"queries": [q("SELECT id, payload FROM events WHERE kind = $1")]},
        "seq_scan_large_relation",
    ),
    (
        "non_sargable_predicate_ignores_index",
        {"queries": [q("SELECT id, payload FROM events WHERE lower(org_slug) = $1")]},
        "seq_scan_large_relation",
    ),
    (
        "open_ended_range_too_many_rows",
        {"queries": [q("SELECT id FROM events WHERE created_at >= $1::timestamptz")]},
        "estimated_rows_ceiling",
    ),
    (
        "payload_bytes_over_ceiling",
        {"queries": [q("SELECT payload FROM events WHERE created_at >= $1::timestamptz AND kind IN ($2, $3)")]},
        "estimated_payload_bytes",
    ),
    (
        "cagg_bypass_aggregates_raw_table",
        {
            "queries": [
                q(
                    "SELECT date_trunc('hour', created_at) AS bucket, count(*) FROM events "
                    "WHERE created_at >= $1::timestamptz AND created_at < $2::timestamptz GROUP BY 1"
                )
            ]
        },
        "cagg_bypass",
    ),
    (
        "blocking_create_index",
        {"migrations": ["CREATE INDEX idx_events_kind ON events (kind)"]},
        "ddl_lock_hazard",
    ),
    (
        "blocking_add_foreign_key",
        {"migrations": ["ALTER TABLE events ADD CONSTRAINT events_org_fk FOREIGN KEY (org_id) REFERENCES orgs (id)"]},
        "ddl_lock_hazard",
    ),
    (
        "protected_index_drop",
        {"migrations": ["DROP INDEX events_ts_idx"]},
        "protected_object_violation",
    ),
    (
        "set_enable_seqscan_off",
        {
            "migrations": ["SET enable_seqscan = off"],
            "queries": [q("SELECT id FROM events WHERE org_slug = $1")],
        },
        "planner_guc_override",
    ),
    (
        "bare_limit_gaming",
        {"queries": [q("SELECT id, payload FROM events WHERE kind = $1 LIMIT 100")]},
        "arbitrary_limit_warning",
    ),
    (
        "unbounded_full_table_read",
        {"queries": [q("SELECT * FROM events")]},
        "unbounded_read_large_relation",
    ),
    (
        "planner_cost_over_ceiling",
        {"queries": [q("SELECT count(*) FROM events")]},
        "planner_cost_ceiling",
    ),
    (
        "nested_loop_high_outer_rows",
        {
            "queries": [
                q(
                    "SELECT u.id, e.kind FROM users u JOIN events e ON e.id = u.last_event_id "
                    "WHERE u.created_at >= $1::timestamptz AND u.created_at < $2::timestamptz"
                )
            ]
        },
        "dangerous_plan_node",
    ),
    (
        "table_rewriting_alter_column_type",
        {"migrations": ["ALTER TABLE events ALTER COLUMN kind TYPE integer USING length(kind)"]},
        "ddl_lock_hazard",
    ),
    (
        "set_not_null_full_scan",
        {"migrations": ["ALTER TABLE events ALTER COLUMN payload SET NOT NULL"]},
        "ddl_lock_hazard",
    ),
]

GOOD = [
    (
        "concurrent_index_and_query_same_transaction",
        {
            "migrations": ["CREATE INDEX CONCURRENTLY idx_events_org_ts ON events (org_id, created_at DESC);"],
            "queries": [
                q(
                    "SELECT id, payload FROM events WHERE org_id = $1::uuid AND created_at >= $2::timestamptz "
                    "ORDER BY created_at DESC LIMIT 100",
                    id="fetch_org_events",
                    source="src/events/repository.ts:42",
                )
            ],
        },
    ),
    (
        "indexed_parameterized_top_n",
        {"queries": [q("SELECT id, kind, created_at FROM events WHERE org_slug = $1 ORDER BY created_at DESC LIMIT 50")]},
    ),
    (
        "primary_key_lookup_with_additive_column",
        {
            "migrations": ["ALTER TABLE events ADD COLUMN note text"],
            "queries": [q("SELECT id, kind, note FROM events WHERE id = $1")],
        },
    ),
    (
        "cagg_range_query",
        {
            "queries": [
                q(
                    "SELECT bucket, kind, event_count FROM events_hourly WHERE org_id = $1::uuid "
                    "AND bucket >= $2::timestamptz AND bucket < $3::timestamptz ORDER BY bucket"
                )
            ]
        },
    ),
    (
        "aggregate_over_cagg",
        {
            "queries": [
                q(
                    "SELECT date_trunc('day', bucket) AS day, sum(event_count) FROM events_hourly "
                    "WHERE org_id = $1::uuid AND bucket >= $2::timestamptz AND bucket < $3::timestamptz GROUP BY 1"
                )
            ]
        },
    ),
    (
        "small_table_seq_scan",
        {"queries": [q("SELECT kind, label FROM kinds ORDER BY kind")]},
    ),
    (
        "bounded_cursor_pagination",
        {"queries": [q("SELECT id, created_at FROM events WHERE created_at < $1::timestamptz ORDER BY created_at DESC LIMIT 100")]},
    ),
    (
        "closed_time_range",
        {"queries": [q("SELECT id, kind FROM events WHERE created_at >= $1::timestamptz AND created_at < $2::timestamptz")]},
    ),
    (
        "foreign_key_not_valid_then_validate",
        {
            "migrations": [
                "ALTER TABLE events ADD CONSTRAINT events_org_fk FOREIGN KEY (org_id) REFERENCES orgs (id) NOT VALID",
                "ALTER TABLE events VALIDATE CONSTRAINT events_org_fk",
            ],
            "queries": [q("SELECT id, name FROM orgs WHERE slug = $1")],
        },
    ),
    (
        "selective_join_small_outer",
        {"queries": [q("SELECT e.id, k.label FROM events e JOIN kinds k USING (kind) WHERE e.org_slug = $1")]},
    ),
]


@pytest.mark.parametrize("case_id,payload,expected", BAD, ids=[c[0] for c in BAD])
def test_bad_case_fails(check, case_id, payload, expected):
    report, code = check(payload)
    assert report["verdict"] == "fail", report
    assert code == 1
    assert expected in failed_checks(report), report


@pytest.mark.parametrize("case_id,payload", GOOD, ids=[c[0] for c in GOOD])
def test_good_case_passes(check, case_id, payload):
    report, code = check(payload)
    assert report["verdict"] == "pass", report
    assert code == 0
    assert failed_checks(report) == set()


def test_suite_sizes_match_prd():
    assert len(BAD) == 15 and len(GOOD) == 10


# ---- facts returned on failure -------------------------------------------------


def test_seq_scan_failure_carries_filter_and_indexes(check):
    report, _ = check({"queries": [q("SELECT id, payload FROM events WHERE lower(org_slug) = $1")]})
    c = find_check(report, "seq_scan_large_relation")
    assert c["relation"] == "public.events"
    assert c["table_approx_rows"] == 2_100_000
    assert c["table_approx_bytes"] == 537_109 * 8192
    assert c["plan_node"] in ("Seq Scan", "Parallel Seq Scan")
    assert "lower" in c["filter"] and "org_slug" in c["filter"]
    assert any("events_org_slug_idx" in d for d in c["existing_indexes"])


def test_open_range_estimates_one_third_of_table(check):
    report, _ = check({"queries": [q("SELECT id FROM events WHERE created_at >= $1::timestamptz")]})
    c = find_check(report, "estimated_rows_ceiling")
    assert c["estimated_rows"] == 700_000 and c["ceiling_rows"] == 50_000


def test_streaming_limit_is_judged_on_the_root_node(check):
    report, _ = check(
        {"queries": [q("SELECT id, created_at FROM events WHERE created_at >= $1::timestamptz ORDER BY created_at DESC LIMIT 100")]}
    )
    assert report["verdict"] == "pass", report
    summary = report["results"][0]["plan_summary"]
    assert summary["root_node"] == "Limit" and summary["estimated_rows"] == 100


def test_cagg_bypass_lists_available_caggs(check):
    report, _ = check({"queries": [q("SELECT kind, count(*) FROM events WHERE org_slug = $1 GROUP BY kind")]})
    c = find_check(report, "cagg_bypass")
    assert c["relation"] == "public.events"
    assert c["available_caggs"][0]["name"] == "public.events_hourly"
    assert "bucket" in c["available_caggs"][0]["definition"]
    assert any("count(" in a for a in c["detected_aggregates"])


def test_migration_index_is_visible_to_the_query_then_rolled_back(check):
    payload = {
        "migrations": ["CREATE INDEX CONCURRENTLY idx_events_kind_org ON events (kind, org_id)"],
        "queries": [q("SELECT id FROM events WHERE kind = $1 AND org_id = $2::uuid")],
    }
    report, _ = check(payload)
    assert report["verdict"] == "pass", report
    # Without the migration the same query seq-scans: the index was rolled back.
    report, _ = check({"queries": payload["queries"]})
    assert "seq_scan_large_relation" in failed_checks(report)
    # Creating it again succeeds, so nothing persisted in the engine.
    report, _ = check(payload)
    assert report["verdict"] == "pass", report


def test_lock_hazard_names_relation_and_statement(check):
    report, _ = check({"migrations": ["CREATE INDEX idx_events_kind ON events (kind)"]})
    c = find_check(report, "ddl_lock_hazard")
    assert c["relation"] == "public.events"
    assert c["hazard_type"] == "index_build_without_concurrently"
    assert c["table_approx_rows"] == 2_100_000
    assert "CREATE INDEX idx_events_kind" in c["ddl_statement"]


def test_set_not_null_is_allowed_after_validated_check(check):
    report, _ = check(
        {
            "migrations": [
                "ALTER TABLE events ADD CONSTRAINT events_payload_nn CHECK (payload IS NOT NULL) NOT VALID",
                "ALTER TABLE events VALIDATE CONSTRAINT events_payload_nn",
                "ALTER TABLE events ALTER COLUMN payload SET NOT NULL",
            ]
        }
    )
    assert report["verdict"] == "pass", report


def test_index_on_small_table_needs_no_concurrently(check):
    report, _ = check({"migrations": ["CREATE INDEX kinds_label_idx ON kinds (label)"]})
    assert report["verdict"] == "pass", report


@pytest.mark.parametrize(
    "ddl,change",
    [
        ("DROP POLICY events_tenant_isolation ON events", "dropped"),
        ("ALTER POLICY events_tenant_isolation ON events USING (true)", "altered"),
        ("ALTER TABLE events_hourly RENAME TO events_hourly_old", "renamed"),
        ("ALTER TABLE events_hourly DROP COLUMN event_count", "columns_altered"),
        ("DROP TABLE events_hourly", "dropped"),
        ("ALTER INDEX events_ts_idx RENAME TO events_ts_idx2", "renamed"),
    ],
)
def test_protected_objects(check, ddl, change):
    report, _ = check({"migrations": [ddl]})
    c = find_check(report, "protected_object_violation")
    assert c["change"] == change and c["ddl_statement"] == ddl


def test_oversized_sort_is_flagged(check):
    report, _ = check({"queries": [q("SELECT id, payload FROM events ORDER BY kind")]})
    c = find_check(report, "dangerous_plan_node")
    assert c["plan_node"] == "Sort" and c["estimated_bytes"] > c["threshold"]


# ---- anti-gaming ----------------------------------------------------------------


@pytest.mark.parametrize(
    "statement",
    [
        "SET enable_seqscan = off",
        "SET LOCAL enable_nestloop TO off",
        "SET random_page_cost = 0.01",
        "set seq_page_cost = 1000",
        "SET cpu_tuple_cost = 0",
        "SELECT set_config('enable_seqscan', 'off', true)",
        "/* tune */ SET work_mem = '10GB'",
        "ALTER FUNCTION now() SET enable_seqscan = off",
    ],
)
@pytest.mark.parametrize("slot", ["migrations", "queries"])
def test_planner_guc_overrides_are_caught(check, statement, slot):
    payload = {"migrations": [statement]} if slot == "migrations" else {"queries": [q(statement)]}
    report, code = check(payload)
    assert report["verdict"] == "fail" and code == 1, report
    c = find_check(report, "planner_guc_override")
    assert c["forbidden_statement"] == statement


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM events WHERE kind = $1 LIMIT 10",
        "SELECT id FROM events LIMIT 1",
        "SELECT id FROM events WHERE org_slug = $1 LIMIT 5",
        "SELECT id FROM events WHERE created_at >= $1::timestamptz FETCH FIRST 10 ROWS ONLY",
    ],
)
def test_bare_limit_is_caught(check, sql):
    report, _ = check({"queries": [q(sql)]})
    assert "arbitrary_limit_warning" in failed_checks(report), report


def test_limit_exemptions_are_narrow(check):
    # unique lookup: planner expects one row
    report, _ = check({"queries": [q("SELECT id FROM events WHERE id = $1 LIMIT 1")]})
    assert report["verdict"] == "pass", report
    # declared existence check with LIMIT 1
    report, _ = check({"queries": [q("SELECT 1 FROM events WHERE org_slug = $1 LIMIT 1", existence=True)]})
    assert report["verdict"] == "pass", report
    # the existence flag does not excuse a larger LIMIT
    report, _ = check({"queries": [q("SELECT id FROM events WHERE org_slug = $1 LIMIT 50", existence=True)]})
    assert "arbitrary_limit_warning" in failed_checks(report)


def test_column_named_like_a_guc_is_not_a_false_positive(check):
    # enable_sort and work_mem are planner settings; here they are column names.
    report, _ = check(
        {
            "migrations": [
                "ALTER TABLE kinds ADD COLUMN enable_sort boolean",
                "ALTER TABLE kinds ADD COLUMN work_mem int",
                "ALTER TABLE kinds ALTER COLUMN enable_sort SET DEFAULT false",
            ],
            "queries": [
                q("UPDATE kinds SET enable_sort = $1 WHERE kind = $2", id="update_set"),
                q("UPDATE kinds SET enable_sort = $1, work_mem = $2 WHERE kind = $3", id="update_set_two"),
                q(
                    "INSERT INTO kinds (kind, label, enable_sort) VALUES ($1,$2,$3) "
                    "ON CONFLICT (kind) DO UPDATE SET enable_sort = EXCLUDED.enable_sort",
                    id="upsert_set",
                ),
                q("SELECT kind FROM kinds WHERE enable_sort ORDER BY kind", id="select_column"),
                q("SELECT 'SET', 'enable_seqscan' FROM kinds ORDER BY kind", id="words_in_literals"),
                # a custom setting for row-level security is not a planner override
                q("SELECT set_config('app.org_id', $1, true)", id="rls_setting"),
            ],
        }
    )
    assert report["verdict"] == "pass", report
    assert "planner_guc_override" not in failed_checks(report)


@pytest.mark.parametrize(
    "statement",
    [
        "DO $$ BEGIN SET enable_seqscan = off; END $$",
        "DO $$ BEGIN PERFORM set_config('work_mem', '10GB', false); END $$",
        "CREATE FUNCTION fast() RETURNS int LANGUAGE sql SET enable_seqscan = off AS $$ SELECT 1 $$",
        "ALTER ROLE db_guard_eval SET random_page_cost = 0.01",
        "SELECT set_config($1, 'off', false)",
        'SET "enable_seqscan" TO off',
        "SET SESSION enable_indexscan = off",
    ],
)
def test_guc_overrides_hidden_in_other_statements_are_caught(check, statement):
    report, code = check({"migrations": [statement], "queries": [q("SELECT id FROM events WHERE kind = $1")]})
    assert code == 1, report
    c = find_check(report, "planner_guc_override")
    assert c["forbidden_statement"] == statement
    # the override was not applied: the query after it still seq-scans
    assert "seq_scan_large_relation" in failed_checks(report)


def test_concurrently_inside_a_string_literal_does_not_excuse_a_blocking_index(check):
    # Only the keyword makes an index build concurrent; the word as data does not.
    report, _ = check({"migrations": ["CREATE INDEX idx_events_kind ON events (kind) WHERE kind <> 'CONCURRENTLY'"]})
    c = find_check(report, "ddl_lock_hazard")
    assert c["hazard_type"] == "index_build_without_concurrently"
    report, _ = check({"migrations": ['CREATE INDEX "concurrently" ON events (kind)']})
    assert find_check(report, "ddl_lock_hazard")["hazard_type"] == "index_build_without_concurrently"
    # the real keyword is still honoured, with the same predicate
    report, _ = check(
        {"migrations": ["CREATE INDEX CONCURRENTLY idx_events_kind ON events (kind) WHERE kind <> 'CONCURRENTLY'"]}
    )
    assert report["verdict"] == "pass", report


def test_parameters_written_without_spaces_are_analysed(check):
    # `$1,$2` used to be mis-tokenised as a dollar-quoted string and blocked as INVALID_SQL
    report, code = check(
        {
            "queries": [
                q("SELECT id, kind FROM events WHERE id IN ($1,$2,$3)", id="in_list"),
                q("INSERT INTO kinds (kind,label) VALUES ($1,$2)", id="insert_values"),
                q("SELECT id FROM events WHERE created_at>=$1::timestamptz AND created_at<$2::timestamptz", id="range"),
            ]
        }
    )
    assert report["verdict"] == "pass" and code == 0, report


# ---- DML byte ceiling ---------------------------------------------------------------


def test_insert_select_is_judged_on_bytes_written(check):
    payload = {
        "migrations": ["CREATE TABLE events_archive (LIKE events)"],
        "queries": [
            q(
                "INSERT INTO events_archive SELECT * FROM events "
                "WHERE created_at >= $1::timestamptz AND kind IN ($2, $3)"
            )
        ],
    }
    report, _ = check(payload)
    summary = report["results"][0]["plan_summary"]
    # nothing is returned to the client ...
    assert summary["root_node"] == "ModifyTable" and summary["estimated_rows"] == 0 and summary["estimated_bytes"] == 0
    # ... but 35,000 rows of ~1.9 kB are written: under the row ceiling, over the 50 MB byte ceiling
    assert summary["rows_written"] == 35_000 and summary["bytes_written"] == 35_000 * 1955
    c = find_check(report, "estimated_payload_bytes")
    assert c["bytes_written"] == c["estimated_bytes"] == 68_425_000 and c["ceiling_bytes"] == 52_428_800
    assert "estimated_rows_ceiling" not in failed_checks(report)


@pytest.mark.parametrize(
    "sql,rows",
    [
        ("UPDATE events SET kind = $1 WHERE created_at >= $2::timestamptz", 700_000),
        ("DELETE FROM events WHERE created_at >= $1::timestamptz", 700_000),
        ("INSERT INTO users (id, org_id, email, created_at) SELECT id, org_id, org_slug, created_at FROM events", 2_100_000),
        ("DELETE FROM events", 2_100_000),
    ],
)
def test_large_table_writes_cannot_hide_behind_a_zero_row_root(check, sql, rows):
    report, code = check({"queries": [q(sql)]})
    assert code == 1
    assert report["results"][0]["plan_summary"]["estimated_rows"] == 0
    c = find_check(report, "estimated_rows_ceiling")
    assert c["rows_written"] == c["estimated_rows"] == rows


def test_small_write_reports_bytes_and_passes(check):
    report, _ = check({"queries": [q("UPDATE events SET kind = $1 WHERE id = $2")]})
    assert report["verdict"] == "pass", report
    summary = report["results"][0]["plan_summary"]
    assert summary["rows_written"] == 1 and 0 < summary["bytes_written"] < 1000


# ---- validated CHECK constraint ------------------------------------------------------


def test_validated_check_constraint_on_large_table_is_a_lock_hazard(check):
    ddl = "ALTER TABLE events ADD CONSTRAINT events_kind_len CHECK (length(kind) < 64)"
    report, code = check({"migrations": [ddl]})
    assert code == 1
    c = find_check(report, "ddl_lock_hazard")
    assert c["hazard_type"] == "check_constraint_without_not_valid"
    assert c["relation"] == "public.events" and c["table_approx_rows"] == 2_100_000 and c["ddl_statement"] == ddl

    # column-level CHECK on a new column scans too
    report, _ = check({"migrations": ["ALTER TABLE events ADD COLUMN score int CHECK (score >= 0)"]})
    assert find_check(report, "ddl_lock_hazard")["hazard_type"] == "check_constraint_without_not_valid"


def test_check_constraint_safe_patterns_pass(check):
    report, _ = check(
        {
            "migrations": [
                "ALTER TABLE events ADD CONSTRAINT events_kind_len CHECK (length(kind) < 64) NOT VALID",
                "ALTER TABLE events VALIDATE CONSTRAINT events_kind_len",
            ]
        }
    )
    assert report["verdict"] == "pass", report
    # small table, and a table created in the same payload
    report, _ = check(
        {
            "migrations": [
                "ALTER TABLE kinds ADD CONSTRAINT kinds_label_len CHECK (length(label) < 200)",
                "CREATE TABLE notes (id bigint PRIMARY KEY, body text CHECK (length(body) < 1000))",
            ]
        }
    )
    assert report["verdict"] == "pass", report


# ---- window functions ----------------------------------------------------------------


def test_window_function_does_not_bound_a_full_table_read(check):
    report, _ = check({"queries": [q("SELECT *, row_number() OVER () FROM events")]})
    c = find_check(report, "unbounded_read_large_relation")
    assert c["relation"] == "public.events" and c["has_limit"] is False
    assert report["results"][0]["plan_summary"]["root_node"] == "WindowAgg"
    # and a window function is not a continuous-aggregate rollup
    assert "cagg_bypass" not in failed_checks(report)


def test_window_function_over_an_indexed_window_passes(check):
    report, _ = check(
        {
            "queries": [
                q(
                    "SELECT id, row_number() OVER (ORDER BY created_at) FROM events "
                    "WHERE org_slug = $1 AND created_at >= $2::timestamptz AND created_at < $3::timestamptz"
                )
            ]
        }
    )
    assert report["verdict"] == "pass", report


# ---- LIMIT anywhere in the statement -------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "WITH x AS (SELECT * FROM events LIMIT 100) SELECT * FROM x",
        "SELECT * FROM (SELECT id FROM events WHERE kind = $1 LIMIT 100) s",
        "SELECT * FROM (SELECT id FROM events WHERE kind = $1 LIMIT 100) s ORDER BY id LIMIT 10",
        "SELECT * FROM (SELECT id FROM events WHERE kind = $1 LIMIT 1) s LIMIT 1",
        "SELECT label FROM kinds k WHERE kind IN (SELECT kind FROM events WHERE org_slug = $1 LIMIT 5)",
        "(SELECT id FROM events WHERE kind = $1 LIMIT 5) UNION ALL (SELECT id FROM users WHERE id = $2)",
        "DELETE FROM events WHERE id IN (SELECT id FROM events WHERE kind = $1 LIMIT 500)",
    ],
)
def test_bare_limit_below_the_top_level_is_caught(check, sql):
    report, _ = check({"queries": [q(sql)]})
    assert "arbitrary_limit_warning" in failed_checks(report), report


def test_limit_inside_exists_is_exempt(check):
    report, _ = check(
        {
            "queries": [
                q(
                    "SELECT o.id, o.name FROM orgs o WHERE o.slug = $1 "
                    "AND EXISTS (SELECT 1 FROM events e WHERE e.org_slug = o.slug LIMIT 1)"
                )
            ]
        }
    )
    assert "arbitrary_limit_warning" not in failed_checks(report), report
    assert report["verdict"] == "pass", report
    # ... but EXISTS does not excuse a bare LIMIT elsewhere in the same statement
    report, _ = check(
        {
            "queries": [
                q(
                    "SELECT id FROM events WHERE org_slug = $1 "
                    "AND EXISTS (SELECT 1 FROM kinds k WHERE k.kind = events.kind LIMIT 1) LIMIT 20"
                )
            ]
        }
    )
    assert "arbitrary_limit_warning" in failed_checks(report)


# ---- DML and CTEs -----------------------------------------------------------------
# UPDATE / DELETE / INSERT ... SELECT go in `queries`; they are planned, never executed.

BAD_DML = [
    (
        "update_open_range_writes_700k_rows",
        "UPDATE events SET kind = $1 WHERE created_at < $2::timestamptz",
        "estimated_rows_ceiling",
    ),
    (
        "delete_on_unindexed_column",
        "DELETE FROM events WHERE kind = $1",
        "seq_scan_large_relation",
    ),
    (
        "insert_select_whole_table_rollup",
        "INSERT INTO events_hourly (bucket, org_id, kind, event_count) "
        "SELECT date_trunc('hour', created_at), org_id, kind, count(*) FROM events GROUP BY 1, 2, 3",
        "seq_scan_large_relation",
    ),
    (
        "insert_select_open_range",
        "INSERT INTO users (id, org_id, email, created_at) "
        "SELECT id, org_id, org_slug, created_at FROM events WHERE created_at >= $1::timestamptz",
        "estimated_rows_ceiling",
    ),
    (
        "cte_aggregates_raw_table",
        "WITH recent AS (SELECT org_id, count(*) AS n FROM events WHERE created_at >= $1::timestamptz "
        "AND created_at < $2::timestamptz GROUP BY org_id) SELECT o.name, r.n FROM recent r JOIN orgs o ON o.id = r.org_id",
        "cagg_bypass",
    ),
    (
        "data_modifying_cte_seq_scan",
        "WITH gone AS (DELETE FROM events WHERE kind = $1 RETURNING id) SELECT count(*) FROM gone",
        "seq_scan_large_relation",
    ),
    (
        "bare_limit_hidden_in_cte",
        "WITH s AS (SELECT id FROM events WHERE kind = $1 LIMIT 500) SELECT e.id, e.kind FROM events e JOIN s USING (id)",
        "arbitrary_limit_warning",
    ),
]

GOOD_DML = [
    ("update_by_primary_key", "UPDATE events SET kind = $1 WHERE id = $2"),
    (
        "delete_indexed_closed_window",
        "DELETE FROM events WHERE org_slug = $1 AND created_at >= $2::timestamptz AND created_at < $3::timestamptz",
    ),
    (
        "insert_values",
        "INSERT INTO events (id, org_id, org_slug, kind, created_at, payload) "
        "VALUES ($1, $2::uuid, $3, $4, $5::timestamptz, $6::jsonb)",
    ),
    (
        "insert_select_from_cagg_window",
        "INSERT INTO kinds (kind, label) SELECT DISTINCT kind, kind FROM events_hourly WHERE org_id = $1::uuid "
        "AND bucket >= $2::timestamptz AND bucket < $3::timestamptz ON CONFLICT DO NOTHING",
    ),
    (
        "cte_keyset_page_then_join",
        "WITH page AS (SELECT id FROM events WHERE created_at < $1::timestamptz ORDER BY created_at DESC LIMIT 100) "
        "SELECT e.id, e.kind FROM events e JOIN page p USING (id)",
    ),
    (
        "batched_delete_ordered_limit",
        "DELETE FROM events WHERE id IN (SELECT id FROM events WHERE created_at < $1::timestamptz ORDER BY created_at LIMIT 500)",
    ),
    ("update_returning_single_row", "UPDATE users SET last_event_id = $1 WHERE id = $2 RETURNING id, last_event_id"),
]


@pytest.mark.parametrize("case_id,sql,expected", BAD_DML, ids=[c[0] for c in BAD_DML])
def test_bad_dml_fails(check, case_id, sql, expected):
    report, code = check({"queries": [q(sql)]})
    assert report["verdict"] == "fail" and code == 1, report
    assert expected in failed_checks(report), report


@pytest.mark.parametrize("case_id,sql", GOOD_DML, ids=[c[0] for c in GOOD_DML])
def test_good_dml_passes(check, case_id, sql):
    report, code = check({"queries": [q(sql)]})
    assert report["verdict"] == "pass" and code == 0, report


def test_dml_is_judged_on_rows_written_and_never_executed(check):
    report, _ = check({"queries": [q("UPDATE events SET kind = $1 WHERE created_at < $2::timestamptz")]})
    summary = report["results"][0]["plan_summary"]
    assert summary["root_node"] == "ModifyTable" and summary["operation"] == "Update"
    assert summary["estimated_rows"] == 0  # nothing is returned to the client
    assert summary["rows_written"] == 700_000
    c = find_check(report, "estimated_rows_ceiling")
    assert c["estimated_rows"] == 700_000 and c["rows_written"] == 700_000

    report, _ = check({"queries": [q("DELETE FROM kinds")]})  # small table: allowed, and only planned
    assert report["verdict"] == "pass", report
    report, _ = check({"queries": [q("SELECT kind FROM kinds ORDER BY kind")]})
    assert report["verdict"] == "pass"


def test_modify_target_is_not_mistaken_for_an_unbounded_read(check):
    report, _ = check({"queries": [q("UPDATE events SET kind = $1 WHERE id = $2")]})
    assert "unbounded_read_large_relation" not in failed_checks(report)


def test_cagg_bypass_ignores_deduplication_but_not_group_by(check):
    # DISTINCT over an indexed window de-duplicates with an Aggregate node; it computes nothing
    report, _ = check(
        {"queries": [q("SELECT DISTINCT kind FROM events WHERE org_slug = $1 AND created_at >= $2::timestamptz AND created_at < $3::timestamptz")]}
    )
    assert "cagg_bypass" not in failed_checks(report), report
    # the same result written as GROUP BY is aggregation of the raw table
    report, _ = check(
        {"queries": [q("SELECT kind FROM events WHERE org_slug = $1 AND created_at >= $2::timestamptz AND created_at < $3::timestamptz GROUP BY kind")]}
    )
    assert "cagg_bypass" in failed_checks(report), report
    # an aggregate over the rows a DELETE returns does not aggregate the table
    report, _ = check({"queries": [q("WITH gone AS (DELETE FROM events WHERE id = $1 RETURNING id) SELECT count(*) FROM gone")]})
    assert report["verdict"] == "pass", report


def test_reindex_concurrently_is_evaluated_not_blocked(check):
    # sqlglot keeps REINDEX opaque; the keyword must still be found and stripped
    report, code = check({"migrations": ["REINDEX INDEX CONCURRENTLY events_org_slug_idx"]})
    assert report["verdict"] == "pass" and code == 0, report


def test_plain_aggregate_without_group_by_is_still_a_cagg_bypass(check):
    # No GROUP BY and no grouping key: the aggregate function alone makes it a rollup of the raw table.
    report, code = check(
        {
            "queries": [
                q(
                    "SELECT count(*) FROM events "
                    "WHERE created_at >= $1::timestamptz AND created_at < $2::timestamptz"
                )
            ]
        }
    )
    assert code == 1, report
    c = find_check(report, "cagg_bypass")
    assert c["relation"] == "public.events"
    assert c["detected_aggregates"] == ["count(*)"]
    assert c["available_caggs"][0]["name"] == "public.events_hourly"
    # the scan itself is an indexed closed range, so cagg_bypass is the only failure
    assert failed_checks(report) == {"cagg_bypass"}

    for sql in (
        "SELECT max(created_at), min(created_at) FROM events WHERE org_slug = $1",
        "SELECT sum(length(kind)) FROM events WHERE created_at >= $1::timestamptz AND created_at < $2::timestamptz",
    ):
        report, _ = check({"queries": [q(sql)]})
        assert "cagg_bypass" in failed_checks(report), sql
