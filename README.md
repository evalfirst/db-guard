<p align="center">
  <img src="assets/logo.svg" alt="db-guard logo" width="128" height="128">
</p>

<h1 align="center">db-guard</h1>

<p align="center">
  <a href="https://github.com/evalfirst/db-guard/actions/workflows/ci.yml"><img src="https://github.com/evalfirst/db-guard/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
</p>

<p align="center"><strong>A numerical gate for new SQL and migrations, built for coding agents.</strong></p>

Coding agents write queries that pass on a ten-row fixture and then sequential-scan a 4 GB table in production. `db-guard` catches that before the change lands. It plans the agent's new queries and migrations on a local PostgreSQL 18 that holds your real schema and table statistics and **zero rows**, and answers with `pass`, `fail` or `blocked` plus the planner's numbers.

```console
$ db-guard check --input - <<'EOF'
{"queries": [{"id": "find_by_slug", "sql": "SELECT id, payload FROM events WHERE lower(org_slug) = $1"}]}
EOF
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

The agent sees that an index on `org_slug` exists and that `lower()` kept the planner from using it, rewrites the query, and runs the gate again.

- **Exact, not heuristic.** Every verdict comes from PostgreSQL's own planner or from a catalog diff. No regex linting, no row-count guessing.
- **No production access for the agent.** The agent never gets a DSN. It works from a snapshot a human or CI job made.
- **No customer data in the snapshot.** Schema and size statistics only. Value lists and histograms are never exported.
- **Fails closed.** If anything needed for an exact plan is missing, the answer is `blocked` with the fix, never a best guess.

It is not an optimizer, an index recommender or an ORM analyzer, and it is not something you point at an existing codebase to make it fast. It evaluates **new** work.

Status: v0.2 · MIT licence · maintained by Kirill Semenov · part of [evalfirst](https://evalfirst.ai)

## Contents

- [Why a real planner matters](#why-a-real-planner-matters)
- [Benchmark](#benchmark)
- [Quick start](#quick-start)
- [What the skill makes the agent do](#what-the-skill-makes-the-agent-do)
- [Adopting it in your project](#adopting-it-in-your-project)
- [Payload and report](#payload-and-report)
- [Checks](#checks)
- [Configuration](#configuration-db-guardyaml)
- [How it works](#how-it-works)
- [When the gate is blocked](#when-the-gate-is-blocked)
- [Limits](#limits)
- [Development](#development)

## Why a real planner matters

It is tempting to let the model read the statistics and reason about the plan itself. In a trial of this skill, with the gate unavailable, an agent did exactly that for an unindexed `ILIKE` over `events.payload` on the sample snapshot:

```sql
SELECT * FROM events WHERE payload::text ILIKE '%err%'
```

| | Estimated rows | Estimated bytes | Planner cost | Verdict |
|---|---|---|---|---|
| LLM reading `stats.sql` | about 10,000 | about 20 MB | not estimated | "might pass" |
| `db-guard` (PostgreSQL 18 planner) | 84,000 | 164 MB | 561,822 | **fail**, 5 of 9 checks |

The model's figure is 0.5 % of the 2.1M-row table, a flat guess for "some filter". PostgreSQL does not price it that way: its selectivity for a pattern depends on the pattern itself, and a three-character `%err%` is priced at 4 % of the table. The hand estimate was off by a factor of eight on rows and bytes and put the query under both ceilings; the planner put it over both, on top of the sequential scan, the cost ceiling and the unbounded read that the hand estimate did not consider at all.

Nothing in `stats.sql` contains that rule. It lives in the planner, along with index choice, join order and parallelism. That is why `db-guard` runs the planner, why a `blocked` gate has no manual substitute, and why `SKILL.md` forbids the agent from opening the snapshot files to estimate anything itself.

## Benchmark

A differential benchmark against the PostgresPro Airlines demo database (`demo-20250901-3m`, 1.37 GB, four tables between 1.3M and 3.9M rows). Twenty statements and one migration, fixed before the first run, were each planned twice: by the live, populated PostgreSQL 18, and by `db-guard` 0.2.0 from a snapshot of it. The same checks and ceilings were applied to both plans.

| | Result |
|---|---|
| Snapshot | 28 KB of schema and statistics (plus a 3 KB manifest), taken in about 2 s |
| `db-guard check` | 1.0 s for 19 queries on a warm engine |
| Verdicts matching the live database | **20 of 20**, no false passes and no false failures |
| The 10 queries with `$1` parameters | rows, plan shape and failing checks identical on all 10; cost identical to the cent on 9 and 0.12 % apart on the tenth |
| Index created by a migration (synthesised statistics) | 3,526 pages against 3,548 real (-0.6 %); B-tree height and the cost of the query using it identical |
| Unqualified names and views | 5 statements relying on the captured `search_path`, three of them through views, match the live plan's rows and cost exactly |

With 0.1.1 the same suite scored 19 of 20. The miss was a hardcoded closed range, `flight_id BETWEEN 1 AND 15000`, which the snapshot priced at one row and passed while the live database read 82 % of the table. Since 0.2.0 hardcoded bounds are [planned as parameters](#the-zero-data-model), and that query fails.

**Where it is not exact.** Every remaining difference is in a query that hardcodes a literal. The live planner prices a literal from that value's real frequency or from a histogram; the snapshot carries neither, by design.

- **Skewed equality.** `WHERE status = 'Boarding'` is 4 rows on the live database (0.02 % of flights). `db-guard` prices any status as an average one: 3,108 rows. Across the five queries built to stress this, the median ratio between the two row estimates was 163.
- **Wide hardcoded ranges.** The range above really covers 3.2M rows. `db-guard` prices every closed range at PostgreSQL's default of 0.5 %, here 19,705 rows. It now fails, on the cost ceiling, but for a smaller reason than the live plan does (which also fails the row, byte, sequential-scan and unbounded-read checks). On a smaller table or with a higher cost ceiling it could still pass.
- **Details below the verdict.** The exact set of failing checks matched on 16 of 20 and the plan shape on 17 of 20; all the differences are in those literal queries.

Queries that pass their values as parameters are not affected by any of this, because the live planner does not see those values either. Twenty queries are a small sample and half were chosen to be adversarial, so read this as a description of where the tool is exact and where it is not, rather than as an accuracy rate.

## Quick start

Requirements: Python 3.11+, [uv](https://docs.astral.sh/uv/), and a running Docker daemon.

Using `db-guard` with Claude Code takes **two** things: the CLI, which does the work, and the skill, which tells the agent when and how to use it. One without the other does nothing.

### 1. Install the CLI

```bash
uv tool install git+https://github.com/evalfirst/db-guard.git
db-guard --help
```

`db-guard` is not on PyPI yet, so it installs from this repository. To run it without installing: `uvx --from git+https://github.com/evalfirst/db-guard.git db-guard --help`.

