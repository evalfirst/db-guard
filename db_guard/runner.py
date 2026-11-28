"""`db-guard check`: prerequisites -> engine -> rolled-back EXPLAIN -> verdict."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

import psycopg
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlglot.errors import SqlglotError

from . import checks, engine
from .config import Config, Snapshot, load_config, load_snapshot
from .report import EXIT_BLOCKED, EXIT_FAIL, EXIT_PASS, RUNTIME_UNAVAILABLE, Blocked, Missing, blocked_report

_FOREIGN_PLACEHOLDER = re.compile(r"(\?|%s|%\(\w+\)s|(?<![:\w]):[A-Za-z_]\w*)")


class QueryIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1)
    sql: str = Field(min_length=1)
    source: str | None = None
    existence: bool = False


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    migrations: list[str] = []
    queries: list[QueryIn] = []


def _input_error(code: str, detail: str, action: str) -> Missing:
    return Missing(code, detail, action, agent_fixable=True)


def parse_payload(text: str) -> Payload:
    contract = 'Pass JSON of the form {"migrations": ["<one DDL statement>", ...], "queries": [{"id": "...", "sql": "..."}]}.'
    try:
        payload = Payload.model_validate(json.loads(text))
    except json.JSONDecodeError as e:
        raise Blocked(_input_error("INPUT_INVALID", f"Input is not valid JSON: {e}", contract)) from e
    except ValidationError as e:
        errs = "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())
        raise Blocked(_input_error("INPUT_INVALID", f"Input does not match the contract: {errs}", contract)) from e
    if not payload.migrations and not payload.queries:
        raise Blocked(
            _input_error(
                "NO_INPUT",
                "No SQL or DDL was supplied to evaluate.",
                "Extract the exact new queries and migrations for the feature and pass them in. " + contract,
            )
        )
    ids = [q.id for q in payload.queries]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        raise Blocked(_input_error("INPUT_INVALID", f"Duplicate query ids: {', '.join(dupes)}", "Give every query a unique id."))
    return payload


def _invalid_sql(label: str, message: str, sql: str) -> Missing:
    action = (
        "Fix the statement so PostgreSQL 18 can plan it against the snapshot schema. "
        "Tables or columns that do not exist yet must be created by a statement in `migrations`."
    )
    if _FOREIGN_PLACEHOLDER.search(sql):
        action = (
            "Render the statement with PostgreSQL positional parameters ($1, $2::timestamptz). "
            "Driver placeholders such as ?, %s or :name cannot be planned. " + action
        )
    return _input_error("INVALID_SQL", f"{label}: {message}", action)


def _pg_message(e: psycopg.Error) -> str:
    primary = e.diag.message_primary or str(e).strip()
    return f"{primary} (SQLSTATE {e.sqlstate})" if e.sqlstate else primary


def _analyse(label: str, sql: str, invalid: list[Missing]) -> checks.Statement | None:
    try:
        st = checks.analyse_statement(sql)
    except SqlglotError as e:
        invalid.append(_invalid_sql(label, f"statement could not be tokenised: {e}", sql))
        return None
    if st.txn_control:
        invalid.append(
            _input_error(
                "INVALID_SQL",
                f"{label}: transaction control ({st.txn_control}) is not allowed; db-guard evaluates everything in one rolled-back transaction.",
                "Remove the transaction control statement from the input.",
            )
        )
        return None
    return st


def _explain(conn: psycopg.Connection, sql: str) -> dict:
    """Root plan node of EXPLAIN (GENERIC_PLAN) for one statement, in its own savepoint."""
    with conn.transaction():
        row = engine.execute_single(conn, "EXPLAIN (FORMAT JSON, GENERIC_PLAN, VERBOSE) " + sql).fetchone()
    plan = row[0]
    if isinstance(plan, str):
        plan = json.loads(plan)
    return plan[0]["Plan"]


def _partial_indexes_used(root: dict, state: checks.State) -> set[str]:
    partial = {
        state.rels[oid].name for oid, (_, definition) in state.indexes.items() if " WHERE " in definition and oid in state.rels
    }
    if not partial:
        return set()
    return {n["Index Name"] for n, _ in checks._walk(root) if n.get("Index Name") in partial}


def _verdict(check_list: list[dict]) -> str:
    return "pass" if all(c["pass"] for c in check_list) else "fail"


def evaluate(eng: engine.Engine, snap: Snapshot, cfg: Config, payload: Payload) -> dict:
    invalid: list[Missing] = []
    migrations = [_analyse(f"migration #{i + 1}", sql, invalid) for i, sql in enumerate(payload.migrations)]
    queries = [_analyse(f"query '{q.id}'", q.sql, invalid) for q in payload.queries]
    if invalid:
        raise Blocked(invalid)

    migration_results: list[dict] = []
    query_results: list[dict] = []

    with eng.connect() as conn:
        # The source's planner settings, local to this transaction.  These come from the
        # human-made snapshot, not from the payload, so planner_guc_override does not apply.
        applied = engine.apply_session_settings(conn, snap.manifest.planner_settings)

        # Name resolution and application settings: the source's search_path from the
        # snapshot, then whatever a human declared in db-guard.yaml (which wins).
        session = {}
        if snap.manifest.search_path:
            session["search_path"] = snap.manifest.search_path
        session.update(cfg.session_settings)
        try:
            session_applied = engine.apply_session_settings(conn, session)
        except psycopg.Error as e:
            conn.rollback()
            raise Blocked(
                Missing(
                    "SESSION_SETTING_REJECTED",
                    f"PostgreSQL refused a session setting from db-guard.yaml or the snapshot: {_pg_message(e)}",
                    "Correct `session_settings` in db-guard.yaml. Only search_path and custom "
                    "'namespace.name' settings are allowed.",
                )
            ) from e

        initial = engine.load_state(conn)
        protected, unknown = checks.resolve_protected(initial, cfg)
        cagg_map, unknown_cagg = checks.resolve_cagg_mappings(initial, cfg)
        if unknown or unknown_cagg:
            conn.rollback()
            raise Blocked(
                Missing(
                    "CONFIG_OBJECT_NOT_IN_SNAPSHOT",
                    "db-guard.yaml names objects that do not exist in the snapshot schema: "
                    + ", ".join(unknown + unknown_cagg),
                    "Correct the names in db-guard.yaml, or regenerate the snapshot if the schema changed.",
                )
            )

        # Relations the source never analyzed carry no statistics, so nothing that
        # touches one can be judged.  oid -> qualified name.
        unanalyzed = {
            r.oid: r.qualified for ref in snap.manifest.unanalyzed_relations for r in initial.find(ref, "rmp")
        }
        touched: dict[str, list[str]] = {}
        prints = engine.fingerprints(conn, list(unanalyzed))

        state = initial
        for i, st in enumerate(migrations):
            entry = {"migration_index": i, "ddl_statement": st.sql.strip()}
            if st.forbidden_guc:
                entry.update(verdict="fail", checks=[checks.guc_failure(st)])
                migration_results.append(entry)
                continue
            try:
                with conn.transaction():
                    engine.execute_single(conn, st.exec_sql)
            except psycopg.Error as e:
                invalid.append(_invalid_sql(f"migration #{i + 1}", _pg_message(e), st.sql))
                break
            after = engine.load_state(conn)
            if unanalyzed:
                prints_after = engine.fingerprints(conn, list(unanalyzed))
                for oid, name in unanalyzed.items():
                    if prints.get(oid) != prints_after.get(oid):
                        touched.setdefault(name, []).append(f"migration #{i + 1}")
                prints = prints_after
            result = checks.ddl_checks(state, after, st, cfg, protected)
            result.append({"name": "planner_guc_override", "pass": True})
            entry.update(verdict=_verdict(result), checks=result)
            migration_results.append(entry)
            state = after

        if not invalid:
            # CAGG targets may have been created by the migrations.
            cagg_map, _ = checks.resolve_cagg_mappings(state, cfg)
            for q, st in zip(payload.queries, queries):
                entry: dict = {"query_id": q.id}
                if q.source:
                    entry["source"] = q.source
                if st.forbidden_guc:
                    entry.update(verdict="fail", plan_summary=None, checks=[checks.guc_failure(st)])
                    query_results.append(entry)
                    continue
                # The statement exactly as written decides whether the SQL is valid.
                try:
                    root = _explain(conn, st.sql)
                except psycopg.Error as e:
                    invalid.append(_invalid_sql(f"query '{q.id}'", _pg_message(e), st.sql))
                    continue

                # Hardcoded range bounds are planned as parameters; see
                # checks.parameterize_range_literals for why.
                planned_sql, replaced = checks.parameterize_range_literals(st.sql)
                if replaced:
                    try:
                        generic_root = _explain(conn, planned_sql)
                    except psycopg.Error:
                        # e.g. the bound's type cannot be inferred once it is a parameter
                        entry["warnings"] = ["range_literals_not_parameterized"]
                    else:
                        kept = _partial_indexes_used(root, state) - _partial_indexes_used(generic_root, state)
                        if kept:
                            # A partial index is matched through the literal itself.
                            entry["warnings"] = ["range_literals_kept_for_partial_index"]
                            entry["partial_indexes"] = sorted(kept)
                        else:
                            root = generic_root
                            entry["range_literals_parameterized"] = replaced

                if unanalyzed:
                    # every plan node that names a relation: scans and write targets alike
                    for node, _ in checks._walk(root):
                        rel = state.by_name(node.get("Schema"), node["Relation Name"]) if node.get("Relation Name") else None
                        if rel is not None and rel.oid in unanalyzed:
                            label = f"query '{q.id}'"
                            if label not in touched.setdefault(unanalyzed[rel.oid], []):
                                touched[unanalyzed[rel.oid]].append(label)

                shape = checks.query_shape(st.sql)
                if not shape.parsed and any(n["Node Type"] == "Limit" for n, _ in checks._walk(root)):
                    invalid.append(
                        _input_error(
                            "UNANALYSABLE_SQL",
                            f"query '{q.id}': PostgreSQL planned a LIMIT but db-guard could not read the statement's LIMIT/ORDER BY shape.",
                            "Simplify the statement's syntax (it must parse as standard PostgreSQL SELECT ... ORDER BY ... LIMIT).",
                        )
                    )
                    continue
                result = checks.planner_checks(root, state, cfg, cagg_map, shape, q.id, q.existence)
                result.append({"name": "planner_guc_override", "pass": True})
                entry.update(verdict=_verdict(result), plan_summary=checks.plan_summary(root), checks=result)
                query_results.append(entry)

        conn.rollback()
        final = engine.load_state(conn)
        conn.rollback()

    if final != initial:
        eng.remove()
        raise Blocked(
            Missing(
                "ENGINE_STATE_CHANGED",
                "A statement changed the engine's catalog outside the rolled-back transaction; the engine was discarded.",
                "Re-run db-guard check; the engine is rebuilt from the snapshot. If this repeats, a human "
                "should review the submitted statements: none may commit or act outside the transaction.",
            )
        )
    if touched:
        regen = f'db-guard snapshot --dsn "$READONLY_METADATA_DSN" --out {snap.directory.as_posix()}'
        blockers = [
            Missing(
                "RELATION_UNANALYZED",
                f"{', '.join(labels)} touch{'es' if len(labels) == 1 else ''} {name}, which has no statistics "
                "in the snapshot because it was never analyzed on the source. Its size is unknown, so no "
                "plan involving it can be judged.",
                f"Run `ANALYZE {name};` on the source database, then regenerate the snapshot: {regen}",
            )
            for name, labels in sorted(touched.items())
        ]
        raise Blocked(blockers + invalid)
    if invalid:
        raise Blocked(invalid)

    everything = migration_results + query_results
    return {
        "verdict": "pass" if all(r["verdict"] == "pass" for r in everything) else "fail",
        "snapshot_age_hours": round(snap.age_hours, 1),
        "max_iterations": cfg.agent.max_iterations,
        "planner_settings": applied,
        "session_settings": session_applied,
        "migrations": migration_results,
        "results": query_results,
    }


def run_check(
    config_path: Path,
    input_text: str | None,
    *,
    ephemeral: bool = False,
    now: datetime | None = None,
) -> tuple[dict, int]:
    """Full gate.  Never raises for expected conditions: returns (report, exit code)."""
    items: list[Missing] = []
    cfg = snap = None
    try:
        cfg = load_config(config_path)
    except Blocked as b:
        items += b.items
    if cfg is not None:
        try:
            snap_dir = (config_path.parent / cfg.snapshot.path).resolve()
            snap = load_snapshot(snap_dir, cfg.snapshot.max_age_days, now)
        except Blocked as b:
            items += b.items
    if items:
        # Report every missing prerequisite at once.
        if not engine.docker_available():
            items.append(RUNTIME_UNAVAILABLE)
        return blocked_report(items), EXIT_BLOCKED

    try:
        if input_text is None or not input_text.strip():
            raise Blocked(
                _input_error(
                    "NO_INPUT",
                    "No SQL or DDL was supplied to evaluate.",
                    "Pass the payload with --input <file> or on stdin.",
                )
            )
        payload = parse_payload(input_text)
        eng = engine.acquire(snap, engine.project_id(config_path))
        try:
            report = evaluate(eng, snap, cfg, payload)
        finally:
            if ephemeral:
                eng.remove()
    except Blocked as b:
        return blocked_report(b.items), EXIT_BLOCKED
    except psycopg.OperationalError as e:
        return (
            blocked_report(
                [
                    Missing(
                        "ENGINE_UNREACHABLE",
                        f"Lost the connection to the PostgreSQL 18 engine: {str(e).strip()}",
                        "Run `db-guard engine stop` and re-run db-guard check.",
                    )
                ]
            ),
            EXIT_BLOCKED,
        )
    return report, EXIT_PASS if report["verdict"] == "pass" else EXIT_FAIL
