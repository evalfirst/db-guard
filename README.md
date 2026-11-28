# db-guard

A strict numerical eval gate for **new** database work. When a coding agent (or an engineer) proposes new SQL queries or schema migrations, `db-guard check` plans them on a local PostgreSQL 18 that holds your real schema and table statistics and **zero rows**, and returns `pass`, `fail` or `blocked` as JSON.

It is not an optimizer, an index recommender, a SQL linter or an ORM analyzer, and it is not something you point at an existing codebase to make it fast.

```console
$ db-guard check --input payload.json
{
  "verdict": "fail",
  "results": [{
    "query_id": "find_by_slug",
    "plan_summary": {"root_node": "Gather", "estimated_rows": 10500, "planner_cost": 552284.0, ...},
    "checks": [{
      "name": "seq_scan_large_relation", "pass": false,
      "relation": "public.events", "table_approx_rows": 2100000, "table_approx_bytes": 4399996928,
      "plan_node": "Parallel Seq Scan",
      "filter": "(lower(events.org_slug) = $1)",
      "existing_indexes": ["CREATE INDEX events_org_slug_idx ON public.events USING btree (org_slug)", ...]
    }, ...]
  }]
}
```

Status: v0.1. Maintained by Kirill Semenov. MIT licence. Site: https://evalfirst.ai

## How it works

Two commands, run by two different parties.

| | `db-guard snapshot` | `db-guard check` |
|---|---|---|
| Who runs it | An engineer or a CI job | The coding agent |
| Needs | A DSN for the database (or a replica) | Docker, `db-guard.yaml`, the snapshot directory |
| Touches production | Catalogs only, read-only session | Never |
| Output | `.db-guard/snapshot/` | JSON verdict, exit code 0 / 1 / 2 |

`check` starts (or reuses) a local PostgreSQL 18 container, loads the snapshot's DDL and statistics, and evaluates the whole payload in one transaction that is always rolled back:

```sql
BEGIN;
-- proposed migrations, in order
EXPLAIN (FORMAT JSON, GENERIC_PLAN, VERBOSE) <each proposed query>;
ROLLBACK;
```

`GENERIC_PLAN` plans parameterized queries (`$1`, `$2::timestamptz`) without parameter values. Queries are never executed; that includes `UPDATE`, `DELETE` and `INSERT ... SELECT`, which belong in `queries` and are judged on the rows they would write.

**Privileges inside the engine.** The snapshot is loaded as `postgres`. Ownership of every schema object is then transferred to `db_guard_eval`, a login role with `NOSUPERUSER NOCREATEDB NOCREATEROLE`, and the check path connects directly as that role (not through `SET ROLE`, which `RESET ROLE` would undo). `ALTER SYSTEM`, `COPY ... TO/FROM PROGRAM`, server-side file access, untrusted extensions and C functions are refused by PostgreSQL itself. After the rollback the catalog is compared with its state before the run; any difference discards the container and returns `ENGINE_STATE_CHANGED`.

**Planner settings.** The manifest's `planner_settings` are applied to the evaluation transaction and echoed in the report. They come from the human-made snapshot, so they are not a `planner_guc_override`; the same `SET` in a payload is.

### The zero-data model

The snapshot contains:

- schema DDL from `pg_dump --schema-only` (tables, columns, types, constraints, indexes, views, policies),
- per relation: `relpages`, `reltuples`, `relallvisible`,
- per column: `null_frac`, `avg_width`, `n_distinct`, `correlation`,
- the source's planner cost settings (`random_page_cost`, `work_mem`, ...), so costs are priced as in production.

It never contains rows, and never contains the value-bearing statistics `most_common_vals`, `most_common_freqs`, `histogram_bounds`, `most_common_elems`, `most_common_elem_freqs`, `elem_count_histogram` or the range histograms. Those are not selected from `pg_stats` in the first place.

This is enforced three times:

1. `snapshot` sends only the fixed catalog queries in `db_guard/snapshot.py` (`QUERIES`); a test asserts there is no other way for that module to send SQL, and an integration test reads the source server's statement log to confirm no user table was read.
2. Before anything is written, `stats.sql` must pass a **whitelist** parser: every line must be exactly a `pg_restore_relation_stats` or `pg_restore_attribute_stats` call whose arguments are known names with numeric, boolean or identifier values. Anything else is refused.
3. `check` and `verify-snapshot` run the same gate again before loading. A snapshot that fails is reported as `SNAPSHOT_POISONED` and is not loaded.