### 2. Give Claude Code the skill

Put [`SKILL.md`](SKILL.md) at `.claude/skills/db-guard/SKILL.md` in your project:

```bash
mkdir -p .claude/skills/db-guard
curl -fsSL https://raw.githubusercontent.com/evalfirst/db-guard/main/SKILL.md \
  -o .claude/skills/db-guard/SKILL.md
```

Use `~/.claude/skills/db-guard/SKILL.md` instead to enable it for every project on your machine. Other skill runners that read a `SKILL.md` work the same way.

Claude Code then picks the skill up on its own whenever a change adds or modifies SQL in a project that has a `db-guard.yaml`. A real project also needs that policy file and a snapshot; see [Adopting it in your project](#adopting-it-in-your-project).

### 3. Try the gate on the sample snapshot

The repository ships a synthetic snapshot (invented tables and numbers, including a 2.1M-row, 4.4 GB `events` table) so you can try the gate without a database.

```bash
git clone https://github.com/evalfirst/db-guard.git && cd db-guard
uv sync
uv run python examples/make_sample_snapshot.py      # stamp the sample with today's date

mkdir -p demo/.db-guard
cp examples/db-guard.yaml demo/
cp -r examples/sample-snapshot demo/.db-guard/snapshot
cd demo

uv run --project .. db-guard check --input - <<'EOF'
{
  "migrations": ["CREATE INDEX CONCURRENTLY idx_events_org_ts ON events (org_id, created_at DESC)"],
  "queries": [
    {"id": "fetch_org_events",
     "sql": "SELECT id, payload FROM events WHERE org_id = $1::uuid AND created_at >= $2::timestamptz ORDER BY created_at DESC LIMIT 100"},
    {"id": "find_by_slug",
     "sql": "SELECT id, payload FROM events WHERE lower(org_slug) = $1"}
  ]
}
EOF
```

The payload goes in on stdin (`--input -`), so no file is left behind. `fetch_org_events` passes (it uses the index the migration proposes: 100 rows, cost 405). `find_by_slug` fails. The first run builds the engine image, which takes a minute or two; later runs reuse the container and take about a second.

The sample snapshot goes stale after seven days like any other, which is why the script restamps it. Clean up with `uv run --project .. db-guard engine stop`.

## What the skill makes the agent do

[`SKILL.md`](SKILL.md) is the agent's contract. It tells the agent to:

1. Extract the exact SQL the feature will run, reads and writes, with PostgreSQL `$1` parameters.
2. Run `db-guard check --input -` with the payload on stdin.
3. On `blocked`, relay each `code`, `detail` and `user_action` verbatim and stop. No hand estimate, no continuing as if the gate had passed.
4. On `fail`, revise using only the returned facts, preferring a rewrite that uses an existing index over a new index.
5. Escalate to the user after `agent.max_iterations` runs (default 4) without a `pass`, or sooner if every legitimate fix conflicts with a constraint the user has stated.
6. On `pass`, report the numbers and call out any new index explicitly.

It also forbids the agent from running `db-guard snapshot`, handling a DSN, editing `db-guard.yaml` or the snapshot, and setting planner parameters.

## Adopting it in your project

Two commands, run by two different parties.

| | `db-guard snapshot` | `db-guard check` |
|---|---|---|
| Who runs it | An engineer or a CI job | The coding agent |
| Needs | A DSN for the database or a replica | Docker, `db-guard.yaml`, the snapshot directory |
| Touches your database | Catalogs only, read-only session | Never |
| Output | `.db-guard/snapshot/` | JSON verdict, exit code 0 / 1 / 2 |

**1. Write the policy.** Copy [`examples/db-guard.yaml`](examples/db-guard.yaml) to your project root and set the thresholds, protected objects and aggregate mappings. Commit it. See [Configuration](#configuration-db-guardyaml).

**2. Make a snapshot.**

```bash
db-guard snapshot --dsn "$READONLY_METADATA_DSN" --out .db-guard/snapshot
db-guard verify-snapshot          # hashes, PII gate, age; exit 0 or 2. Use it in CI.
```

- **Privileges.** The role needs `SELECT` privilege on the exported tables, or membership in `pg_read_all_data`. PostgreSQL requires this: `pg_dump --schema-only` takes `ACCESS SHARE` locks, and `pg_stats` hides columns the role cannot read. `db-guard` still never reads a row (see [the zero-data model](#the-zero-data-model)). Because the role *can* read data, only a human or CI should hold this DSN.
- **Locking.** `pg_dump` locks every table in `ACCESS SHARE` mode. Behind an exclusive lock (a running migration, say) it would wait, and other sessions would queue behind it. `snapshot` passes `--lock-wait-timeout=5000` to `pg_dump`, sets the same `lock_timeout` on its own session, and returns `SOURCE_LOCK_TIMEOUT` instead of waiting. Change it with `--lock-wait-timeout-ms`.
- **Statistics must exist.** A table that was never analyzed has an unknown size, not zero rows, so it gets no statistics in the snapshot and is listed under `unanalyzed_relations` in `manifest.json` and in the command's output. Because nothing that involves such a table can be judged, `check` returns `blocked` with `RELATION_UNANALYZED` for any query or migration that touches one, naming the table and the `ANALYZE` to run. Work that does not touch it is unaffected, and so are tables a migration itself creates.
- **DSN options are kept.** An `options` parameter already in the DSN (Neon's `options=endpoint=...`, for example) is preserved; `db-guard` appends its read-only and lock-timeout settings after it.
- **Source versions.** PostgreSQL 14 to 18. `pg_dump` must be at least as new as the server; if the local one is older, `db-guard` uses the `pg_dump` in its own PostgreSQL 18 image.

**3. Distribute and refresh it.** `.db-guard/` is gitignored by default. Either have CI publish the directory as an artifact developers download, or commit it if your team is comfortable with the schema living in the repository. Refresh at least every `snapshot.max_age_days`; a nightly CI job against a replica is the usual setup. When the snapshot changes, `check` discards the project's old engine container and builds a new one.

**4. Install the CLI and the skill** for your agents, as in the [quick start](#quick-start).

### TimescaleDB

The engine is stock PostgreSQL 18, so a TimescaleDB source is flattened at snapshot time:

- each hypertable becomes a plain table whose statistics are summed over its chunks (row-weighted `null_frac`, `avg_width` and `correlation`; `n_distinct` is summed when it scales with rows in every chunk, otherwise the maximum is taken);
- each continuous aggregate becomes a plain table with the materialization's statistics and indexes;
- `time_bucket()` is provided as a stub over `date_bin()`, so queries and views that call it still plan;
- everything in the `_timescaledb_*` schemas is dropped.

Not modelled: chunk exclusion, compression, real-time aggregation, and other TimescaleDB functions. A schema object that depends on one makes the snapshot fail to load (`SNAPSHOT_LOAD_FAILED`).

## Payload and report

The agent passes JSON on stdin (`--input -`) or as a file (`--input path`):

```json
{
  "migrations": [
    "CREATE INDEX CONCURRENTLY idx_events_org_ts ON events (org_id, created_at DESC)"
  ],
  "queries": [
    {
      "id": "fetch_org_events",
      "source": "src/events/repository.ts:42",
      "sql": "SELECT id, payload FROM events WHERE org_id = $1::uuid AND created_at >= $2::timestamptz ORDER BY created_at DESC LIMIT 100"
    }
  ]
}
```

- One statement per entry. `migrations` holds DDL, written as it will ship (`CONCURRENTLY` included). `queries` holds everything else, **including `UPDATE`, `DELETE` and `INSERT ... SELECT`**.
- Parameters are PostgreSQL positional parameters (`$1`, `$2::timestamptz`). Driver placeholders (`?`, `%s`, `:name`) cannot be planned.
- Migrations are applied in order, then every query is planned against the result, so a query can use a table or index the same payload creates.
- Optional per query: `"existence": true` for a genuine `LIMIT 1` existence probe.

The report on stdout:

```json
{
  "verdict": "pass",
  "snapshot_age_hours": 14.0,
  "max_iterations": 4,
  "planner_settings": {"random_page_cost": "1.1"},
  "session_settings": {"search_path": "bookings, public"},
  "migrations": [
    {"migration_index": 0, "ddl_statement": "CREATE INDEX CONCURRENTLY ...", "verdict": "pass", "checks": [...]}
  ],
  "results": [
    {
      "query_id": "fetch_org_events",
      "verdict": "pass",
      "plan_summary": {"root_node": "Limit", "estimated_rows": 100, "plan_width_bytes": 1916,
                       "estimated_bytes": 191600, "planner_cost": 405.2},
      "checks": [{"name": "seq_scan_large_relation", "pass": true}, ...]
    }
  ]
}
```

Exit code 0 is `pass`, 1 is `fail`, 2 is `blocked`. A write also reports `operation`, `rows_written` and `bytes_written` in its `plan_summary`.

## Checks

### Queries

Read from `EXPLAIN (FORMAT JSON, GENERIC_PLAN, VERBOSE)`. The three ceilings are judged on the **root** node, so a `LIMIT` streaming from an ordered index is judged on what it returns. The other checks walk the whole plan tree.

| Check | Fails when |
|---|---|
| `seq_scan_large_relation` | Any `Seq Scan`, parallel or not, on a large relation. Returns the scan's `filter` and the relation's `existing_indexes` |
| `estimated_rows_ceiling` | Root `Plan Rows` exceeds `max_estimated_rows` |
| `estimated_payload_bytes` | Root `Plan Rows × Plan Width` exceeds `max_estimated_bytes` |
| `planner_cost_ceiling` | Root `Total Cost` exceeds `max_planner_cost`. Returns the `dominant_node` |
| `dangerous_plan_node` | A `Nested Loop` with too many outer rows, or an oversized `Sort` / `Hash`. Per-worker rows under `Gather` are scaled to totals |
| `unbounded_read_large_relation` | A large relation is read with no index condition, no `LIMIT` above it and no aggregate above it. A window function does not count as an aggregate |
| `cagg_bypass` | An aggregate sits above a scan of a relation listed in `cagg_mappings`. Nodes that only de-duplicate (`DISTINCT`, an `IN` list) count only when the statement has a `GROUP BY` |
| `arbitrary_limit_warning` | Any `LIMIT` without `ORDER BY`, including inside a subquery, CTE or DML statement, but not inside `EXISTS (...)`. Exempt: the planner expects one row beneath it, or the query is marked `"existence": true` and uses `LIMIT 1` |
| `planner_guc_override` | The input sets a planner parameter. The statement is not run |

**Writes.** An `UPDATE`, `DELETE` or `INSERT` without `RETURNING` reports 0 rows and 0 width at its root, so the row and byte ceilings use what is fed into `ModifyTable` instead (`rows_written`, `bytes_written`). Writes are planned, never executed.

**Planner overrides.** Caught forms: `SET`, `ALTER ROLE / DATABASE / FUNCTION ... SET`, `CREATE FUNCTION ... SET`, `set_config('<setting>', ...)` anywhere in a statement or with a non-literal name, and any of these inside a `DO` block or function body. The statement kind comes from the parse tree, so `UPDATE t SET work_mem = $1` on a column of that name is unaffected, and `set_config('app.org_id', $1, true)` for row-level security is allowed.

**Range estimates.** `GENERIC_PLAN` does not know parameter values, so PostgreSQL applies fixed selectivities: an open-ended range (`created_at >= $1`) is one third of the table, a closed range (`>= $1 AND < $2`) is 0.5 %. On a large table, "recent rows" queries pass only with `ORDER BY ... LIMIT` on an indexed column or with a closed range. `SKILL.md` tells agents this up front. A hardcoded bound is priced by the same rules as a parameter; see [the zero-data model](#the-zero-data-model).

### Migrations

Each statement is run inside the transaction and the catalog is compared before and after, so these checks see what PostgreSQL actually did rather than what the text appears to say.

| Check | Fails when |
|---|---|
| `protected_object_violation` | A protected object is dropped, renamed, redefined or rewritten, or one of its columns is dropped or retyped |
| `ddl_lock_hazard` | A blocking pattern on a large relation (see below) |

| `hazard_type` | Pattern | Lock-safe alternative |
|---|---|---|
| `index_build_without_concurrently` | `CREATE INDEX` | `CREATE INDEX CONCURRENTLY` |
| `foreign_key_without_not_valid` | `ADD CONSTRAINT ... FOREIGN KEY` | Add it `NOT VALID`, then `VALIDATE CONSTRAINT` |
| `check_constraint_without_not_valid` | `ADD CONSTRAINT ... CHECK` | Add it `NOT VALID`, then `VALIDATE CONSTRAINT` |
| `set_not_null_full_scan` | `SET NOT NULL` on an existing column | First add and validate `CHECK (col IS NOT NULL)` |
| `table_rewrite` | Type change, volatile default, anything that replaces the table file | Avoid, or do it in steps |

## Configuration (`db-guard.yaml`)

Committed and human-owned. It holds policy only; table sizes always come from the snapshot. Unknown keys are errors. See [`examples/db-guard.yaml`](examples/db-guard.yaml).

| Key | Meaning |
|---|---|
| `snapshot.path`, `snapshot.max_age_days` | Where the snapshot is, relative to the file, and when it is stale |
| `large_relation_threshold.min_rows` / `min_bytes` | A relation is "large" if it meets either. Bytes are heap pages; TOAST is excluded |
| `ceilings.max_estimated_rows` | Rows returned or written |
| `ceilings.max_estimated_bytes` | Bytes returned or written |
| `ceilings.max_planner_cost` | Root `Total Cost` |
| `ceilings.max_nested_loop_outer_rows` | Outer row estimate of any `Nested Loop` |
| `ceilings.max_sort_hash_bytes` | Rows × width of any `Sort` / `Hash` node (default 64 MB) |
| `protected_objects` | `tables`, `continuous_aggregates`, `views`, `materialized_views`, `indexes` and `policies` that migrations may not drop, rename or alter. Names may be schema-qualified |
| `cagg_mappings` | For each raw relation, the aggregates that queries must use instead of aggregating it |
| `session_settings` | Settings applied to the evaluation session: `search_path`, and custom `namespace.name` settings that your views or functions read with `current_setting()` (for example `bookings.lang: "en"`). Nothing else is accepted; planner settings are refused. Values must be quoted strings |
| `agent.max_iterations` | How many `check` runs the agent gets before it must escalate |

## How it works

`check` starts or reuses a local PostgreSQL 18 container, loads the snapshot's DDL and statistics, and evaluates the whole payload in one transaction that is always rolled back:

```sql
BEGIN;
-- proposed migrations, in order
EXPLAIN (FORMAT JSON, GENERIC_PLAN, VERBOSE) <each proposed query>;
ROLLBACK;
```

`GENERIC_PLAN` plans parameterized queries without parameter values. Nothing is executed.

### The zero-data model

The snapshot contains:

- schema DDL from `pg_dump --schema-only` (tables, columns, types, constraints, indexes, views, policies);
- per relation: `relpages`, `reltuples`, `relallvisible`;
- per column: `null_frac`, `avg_width`, `n_distinct`, `correlation`;
- the source's planner cost settings (`random_page_cost`, `work_mem`, ...), so costs are priced as in production;
- the source session's `search_path`, so unqualified names resolve as they do there.

It never contains rows, and never contains the value-bearing statistics `most_common_vals`, `most_common_freqs`, `histogram_bounds`, `most_common_elems`, `most_common_elem_freqs`, `elem_count_histogram` or the range histograms. Those are not selected from `pg_stats` in the first place.

This is enforced three times:

1. `snapshot` sends only the fixed catalog queries in [`db_guard/snapshot.py`](db_guard/snapshot.py) (`QUERIES`). A test asserts the module has no other way to send SQL, and an integration test reads the source server's statement log to confirm no user table was read.
2. Before anything is written, `stats.sql` must pass a **whitelist** parser: every line must be exactly a `pg_restore_relation_stats` or `pg_restore_attribute_stats` call whose arguments are known names with numeric, boolean or identifier values. Anything else is refused.
3. `check` and `verify-snapshot` run the same gate again before loading. A snapshot that fails is reported as `SNAPSHOT_POISONED` and is not loaded.

Schema DDL is structural but can itself be informative (enum labels, `CHECK` constraints, column defaults, partition bounds). Review `schema.sql` if that matters to you. Object comments are not exported. Role names are not exported either, with one exception: a role named by a row-level-security policy gets a `NOLOGIN` stub so the policy loads. Other roles on the server, such as people's logins, are never read.

**What this costs in accuracy, and what it does not.**

- **Parameterized queries lose nothing.** For `WHERE country = $1` PostgreSQL's `GENERIC_PLAN` cannot use value frequencies or histograms on the live database either, because it does not know the value. It uses the column's distinct count and its fixed defaults, all of which the snapshot carries. On these queries the scrubbed snapshot reproduces the live generic plan (see [Benchmark](#benchmark)).
- **Hardcoded literals on skewed columns lose precision, by design.** `WHERE status = 'Cancelled'` is priced on the live database from that value's real frequency. Frequencies and histograms are exactly the statistics that can leak data, so the snapshot never holds them, and the literal is priced as an average value: rows divided by distinct values.
- **Hardcoded range bounds are priced as parameters.** Without a histogram PostgreSQL prices `col >= <constant>` at one half, so `col BETWEEN c1 AND c2` would come out as 0.5 + 0.5 - 1 = 0, one row, however wide the range. To prevent that collapse, `db-guard` plans literal bounds of `BETWEEN`, `<`, `<=`, `>` and `>=` in `WHERE` and `HAVING` as if they were parameters, so a hardcoded range gets the same estimate as the same range written with `$1` and `$2`. The report marks such a query with `range_literals_parameterized`. That estimate is the planner's default for an unknown range (0.5 % of the table for a closed one), which can be far below a range that is in fact wide.

### Why a custom PostgreSQL image

Stock PostgreSQL computes a table's row count as `(reltuples / relpages) × pages actually on disk`. A table with restored statistics and no rows therefore plans as one row at cost zero, and every query would pass. `db-guard` builds a small image, `postgres:18` plus a roughly 200-line C extension ([`db_guard/docker/db_guard_planner`](db_guard/docker/db_guard_planner)), that uses `get_relation_info_hook` to size tables and indexes from `pg_class` and to derive B-tree height from index size. Measured on the sample snapshot:

| Query on `events` (2.1M rows, 4.4 GB, 0 bytes on disk) | Stock PostgreSQL 18 | With the hook |
|---|---|---|
| `SELECT * FROM events` | Seq Scan, rows=1, cost 0.00 | Seq Scan, rows=2,100,000, cost 558,109 |
| `WHERE org_slug = $1` | Seq Scan, rows=1 | Bitmap scan on `events_org_slug_idx`, rows=420 |
| `WHERE created_at >= $1` | Seq Scan, rows=1 | Index Scan on `events_ts_idx`, rows=700,000 |

The image is built locally on first use and tagged by a hash of its sources.

### Isolation inside the engine

- The snapshot is loaded as `postgres`. Ownership of every schema object is then transferred to `db_guard_eval`, a login role with `NOSUPERUSER NOCREATEDB NOCREATEROLE`, and `check` connects directly as that role (not through `SET ROLE`, which `RESET ROLE` would undo). `ALTER SYSTEM`, `COPY ... TO/FROM PROGRAM`, server-side file access, untrusted extensions and C functions are refused by PostgreSQL itself.
- The container publishes its port on `127.0.0.1` only, with a random password per container.
- After the rollback the catalog is compared with its state before the run. Any difference discards the container and returns `ENGINE_STATE_CHANGED`.
- The manifest's planner settings are applied to the evaluation transaction and echoed in the report. They come from the human-made snapshot, so they are not a `planner_guc_override`; the same `SET` in a payload is.

## When the gate is blocked

A gate that sometimes guesses is not a gate. If anything needed for an exact plan is missing, `check` returns `blocked` (exit code 2) with the reason and the fix, and never falls back to regexes, heuristics or a mock planner.

```json
{
  "verdict": "blocked",
  "reason": "missing_prerequisites",
  "missing": [{
    "code": "SNAPSHOT_STALE",
    "detail": "Snapshot is 8.0 days old; the limit is 7 days.",
    "user_action": "Ask an engineer or the CI job to regenerate the snapshot: db-guard snapshot --dsn \"$READONLY_METADATA_DSN\" --out .db-guard/snapshot",
    "agent_fixable": false
  }]
}
```

| Code | Meaning |
|---|---|
| `CONFIG_MISSING`, `CONFIG_INVALID` | `db-guard.yaml` is absent or fails validation |
| `CONFIG_OBJECT_NOT_IN_SNAPSHOT` | The policy names a protected object or aggregate that is not in the schema |
| `SNAPSHOT_MISSING`, `SNAPSHOT_CORRUPT` | The directory or a file is absent, or hashes do not match `manifest.json` |
| `SNAPSHOT_STALE` | Older than `snapshot.max_age_days` |
| `SNAPSHOT_POISONED` | Failed the PII gate |
| `SNAPSHOT_LOAD_FAILED` | PostgreSQL 18 could not load the schema or statistics |
| `SESSION_SETTING_REJECTED` | PostgreSQL refused a value from `session_settings` or the snapshot's `search_path` |
| `RELATION_UNANALYZED` | A query or migration touches a table that was never analyzed on the source, so the snapshot has no statistics for it. Run `ANALYZE` there and re-snapshot |
| `POSTGRES_RUNTIME_UNAVAILABLE` | Docker is not installed or the daemon is not running |
| `ENGINE_STATE_CHANGED` | The engine's catalog differed after the rollback; the container was discarded |
| `ENGINE_*` | Engine image build, start, hook or connection problem |
| `NO_INPUT`, `INPUT_INVALID` | Nothing to evaluate, or the payload does not match the contract |
| `INVALID_SQL`, `UNANALYSABLE_SQL` | PostgreSQL rejected a statement: syntax error, unknown table or column, driver placeholders, several statements in one entry, transaction control |

`agent_fixable` is `true` only for defects in the payload the agent supplied. Everything else needs a human, and `SKILL.md` tells the agent to stop.

`snapshot` reports its own problems the same way: `SOURCE_UNREACHABLE`, `SOURCE_VERSION_UNSUPPORTED`, `SOURCE_LOCK_TIMEOUT`, `SOURCE_QUERY_FAILED`, `PG_DUMP_UNAVAILABLE`, `PG_DUMP_FAILED`.

## Limits

- Docker is the only runtime; there is no native PostgreSQL 18 mode.
- PostgreSQL only.
- Extensions outside the stock `postgres:18` image (PostGIS, pgvector, ...) are not available in the engine.
- Extended statistics (`CREATE STATISTICS`) are not exported.
- `cagg_bypass` has no raw-lookback allowance: any aggregate over a mapped raw relation fails.
- Inside a `DO` block or function body the planner-setting check is textual, so a body containing `UPDATE t SET work_mem = ...` on a column of that name is flagged.
- Statement shape (`LIMIT`, `ORDER BY`, `GROUP BY`) is read with `sqlglot`. A statement PostgreSQL accepts but `sqlglot` cannot parse is `blocked` only if its plan contains a `Limit`.
- A query whose literal range bound is what matches a partial index (`WHERE id > 2000000` against an index with that predicate) is planned as written, so the index is used; its range is then priced with the no-histogram rule above. The report flags it with `range_literals_kept_for_partial_index`.
- `$user` in a captured `search_path` resolves to the engine's evaluation role, not to your application's user. If your tables live in a schema named after a user, declare `search_path` in `session_settings`.
- `search_path` is captured from the snapshot session. If the snapshot role has its own `search_path`, that is what is captured; override it in `session_settings` if your application's differs.
- Custom settings stored on the database or on roles are never exported, because they can hold secrets. Declare the ones your schema needs in `session_settings`.
- Extension-member objects in the engine stay owned by `postgres`; a migration that alters one is rejected for lack of privilege and reported as `INVALID_SQL`.

## Development

```bash
git clone https://github.com/evalfirst/db-guard.git && cd db-guard
uv sync
uv run pytest          # needs Docker; tests fail rather than skip without it
```

The suite runs against the real engine. It covers the acceptance set (15 bad, 10 good, 5 blocked), writes and CTEs, anti-gaming cases, the PII gate, the evaluation role's privileges, a snapshot round-trip against a seeded source database, and TimescaleDB flattening against a real TimescaleDB source (this pulls `timescale/timescaledb:latest-pg17`).

| Path | Role |
|---|---|
| [`SKILL.md`](SKILL.md) | Agent contract |
| [`db_guard/cli.py`](db_guard/cli.py) | `check`, `snapshot`, `verify-snapshot`, `engine stop` |
| [`db_guard/runner.py`](db_guard/runner.py) | Prerequisites, the rolled-back evaluation, the report |
| [`db_guard/checks.py`](db_guard/checks.py) | Evaluators over planner JSON and catalog diffs; statement analysis |
| [`db_guard/engine.py`](db_guard/engine.py) | Container lifecycle, snapshot load, evaluation role, catalog reads |
| [`db_guard/snapshot.py`](db_guard/snapshot.py) | Exporter and TimescaleDB flattening |
| [`db_guard/scrub.py`](db_guard/scrub.py) | PII whitelist gate |
| [`db_guard/config.py`](db_guard/config.py) | Strict `db-guard.yaml` and manifest validation |
| [`db_guard/docker/`](db_guard/docker) | Engine image and the planner hook extension |
| [`examples/`](examples) | Example policy and the synthetic sample snapshot |

## Licence

MIT. See [`LICENSE`](LICENSE).
