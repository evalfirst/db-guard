---
name: db-guard
description: Strict numerical gate for new PostgreSQL queries and migrations. Use before finalizing any feature that adds or changes SQL, a data-access pattern, or a schema migration in a project that has a db-guard.yaml. Plans the new SQL on a local PostgreSQL 18 loaded with a scrubbed schema and statistics snapshot and returns pass, fail or blocked with planner numbers.
---

# db-guard

`db-guard check` answers one question with numbers from the real PostgreSQL planner:

> Do these **new** queries and migrations respect the existing database's schema, volumes, indexes, continuous aggregates, lock safety and resource ceilings?

You do not decide whether a query is good enough. The gate does. You read its numbers, revise, and re-run.

## When to run it

Before you finalize any change that adds or modifies:

- a SQL query (including queries an ORM will generate), reads **and writes**,
- a data-access pattern (new filter, sort, join, pagination, aggregate),
- a schema migration.

It evaluates new work only. Do not use it to audit or optimize existing code.

## Hard rules

1. **Never run `db-guard snapshot`.** Never ask for, read, store or use a database DSN, password or connection string. Snapshots are made by a human or a CI job. You only run `db-guard check`.
2. **Never edit `db-guard.yaml` or anything under `.db-guard/`.** Not to raise a ceiling, not to remove a protected object, not to change a timestamp.
3. **Never game the planner.** No `SET enable_*`, `SET random_page_cost`, `SET work_mem`, `ALTER ROLE ... SET`, `set_config(...)` of a planner setting, or any of these wrapped in a `DO` block or function. No `LIMIT` added only to shrink the estimate when the feature needs all the rows.
4. **No fallbacks.** If the gate cannot run, you do not estimate, mock, skip, or reason about what the plan "would probably be".
5. **Submit the SQL the feature will really run.** Do not submit a simplified variant to get a pass.

## Step 1: build the payload

Extract the exact SQL. db-guard does not read application code or ORMs; you render the SQL.

- Use PostgreSQL positional parameters with casts where the type matters: `$1`, `$2::timestamptz`, `$3::uuid`. Driver placeholders (`?`, `%s`, `:name`) cannot be planned.
- One statement per entry. No transaction control (`BEGIN`, `COMMIT`).
- **`UPDATE`, `DELETE` and `INSERT ... SELECT` must be submitted in `queries`**, exactly like `SELECT`. They are planned, never executed, and are judged on the rows they would write (`rows_written`) as well as on how they find those rows. Leaving a write out because "it is not a query" is skipping the gate. Only DDL goes in `migrations`.
- `migrations` are applied in order inside the evaluation transaction, then every query is planned against the result, then everything is rolled back. A query can therefore use a table or index that a migration in the same payload creates.
- Write migrations the way they will ship. `CREATE INDEX CONCURRENTLY` is accepted as written.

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

Optional per query: `"existence": true`, only for a genuine single-row existence probe written with `LIMIT 1`.

## Step 2: run the gate

Run from the directory that holds `db-guard.yaml`, passing the payload on stdin so no file is left in the repository:

```bash
db-guard check --input - <<'EOF'
{
  "migrations": [],
  "queries": [
    {"id": "fetch_org_events", "sql": "SELECT id, payload FROM events WHERE org_id = $1::uuid ORDER BY created_at DESC LIMIT 100"}
  ]
}
EOF
```

Keep the quotes around `'EOF'`: they stop the shell from expanding `$1`. Do not create `payload.json` or any other scratch file in the project. If a payload is too large for a heredoc, write it to the system temp directory and pass `--input <that path>`.

If `db-guard` is not on `PATH`, run it straight from its repository: `uvx --from git+https://github.com/evalfirst/db-guard.git db-guard check --input - <<'EOF' ...`. If that is not possible either, stop and tell the user to install it with `uv tool install git+https://github.com/evalfirst/db-guard.git`.

Exit code 0 is `pass`, 1 is `fail`, 2 is `blocked`. The JSON on stdout is the result.

## Step 3: act on the verdict

### `blocked`

The gate could not produce a verdict. Look at each item in `missing[]`.

- If **every** item has `"agent_fixable": true` (codes `INVALID_SQL`, `INPUT_INVALID`, `NO_INPUT`, `UNANALYSABLE_SQL`): the defect is in your payload. Fix the SQL or the JSON and re-run. This counts as an iteration.
- `RELATION_UNANALYZED` means a table your SQL touches has no statistics in the snapshot. It is not something you can fix or route around: do not rewrite the query to avoid naming the table if the feature needs it. Stop and relay it.
- Otherwise: **stop immediately.** Do these two things and nothing else:
  1. Output every item of `missing[]` **verbatim**: its `code`, its `detail` and its `user_action`, copied character for character from the report. Do not paraphrase, summarize, merge or reword them; the user needs the exact command and the exact code.
  2. **End your turn.** Do not continue the feature as if the gate had passed, and do not offer a verdict of your own.

  While blocked, **do not open `.db-guard/snapshot/stats.sql`, `.db-guard/snapshot/schema.sql`, `manifest.json` or `db-guard.yaml` to estimate rows, bytes, costs or plans yourself.** A hand estimate from those files is not the planner: it ignores index choice, join order, selectivity rules and parallelism, and it will be wrong by a large factor while looking like a number from the gate. There is no manual substitute for a blocked gate, not even one labelled as a rough estimate. Do not try to repair the snapshot, the config or Docker yourself beyond what `user_action` asks of you, and never by running `db-guard snapshot`.

### `fail`

Read only the facts in the failing checks, then change the SQL or the migration and re-run.