Schema DDL is structural but can itself be informative (enum labels, `CHECK` constraints, column defaults, partition bounds). Review `schema.sql` if that matters to you. Object comments are not exported.

**Consequence for accuracy:** with no value lists or histograms, estimates assume uniform distributions. `WHERE country = $1` is priced as rows / distinct countries. That is the same information `GENERIC_PLAN` would use anyway for parameters, and it is the price of not exporting data.

### Why a custom PostgreSQL image

Stock PostgreSQL computes a table's row count as `(reltuples / relpages) × pages actually on disk`. A table with restored statistics and no rows therefore plans as one row at cost zero, and every query passes. `db-guard` builds a small image, `postgres:18` plus a ~200-line C extension (`db_guard/docker/db_guard_planner`), that uses `get_relation_info_hook` to size tables and indexes from `pg_class` instead, and to derive B-tree height from index size. Measured on the sample snapshot:

| Query on `events` (2.1M rows, 4.4 GB, 0 bytes on disk) | Stock PG 18 | With the hook |
|---|---|---|
| `SELECT * FROM events` | Seq Scan, rows=1, cost 0.00 | Seq Scan, rows=2,100,000, cost 558,109 |
| `WHERE org_slug = $1` | Seq Scan, rows=1 | Bitmap scan on `events_org_slug_idx`, rows=420 |
| `WHERE created_at >= $1` | Seq Scan, rows=1 | Index Scan on `events_ts_idx`, rows=700,000 |

The image is built locally on first use and tagged by a hash of its sources. Docker is the only supported runtime in v0.1.

### Why it fails closed

A gate that sometimes guesses is not a gate. If anything needed for an exact plan is missing, `check` returns `blocked` (exit code 2) with the reason and the command that fixes it, and never falls back to regexes, heuristics or a mock planner.

| Code | Meaning |
|---|---|
| `CONFIG_MISSING`, `CONFIG_INVALID` | `db-guard.yaml` absent or fails strict validation (unknown keys are errors) |
| `CONFIG_OBJECT_NOT_IN_SNAPSHOT` | The policy names a protected object or CAGG that is not in the schema |
| `SNAPSHOT_MISSING`, `SNAPSHOT_CORRUPT` | Directory or a file absent; hashes do not match `manifest.json` |
| `SNAPSHOT_STALE` | Older than `snapshot.max_age_days` |
| `SNAPSHOT_POISONED` | Failed the PII gate |
| `SNAPSHOT_LOAD_FAILED` | PostgreSQL 18 could not load the schema or statistics |
| `POSTGRES_RUNTIME_UNAVAILABLE` | Docker not installed or daemon not running |
| `ENGINE_STATE_CHANGED` | The engine's catalog differed after the rollback; the container was discarded |
| `ENGINE_*` | Engine image build, start, hook or connection problem |
| `NO_INPUT`, `INPUT_INVALID` | Nothing to evaluate, or the payload does not match the contract |
| `INVALID_SQL`, `UNANALYSABLE_SQL` | PostgreSQL rejected a statement: syntax error, unknown table or column, `?` / `%s` / `:name` placeholders, several statements in one entry, transaction control |

Items carry `agent_fixable`. It is `true` only for defects in the payload the agent supplied; everything else needs a human.

## Quick start with the sample snapshot

Requirements: Python 3.11+, [uv](https://docs.astral.sh/uv/), a running Docker daemon.

```bash
uv sync
uv run python examples/make_sample_snapshot.py     # refresh the sample's timestamp
mkdir demo && cp examples/db-guard.yaml demo/ && mkdir demo/.db-guard
cp -r examples/sample-snapshot demo/.db-guard/snapshot
cd demo
cat > payload.json <<'EOF'
{"queries": [{"id": "find_by_slug", "sql": "SELECT id, payload FROM events WHERE lower(org_slug) = $1"}]}
EOF
uv run --project .. db-guard check --input payload.json
```

The first run builds the engine image (a minute or two) and loads the snapshot. Later runs reuse the container and take about a second. The sample is synthetic: invented tables and numbers, no real system.

## Generating and refreshing a snapshot

```bash
db-guard snapshot --dsn "$READONLY_METADATA_DSN" --out .db-guard/snapshot
db-guard verify-snapshot            # hashes, PII gate, age; exit 0 or 2. Use in CI.
```

- **Privileges.** The role needs `SELECT` privilege on the exported tables (or membership in `pg_read_all_data`). This is a PostgreSQL requirement, not a choice: `pg_dump --schema-only` takes `ACCESS SHARE` locks, and `pg_stats` hides columns the role cannot read. `db-guard` still never reads a row; see the enforcement list above. Because the role can read data, **only a human or CI should hold this DSN.** The agent never does, and `SKILL.md` forbids it from running `snapshot`.
- **Locking.** `pg_dump` takes an `ACCESS SHARE` lock on every table. If a table is exclusively locked (a running migration, for example) it would wait, and other sessions would queue behind it. `db-guard snapshot` therefore passes `--lock-wait-timeout=5000` to `pg_dump`, sets the same `lock_timeout` on its catalog session, and returns `SOURCE_LOCK_TIMEOUT` instead of waiting. Change it with `--lock-wait-timeout-ms`.
- **Statistics must exist.** Tables that were never analyzed have no statistics to export. Run `ANALYZE` on the source if needed.
- **Source versions.** PostgreSQL 14 to 18. `pg_dump` must be at least as new as the source server; if the local one is older, `db-guard` runs `pg_dump` from its own PostgreSQL 18 image.
- **Where to keep it.** `.db-guard/` is gitignored by default. Either have CI publish the directory as an artifact that developers download, or commit it if your team is comfortable with the schema being in the repository.
- **Refresh cadence.** At least every `snapshot.max_age_days`. A nightly CI job against a replica is the usual setup. When the snapshot changes, `check` removes the old engine container for the project and builds a new one.

### TimescaleDB

The engine is stock PostgreSQL 18, so a TimescaleDB source is **flattened** at snapshot time:

- each hypertable becomes a plain table whose statistics are summed over its chunks (row-weighted `null_frac`, `avg_width`, `correlation`; `n_distinct` summed when it scales with rows in every chunk, otherwise the maximum);
- each continuous aggregate becomes a plain table with the materialization's statistics and indexes;
- `time_bucket()` is provided as a stub over `date_bin()` so queries that call it still plan;
- everything in `_timescaledb_*` schemas is dropped.

Not modelled: chunk exclusion, compression, real-time aggregation, and other TimescaleDB functions (a schema object that depends on one makes the snapshot fail to load, reported as `SNAPSHOT_LOAD_FAILED`).

## Configuration (`db-guard.yaml`)

Committed and human-owned. It holds policy only; table sizes always come from the snapshot. See [`examples/db-guard.yaml`](examples/db-guard.yaml).

| Key | Meaning |
|---|---|
| `snapshot.path`, `snapshot.max_age_days` | Where the snapshot is (relative to the file) and when it is stale |
| `large_relation_threshold.min_rows` / `min_bytes` | A relation is "large" if it meets either. Bytes are heap pages, TOAST excluded |
| `ceilings.max_estimated_rows` | Root `Plan Rows` |
| `ceilings.max_estimated_bytes` | Root `Plan Rows × Plan Width` |
| `ceilings.max_planner_cost` | Root `Total Cost` |
| `ceilings.max_nested_loop_outer_rows` | Outer row estimate of any `Nested Loop` |
| `ceilings.max_sort_hash_bytes` | Rows × width of any `Sort` / `Hash` node (default 64 MB) |
| `protected_objects` | `tables`, `continuous_aggregates`, `views`, `materialized_views`, `indexes`, `policies` that migrations may not drop, rename or alter. Names may be schema-qualified |
| `cagg_mappings` | For each raw relation, the aggregates that queries must use instead of aggregating it |
| `agent.max_iterations` | How many `check` runs the agent gets before it must escalate |

## Checks

Query checks read the planner's JSON. The three ceilings are judged on the **root** node, so a `LIMIT` streaming from an ordered index is judged on what it returns; the others walk the whole plan tree.

| Check | Fails when |
|---|---|
| `seq_scan_large_relation` | Any `Seq Scan` (parallel or not) on a large relation. Returns the scan's `filter` and the relation's `existing_indexes` |
| `estimated_rows_ceiling` / `estimated_payload_bytes` / `planner_cost_ceiling` | Root estimate exceeds the ceiling. For a write, the row and byte ceilings use the rows and bytes fed into `ModifyTable` (`rows_written`, `bytes_written`), since a write without `RETURNING` reports 0 rows and 0 width at its root |
| `dangerous_plan_node` | `Nested Loop` with too many outer rows, or an oversized `Sort` / `Hash`. Per-worker rows under `Gather` are scaled to totals |
| `unbounded_read_large_relation` | A large relation is read with no index condition, no `LIMIT` above it and no aggregate above it. A window function (`WindowAgg`) does not count as an aggregate |
| `cagg_bypass` | An aggregate node sits above a scan of a relation listed in `cagg_mappings`. Aggregate nodes that only de-duplicate (`DISTINCT`, an `IN` list) count only when the statement has a `GROUP BY` |
| `arbitrary_limit_warning` | Any `LIMIT` without `ORDER BY`, including inside a subquery, CTE or DML statement (but not inside `EXISTS (...)`), unless the planner expects one row beneath it, or the query is marked `"existence": true` and uses `LIMIT 1` |
| `planner_guc_override` | The input sets a planner parameter: `SET`, `ALTER ROLE/DATABASE/FUNCTION ... SET`, `CREATE FUNCTION ... SET`, `set_config('<setting>', ...)` anywhere in a statement (or with a non-literal name), or any of these inside a `DO` block or function body. The statement kind comes from the parse tree, so `UPDATE t SET work_mem = $1` on a column of that name is not affected. The statement is not run |

Migration checks compare the catalog before and after each statement inside the transaction, so they see what PostgreSQL actually did rather than what the text appears to say.

| Check | Fails when |
|---|---|
| `protected_object_violation` | A protected object's oid is gone, its name or definition changed, its table was rewritten, or a column was dropped or retyped |
| `ddl_lock_hazard` | On a large relation: a new index without `CONCURRENTLY`; a new validated foreign key (no `NOT VALID`); a new validated `CHECK` constraint (no `NOT VALID`); a table rewrite (`relfilenode` changed); a new validated `NOT NULL` on an existing column without a validated `CHECK (col IS NOT NULL)`. `hazard_type` is one of `index_build_without_concurrently`, `foreign_key_without_not_valid`, `check_constraint_without_not_valid`, `set_not_null_full_scan`, `table_rewrite` |

### Range estimates under `GENERIC_PLAN`

PostgreSQL does not know parameter values, so it applies fixed selectivities: an open-ended range (`created_at >= $1`) is one third of the table, a closed range (`>= $1 AND < $2`) is 0.5 %. On a large table, "recent rows" queries pass only with `ORDER BY ... LIMIT` on an indexed column or with a closed range. `SKILL.md` tells agents this up front.

## Using it as an agent skill

[`SKILL.md`](SKILL.md) is the agent contract: build the payload, run `check`, stop on `blocked`, revise on `fail` using only the returned facts, escalate after `max_iterations`, never run `snapshot`, never touch a DSN, never edit `db-guard.yaml` or the snapshot, never set planner parameters.

## Limits of v0.1

- Docker only; no native PostgreSQL 18 runtime.
- PostgreSQL only.
- Extensions outside the stock `postgres:18` image (PostGIS, pgvector, ...) are not available in the engine.
- Extended statistics (`CREATE STATISTICS`) are not exported.
- `cagg_bypass` has no raw-lookback allowance: any aggregate over a mapped raw relation fails.
- Inside a `DO` block or function body the planner-setting check is textual, so a body containing `UPDATE t SET work_mem = ...` on a column of that name is flagged.
- Statement shape (`LIMIT` / `ORDER BY`) is read with `sqlglot`; a statement PostgreSQL accepts but `sqlglot` cannot parse is `blocked` only if its plan contains a `Limit`.
- Extension-member objects in the engine stay owned by `postgres`; a migration that alters one is rejected for lack of privilege and reported as `INVALID_SQL`.

## Development

```bash
uv sync
uv run pytest          # needs Docker; tests fail rather than skip without it
```

The suite covers the acceptance set (15 bad, 10 good, 5 blocked), DML and CTE cases, anti-gaming cases, the PII gate, the evaluation role's privileges, a snapshot round-trip against a seeded source database, and TimescaleDB flattening against a real TimescaleDB source (pulls `timescale/timescaledb:latest-pg17`).

| Path | Role |
|---|---|
| `db_guard/cli.py` | `check`, `snapshot`, `verify-snapshot`, `engine stop` |
| `db_guard/runner.py` | Prerequisites, the rolled-back evaluation, the report |
| `db_guard/checks.py` | Pure evaluators over planner JSON and catalog diffs |
| `db_guard/engine.py` | Docker container lifecycle, snapshot load, catalog reads |
| `db_guard/snapshot.py` | Exporter and TimescaleDB flattening |
| `db_guard/scrub.py` | PII whitelist gate |
| `db_guard/config.py` | Strict `db-guard.yaml` and manifest validation |
| `db_guard/docker/` | Engine image and the planner hook extension |