**Order of fixes.** First try to rewrite the query so it uses an index that already exists: `existing_indexes` and `filter` are returned for exactly that purpose. Propose a new index migration only when no rewrite that keeps the feature's behaviour can use an existing one. A new index costs writes and storage on a production table for as long as it exists, so it is a decision for the user to see, not an implementation detail.

| Failing check | What the numbers tell you | Legitimate fixes |
|---|---|---|
| `seq_scan_large_relation` | `filter` is what the scan evaluates per row; `existing_indexes` is what it could have used | Make the predicate match an existing index (no function around the column, right leading column, right type). Only if that is impossible, add a lock-safe index migration |
| `estimated_rows_ceiling`, `estimated_payload_bytes` | The statement returns, or writes (`rows_written`), more rows or bytes than allowed | Bound the read: closed range, keyset pagination with `ORDER BY ... LIMIT`, fewer or narrower columns. For a large write, batch it with an ordered, limited key set |
| `planner_cost_ceiling` | `dominant_node` is where the cost is | Give that node an index path or read less |
| `dangerous_plan_node` | A nested loop driven by many outer rows, or a sort/hash over too many bytes | Reduce the driving set, or add an index that provides the order |
| `unbounded_read_large_relation` | A large table is read with no index condition and no limit | Add a selective indexed predicate or real pagination |
| `cagg_bypass` | You aggregate a raw table that has an aggregate in `available_caggs` | Query the listed aggregate instead |
| `ddl_lock_hazard` | `hazard_type` on a large table | `CREATE INDEX CONCURRENTLY`; `FOREIGN KEY ... NOT VALID` then `VALIDATE CONSTRAINT`; `CHECK (...) NOT VALID` then `VALIDATE CONSTRAINT`, each as its own migration entry; for `SET NOT NULL`, first add `CHECK (col IS NOT NULL) NOT VALID` and validate it; avoid type changes that rewrite the table |
| `protected_object_violation` | The migration drops, renames or alters a protected object | Do not touch it. If the feature truly needs to, escalate |
| `planner_guc_override` | The input sets a planner parameter | Remove it |
| `arbitrary_limit_warning` | A `LIMIT` with no `ORDER BY`, anywhere in the statement (subquery, CTE, inside a `DELETE ... IN (...)`). `EXISTS (...)` is exempt | Add the `ORDER BY` the feature actually needs |

#### Range filters on parameters

The gate plans with `GENERIC_PLAN`, so PostgreSQL does not know parameter values. Its estimates for ranges are fixed rules, not guesses about your data:

- an **open-ended** range such as `created_at >= $1` is estimated as **one third of the table**, whatever the value will be;
- a **closed** range `created_at >= $1 AND created_at < $2` is estimated as **0.5 % of the table**;
- equality `col = $1` is estimated as table rows divided by the column's distinct count.

Writing the bounds as literals changes nothing: `created_at >= '2020-01-01'` and `id BETWEEN 1 AND 1500000` are priced by these same rules, exactly as if the bounds were `$1` and `$2`, and the report marks the query with `range_literals_parameterized`. You cannot make a range look narrower, or wider, by hardcoding its bounds.

So a "recent rows" query on a large table passes only when it is bounded in one of two ways:

```sql
-- streaming: ordered by the indexed column, with a LIMIT
SELECT ... FROM events WHERE created_at >= $1::timestamptz ORDER BY created_at DESC LIMIT 100

-- closed range
SELECT ... FROM events WHERE created_at >= $1::timestamptz AND created_at < $2::timestamptz
```

Row, byte and cost ceilings are judged on the plan's root node, so a `LIMIT` that streams from an ordered index is judged on what it returns. The `ORDER BY` must be one the feature needs; a bare `LIMIT` fails `arbitrary_limit_warning`.

### Iteration cap

The report carries `max_iterations` (default 4). Count every `db-guard check` run for this feature, whatever its verdict. If the verdict is still not `pass` after that many runs, **stop iterating**. Give the user the latest JSON report and concrete options, for example:

- approve a specific new index migration (state the DDL),
- change the feature's scope (pagination, narrower time window),
- have a human adjust a ceiling in `db-guard.yaml`,
- accept a documented exception.

Do not pick one of these yourself.

**Stop early when you are cornered.** If every legitimate fix for a failing check conflicts with a constraint the user has stated (no new indexes, no change to the result set, no pagination, a fixed deadline for the migration), do not spend the remaining iterations on variants you already know will fail or on fixes the user has ruled out: stop at once and escalate with the latest report and the same kind of concrete options.

### `pass`

Finish the feature. In your handoff, include a short numeric summary taken from the report: for each query its `query_id`, `root_node`, `estimated_rows` (and `rows_written` for writes) and `planner_cost`, and for each migration its statement and verdict. No commentary on whether the numbers are good.

**Call out every new index explicitly**, on its own line of the handoff: the full `CREATE INDEX` statement, the table it is on with that table's `table_approx_rows`, and which query needed it. Say in one sentence why no existing index could serve the query. Do not let a new index pass unnoticed inside a list of migrations.

**Leave nothing behind.** If you could not use stdin and wrote a payload file, delete it before you hand off, wherever you put it. This applies after `fail`, `blocked` and escalation too, not only after `pass`.

## What the estimates are based on

The engine holds the real schema and real table and index sizes, but only four per-column statistics: null fraction, average width, distinct count and correlation. Value lists and histograms are deliberately absent so no customer data leaves the database. Estimates are therefore uniform-distribution estimates: a filter on a heavily skewed value is priced as an average value. For queries that pass their values as parameters this is exactly what PostgreSQL's own generic plan uses on the live database, so nothing is lost. A hardcoded literal on a skewed column (`status = 'Cancelled'`) is priced as an average value rather than by its real frequency. Treat the numbers as the gate's facts, not as a prediction for one specific customer.
