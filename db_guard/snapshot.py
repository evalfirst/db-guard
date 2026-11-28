"""`db-guard snapshot`: export schema DDL and scrubbed statistics.  Human / CI only.

This module never reads rows from user tables.  Every query it sends is one of
the fixed catalog queries in QUERIES, executed through `_catalog()`; the schema
comes from `pg_dump --schema-only`.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict

from . import engine, scrub
from .config import PLANNER_SETTINGS, build_manifest, valid_search_path, write_snapshot
from .report import Blocked, Missing

MIN_SOURCE_MAJOR, MAX_SOURCE_MAJOR = 14, 18

_USER_NS = "n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname !~ '^pg_t(oast|emp)'"

QUERIES = {
    "version": "SELECT pg_catalog.current_setting('server_version_num')::int, pg_catalog.current_setting('server_version')",
    # One named setting.  pg_db_role_setting is deliberately not read: custom settings
    # stored there can hold secrets, so teams declare the ones they need in db-guard.yaml.
    "search_path": "SELECT pg_catalog.current_setting('search_path')",
    "timescale": "SELECT e.extversion FROM pg_catalog.pg_extension e WHERE e.extname = 'timescaledb'",
    # Only roles that row-level-security policies name.  The server's other roles
    # (people's logins, service accounts) are never read.
    "policy_roles": """
        SELECT DISTINCT r.rolname
        FROM pg_catalog.pg_policy p
        JOIN pg_catalog.pg_roles r ON r.oid = ANY(p.polroles)
        WHERE r.rolname !~ '^pg_'
        ORDER BY 1""",
    "planner_settings": "SELECT s.name, pg_catalog.current_setting(s.name) FROM pg_catalog.pg_settings s WHERE s.name = ANY(%s)",
    "relations": f"""
        SELECT c.oid::bigint, n.nspname, c.relname, c.relkind::text, c.relpages::bigint,
               c.reltuples::float8, c.relallvisible::bigint
        FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        WHERE {_USER_NS} AND c.relkind IN ('r', 'm', 'i', 'v')""",
    "indexes": f"""
        SELECT i.indexrelid::bigint, i.indrelid::bigint, pg_catalog.pg_get_indexdef(i.indexrelid)
        FROM pg_catalog.pg_index i
        JOIN pg_catalog.pg_class c ON c.oid = i.indrelid
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        WHERE {_USER_NS}""",
    # Only the four non-value columns are selected; pg_stats' value-bearing
    # columns (most_common_vals, histogram_bounds, ...) are never requested.
    "column_stats": """
        SELECT s.schemaname, s.tablename, s.attname, s.inherited,
               s.null_frac::float8, s.avg_width::int, s.n_distinct::float8, s.correlation::float8
        FROM pg_catalog.pg_stats s
        WHERE s.schemaname NOT IN ('pg_catalog', 'information_schema')""",
    "columns": """
        SELECT a.attrelid::bigint, a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod)
        FROM pg_catalog.pg_attribute a
        WHERE a.attrelid = ANY(%s) AND a.attnum > 0 AND NOT a.attisdropped
        ORDER BY a.attrelid, a.attnum""",
    # TimescaleDB: only its documented information views, plus pg_inherits for chunk
    # membership, so the exporter does not depend on TimescaleDB's internal catalog layout.
    "inherits": "SELECT i.inhparent::bigint, i.inhrelid::bigint FROM pg_catalog.pg_inherits i",
    "ts_hypertables": "SELECT h.hypertable_schema, h.hypertable_name FROM timescaledb_information.hypertables h",
    "ts_caggs": """
        SELECT a.view_schema, a.view_name, a.materialization_hypertable_schema, a.materialization_hypertable_name
        FROM timescaledb_information.continuous_aggregates a""",
}

_PG_ENV = {
    "host": "PGHOST", "hostaddr": "PGHOSTADDR", "port": "PGPORT", "dbname": "PGDATABASE",
    "user": "PGUSER", "password": "PGPASSWORD", "sslmode": "PGSSLMODE", "sslrootcert": "PGSSLROOTCERT",
    "sslcert": "PGSSLCERT", "sslkey": "PGSSLKEY", "options": "PGOPTIONS",
    "channel_binding": "PGCHANNELBINDING", "connect_timeout": "PGCONNECT_TIMEOUT",
    "application_name": "PGAPPNAME", "gssencmode": "PGGSSENCMODE", "target_session_attrs": "PGTARGETSESSIONATTRS",
}  # fmt: skip

TIME_BUCKET_STUB = """\
-- TimescaleDB is flattened to plain PostgreSQL; time_bucket() is stubbed so queries still plan.
CREATE FUNCTION public.time_bucket(bucket_width interval, ts timestamp with time zone) RETURNS timestamp with time zone
    LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$ SELECT pg_catalog.date_bin(bucket_width, ts, TIMESTAMPTZ '2000-01-03 00:00:00+00') $$;
CREATE FUNCTION public.time_bucket(bucket_width interval, ts timestamp without time zone) RETURNS timestamp without time zone
    LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$ SELECT pg_catalog.date_bin(bucket_width, ts, TIMESTAMP '2000-01-03 00:00:00') $$;
CREATE FUNCTION public.time_bucket(bucket_width interval, ts date) RETURNS date
    LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$ SELECT pg_catalog.date_bin(bucket_width, ts::timestamp, TIMESTAMP '2000-01-03 00:00:00')::date $$;
CREATE FUNCTION public.time_bucket(bucket_width bigint, ts bigint) RETURNS bigint
    LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$ SELECT (ts / bucket_width) * bucket_width $$;
CREATE FUNCTION public.time_bucket(bucket_width integer, ts integer) RETURNS integer
    LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$ SELECT (ts / bucket_width) * bucket_width $$;
"""

_DUMP_HEADER = re.compile(r"^--\n-- (?:Data for )?Name: .*\n--\n", re.M)
_TS_INTERNAL = re.compile(r"_timescaledb_|timescaledb_information|timescaledb_experimental")
_TS_EXTENSION = re.compile(r"^-- Name: (EXTENSION )?timescaledb;", re.M)


def _catalog(conn: psycopg.Connection, name: str, params: tuple = ()) -> list[tuple]:
    """The only path by which this module sends SQL to the source database."""
    return conn.execute(QUERIES[name], params or None).fetchall()


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _ident(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _real(value: float) -> str:
    return format(float(value), ".9g")


def relation_line(schema: str, name: str, relpages: int, reltuples: float, relallvisible: int) -> str:
    return (
        "SELECT pg_catalog.pg_restore_relation_stats("
        f"'schemaname', {_lit(schema)}, 'relname', {_lit(name)}, "
        f"'relpages', {int(relpages)}::integer, 'reltuples', {_real(reltuples)}::real, "
        f"'relallvisible', {int(relallvisible)}::integer);"
    )


def attribute_line(
    schema: str,
    table: str,
    column: str,
    inherited: bool,
    null_frac: float | None,
    avg_width: int | None,
    n_distinct: float | None,
    correlation: float | None,
) -> str:
    parts = [
        f"'schemaname', {_lit(schema)}",
        f"'relname', {_lit(table)}",
        f"'attname', {_lit(column)}",
        f"'inherited', {'true' if inherited else 'false'}",
    ]
    if null_frac is not None:
        parts.append(f"'null_frac', {_real(null_frac)}::real")
    if avg_width is not None:
        parts.append(f"'avg_width', {int(avg_width)}::integer")
    if n_distinct is not None:
        parts.append(f"'n_distinct', {_real(n_distinct)}::real")
    if correlation is not None:
        parts.append(f"'correlation', {_real(correlation)}::real")
    return "SELECT pg_catalog.pg_restore_attribute_stats(" + ", ".join(parts) + ");"


# --------------------------------------------------------------------------- #
# pg_dump
# --------------------------------------------------------------------------- #


def _local_pg_dump() -> tuple[str, int] | None:
    path = shutil.which("pg_dump")
    if not path:
        return None
    try:
        out = subprocess.run([path, "--version"], capture_output=True, timeout=20).stdout.decode()
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"\) (\d+)", out)  # "pg_dump (PostgreSQL) 17.7"
    return (path, int(m.group(1))) if m else None


DEFAULT_LOCK_WAIT_TIMEOUT_MS = 5000


def _lock_timeout(what: str, timeout_ms: int, detail: str) -> Blocked:
    return Blocked(
        Missing(
            "SOURCE_LOCK_TIMEOUT",
            f"{what} could not get a lock on the source within {timeout_ms} ms and stopped rather than "
            f"queue behind other sessions: {detail}",
            "Retry when no DDL or long exclusive lock is running on the source, snapshot a replica, "
            "or raise --lock-wait-timeout-ms.",
        )
    )


def dump_flags(dump_major: int, timescale: bool, lock_wait_timeout_ms: int) -> list[str]:
    flags = [
        "--schema-only", "--no-owner", "--no-privileges", "--no-comments", "--no-publications",
        "--no-subscriptions", "--no-security-labels", "--no-tablespaces",
        # pg_dump takes ACCESS SHARE on every table.  Behind a pending ACCESS EXCLUSIVE
        # lock it would queue, and other sessions would queue behind it; fail fast instead.
        f"--lock-wait-timeout={int(lock_wait_timeout_ms)}",
    ]  # fmt: skip
    if dump_major >= 18:
        flags.append("--no-statistics")
    if timescale:
        flags += ["--exclude-schema=_timescaledb_*", "--exclude-schema=timescaledb_*"]
    return flags


LOOPBACK_HOSTS = ("", "localhost", "127.0.0.1", "::1")


def docker_pg_dump_command(
    tag: str, pg_env: dict[str, str], flags: list[str], platform: str | None = None
) -> tuple[list[str], dict[str, str]]:
    """`docker run ... pg_dump` for a source the local pg_dump is too old for.

    Returns (command, PG* environment).  Values are passed by name (`-e PGPASSWORD`), so
    no credential appears on the command line.

    A source on this machine's loopback needs different routing per platform:

    - Linux: `host.docker.internal` resolves to the docker0 bridge address, and a port
      published on 127.0.0.1 only (as a local database or a test container usually is)
      refuses connections from there.  The container therefore shares the host's network
      namespace and connects to loopback directly.
    - macOS / Windows: Docker runs in a VM where `--network host` means the VM, not the
      machine, so the source is reached through `host.docker.internal`.
    """
    platform = sys.platform if platform is None else platform
    env = dict(pg_env)
    cmd = [engine.docker_bin(), "run", "--rm"]
    if env.get("PGHOST", "") in LOOPBACK_HOSTS and platform.startswith("linux"):
        cmd += ["--network", "host"]
        # An empty host would make libpq look for a Unix socket inside the container.
        env["PGHOST"] = env.get("PGHOST") or "127.0.0.1"
    else:
        cmd += ["--add-host", "host.docker.internal:host-gateway"]
        if env.get("PGHOST", "") in LOOPBACK_HOSTS:
            env["PGHOST"] = "host.docker.internal"
    for key in env:
        cmd += ["-e", key]
    cmd += [tag, "pg_dump", *flags]
    return cmd, env


def _dump_schema(dsn: str, server_major: int, timescale: bool, lock_wait_timeout_ms: int) -> str:
    params = conninfo_to_dict(dsn)
    unknown = [k for k in params if k not in _PG_ENV]
    if unknown:
        raise Blocked(
            Missing(
                "DSN_UNSUPPORTED",
                f"The DSN uses connection parameters db-guard cannot pass to pg_dump: {', '.join(unknown)}.",
                "Use a DSN with host, port, dbname, user, password and ssl* parameters only.",
            )
        )
    pg_env = {_PG_ENV[k]: str(v) for k, v in params.items() if v is not None}

    def flags(dump_major: int) -> list[str]:
        return dump_flags(dump_major, timescale, lock_wait_timeout_ms)

    local = _local_pg_dump()
    if local and local[1] >= server_major:
        cmd = [local[0], *flags(local[1])]
        env = {**os.environ, **pg_env}
    else:
        host = pg_env.get("PGHOST", "")
        if host.startswith("/") or not engine.docker_available():
            have = f"pg_dump {local[1]}" if local else "no pg_dump"
            raise Blocked(
                Missing(
                    "PG_DUMP_UNAVAILABLE",
                    f"The source server is PostgreSQL {server_major} but this machine has {have}, "
                    "and the Docker engine image cannot be used as a substitute here.",
                    f"Install PostgreSQL client tools version {server_major} or newer, or start Docker.",
                )
            )
        tag = engine.ensure_image()
        cmd, pg_env = docker_pg_dump_command(tag, pg_env, flags(18))
        env = {**os.environ, **pg_env}

    proc = subprocess.run(cmd, capture_output=True, env=env, timeout=1800)
    stderr = proc.stderr.decode(errors="replace")
    # pg_dump enforces --lock-wait-timeout as a statement timeout on its LOCK TABLE.
    if proc.returncode != 0 and re.search(
        r"lock timeout|lock not available|statement timeout[\s\S]*LOCK TABLE", stderr, re.I
    ):
        raise _lock_timeout("pg_dump", lock_wait_timeout_ms, stderr.strip()[-300:])
    if proc.returncode != 0:
        raise Blocked(
            Missing(
                "PG_DUMP_FAILED",
                "pg_dump --schema-only failed: " + proc.stderr.decode(errors="replace").strip()[-600:],
                "Check that the snapshot role can connect and has SELECT privilege (or pg_read_all_data) "
                "on the schemas to export; pg_dump needs it to lock tables even for a schema-only dump.",
            )
        )
    return proc.stdout.decode("utf-8").replace("\r\n", "\n")


def referenced_roles(candidates: list[str], dump: str) -> list[str]:
    """Roles that need a stub so the dumped DDL loads: those a statement in it names.

    A policy role whose policy was not dumped (excluded schema, flattened object)
    is left out, so no role name reaches schema.sql unless the schema itself uses it.
    """
    out = []
    for role in candidates:
        if re.search(r'(?<![\w"])"?' + re.escape(role) + r'"?(?![\w"])', dump):
            out.append(role)
    return out


def _strip_timescale(dump: str) -> str:
    """Drop every dumped object that refers to TimescaleDB internals."""
    cuts = [m.start() for m in _DUMP_HEADER.finditer(dump)]
    if not cuts:
        return dump
    blocks = [dump[: cuts[0]]] + [dump[a:b] for a, b in zip(cuts, cuts[1:] + [len(dump)])]
    kept = [blocks[0]]
    for block in blocks[1:]:
        if _TS_INTERNAL.search(block) or _TS_EXTENSION.search(block):
            continue
        kept.append(block)
    return "".join(kept)


# --------------------------------------------------------------------------- #
# Statistics
# --------------------------------------------------------------------------- #


def _index_signature(definition: str) -> str:
    unique = "U" if definition.startswith("CREATE UNIQUE") else "N"
    return unique + definition.partition(" USING ")[2]


def _merge_column_stats(parts: list[tuple[float, tuple]]) -> tuple:
    """Combine per-chunk (rows, (null_frac, avg_width, n_distinct, correlation)) into one."""
    total = sum(rows for rows, _ in parts)
    if total <= 0:
        return (None, None, None, None)

    def weighted(i: int) -> float | None:
        vals = [(rows, s[i]) for rows, s in parts if s[i] is not None]
        w = sum(r for r, _ in vals)
        return sum(r * v for r, v in vals) / w if w > 0 else None

    null_frac = weighted(0)
    avg_width = weighted(1)
    correlation = weighted(3)

    nd = [(rows, s[2]) for rows, s in parts if s[2] is not None]
    n_distinct = None
    if nd:
        absolute = [(-v * rows if v < 0 else v) for rows, v in nd]
        if all(v < 0 for _, v in nd):
            # every chunk scales with its row count: distinct values add up
            n_distinct = -min(1.0, sum(absolute) / total)
        else:
            n_distinct = min(max(absolute), total)
    return (null_frac, round(avg_width) if avg_width is not None else None, n_distinct, correlation)


@dataclass
class Source:
    """Everything read from the source database's catalogs."""

    version_num: int
    version: str
    ts_version: str | None
    roles: list[str]
    search_path: str | None
    planner: dict[str, str]
    relations: list[tuple]
    indexes: list[tuple]
    col_stats: list[tuple]
    hypertables: list[tuple] = field(default_factory=list)
    inherits: list[tuple] = field(default_factory=list)
    caggs: list[tuple] = field(default_factory=list)
    view_columns: dict[int, list[tuple[str, str]]] = field(default_factory=dict)

    @property
    def major(self) -> int:
        return self.version_num // 10000


def _collect(conn: psycopg.Connection) -> Source:
    version_num, version = _catalog(conn, "version")[0]
    if not MIN_SOURCE_MAJOR <= version_num // 10000 <= MAX_SOURCE_MAJOR:
        raise Blocked(
            Missing(
                "SOURCE_VERSION_UNSUPPORTED",
                f"Source server is PostgreSQL {version}; db-guard supports {MIN_SOURCE_MAJOR}-{MAX_SOURCE_MAJOR}.",
                "Snapshot a supported PostgreSQL version.",
            )
        )
    ts_rows = _catalog(conn, "timescale")
    src = Source(
        version_num=version_num,
        version=version,
        ts_version=ts_rows[0][0] if ts_rows else None,
        roles=[r[0] for r in _catalog(conn, "policy_roles")],
        search_path=_catalog(conn, "search_path")[0][0],
        planner=dict(_catalog(conn, "planner_settings", (list(PLANNER_SETTINGS),))),
        relations=_catalog(conn, "relations"),
        indexes=[],
        col_stats=_catalog(conn, "column_stats"),
    )
    if src.ts_version:
        # pg_get_indexdef() waits on the table's lock, so index definitions are read only
        # where flattening needs them (matching chunk indexes to their parent index).
        src.indexes = _catalog(conn, "indexes")
        src.hypertables = _catalog(conn, "ts_hypertables")
        src.inherits = _catalog(conn, "inherits")
        src.caggs = _catalog(conn, "ts_caggs")
        by_name = {(r[1], r[2]): r[0] for r in src.relations}
        view_oids = [by_name[(c[0], c[1])] for c in src.caggs if (c[0], c[1]) in by_name]
        if view_oids:
            for relid, attname, typ in _catalog(conn, "columns", (view_oids,)):
                src.view_columns.setdefault(relid, []).append((attname, typ))
    return src


def session_options(dsn: str, lock_wait_timeout_ms: int) -> str:
    """`options` for the catalog session: the DSN's own, then db-guard's.

    Some providers route on this parameter (Neon's `options=endpoint=...`), so it must
    survive.  db-guard's settings come last and therefore win over a conflicting -c.
    """
    existing = (conninfo_to_dict(dsn).get("options") or "").strip()
    ours = f"-c default_transaction_read_only=on -c lock_timeout={int(lock_wait_timeout_ms)}"
    return f"{existing} {ours}" if existing else ours


def export(
    dsn: str,
    out_dir: Path,
    now: datetime | None = None,
    *,
    lock_wait_timeout_ms: int = DEFAULT_LOCK_WAIT_TIMEOUT_MS,
) -> dict:
    """Write schema.sql, stats.sql and manifest.json to out_dir.  Returns the manifest."""
    try:
        conn = psycopg.connect(
            dsn,
            autocommit=True,
            options=session_options(dsn, lock_wait_timeout_ms),
            connect_timeout=15,
        )
    except psycopg.Error as e:
        raise Blocked(
            Missing(
                "SOURCE_UNREACHABLE",
                f"Could not connect to the source database: {str(e).strip()}",
                "Check the DSN and network route. Only an engineer or CI job should run `db-guard snapshot`.",
            )
        ) from e
    try:
        src = _collect(conn)
    except (psycopg.errors.LockNotAvailable, psycopg.errors.QueryCanceled) as e:
        raise _lock_timeout("A catalog query", lock_wait_timeout_ms, str(e).strip().splitlines()[0]) from e
    except psycopg.Error as e:
        raise Blocked(
            Missing(
                "SOURCE_QUERY_FAILED",
                f"A catalog query failed on the source database: {str(e).strip().splitlines()[0]}",
                "Check the snapshot role's privileges. If the source runs an unsupported TimescaleDB version, report it.",
            )
        ) from e
    finally:
        conn.close()

    version, version_num, ts_version, roles = src.version, src.version_num, src.ts_version, src.roles
    major, relations, indexes = src.major, src.relations, src.indexes
    rel_by_name = {(r[1], r[2]): r for r in relations}
    rel_by_oid = {r[0]: r for r in relations}
    planner = {k: v for k, v in src.planner.items() if re.fullmatch(r"[A-Za-z0-9_.\-]+", v or "")}

    # relation stats keyed by (schema, name): [relpages, reltuples, relallvisible]
    rel_stats: dict[tuple[str, str], list] = {}
    # reltuples = -1 means "never analyzed", which is unknown, not empty.  Writing 0 rows
    # for such a table would make every query on it look free, so it gets no statistics.
    never_analyzed: set[tuple[str, str]] = set()
    for _oid, schema, name, kind, pages, tuples, allvis in relations:
        if kind not in "rmi":
            continue
        if tuples < 0:
            if kind in "rm":
                never_analyzed.add((schema, name))
            continue
        rel_stats[(schema, name)] = [pages, tuples, allvis]
    # column stats keyed by (schema, table, column, inherited)
    att_stats: dict[tuple, tuple] = {
        (s, t, a, inh): (nf, w, nd, corr) for s, t, a, inh, nf, w, nd, corr in src.col_stats
    }

    extra_ddl: list[str] = []
    ts_info = None
    if ts_version:
        ts_info = _flatten_timescale(
            src.hypertables, src.inherits, src.caggs, rel_by_name, rel_by_oid, indexes, src.view_columns,
            rel_stats, att_stats, extra_ddl, never_analyzed,
        )  # fmt: skip
        ts_info["version"] = ts_version
    unanalyzed = sorted(f"{s}.{n}" for s, n in never_analyzed if (s, n) not in rel_stats)

    dump = _dump_schema(dsn, major, bool(ts_version), lock_wait_timeout_ms)
    if ts_version:
        dump = _strip_timescale(dump)

    prelude = ["-- db-guard schema snapshot (DDL only, no rows)"]
    for role in referenced_roles(roles, dump):
        prelude.append(
            "DO $dbguard$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = "
            f"{_lit(role)}) THEN CREATE ROLE {_ident(role)} NOLOGIN; END IF; END $dbguard$;"
        )
    if ts_version:
        prelude.append(TIME_BUCKET_STUB)
    schema_sql = "\n".join(prelude) + "\n\n" + dump + ("\n" + "\n".join(extra_ddl) + "\n" if extra_ddl else "")

    lines = [scrub.STATS_HEADER]
    for (schema, name), (pages, tuples, allvis) in sorted(rel_stats.items()):
        lines.append(relation_line(schema, name, pages, tuples, allvis))
    for (schema, table, column, inherited), (nf, w, nd, corr) in sorted(att_stats.items()):
        if (schema, table) not in rel_stats and not inherited:
            continue
        lines.append(attribute_line(schema, table, column, inherited, nf, w, nd, corr))
    stats_sql = "\n".join(lines) + "\n"

    try:
        manifest = build_manifest(
            schema_sql,
            stats_sql,
            server_version=version,
            server_version_num=version_num,
            planner_settings=planner,
            timescaledb=ts_info,
            unanalyzed_relations=unanalyzed,
            # anything but a plain list of schema names is dropped rather than stored
            search_path=src.search_path if src.search_path and valid_search_path(src.search_path) else None,
            now=now,
        )
    except ValueError as e:
        # Nothing is written when the PII gate refuses the output.
        raise Blocked(
            Missing(
                "SNAPSHOT_POISONED",
                str(e),
                "This is a db-guard defect or an unexpected catalog value; nothing was written. Report it.",
            )
        ) from e
    write_snapshot(out_dir, schema_sql, stats_sql, manifest)
    return manifest


def _flatten_timescale(
    hypertables, inherits, caggs, rel_by_name, rel_by_oid, indexes, view_columns, rel_stats, att_stats, extra_ddl,
    never_analyzed=None,
) -> dict:  # fmt: skip
    """Rewrite hypertables and continuous aggregates as plain tables with summed chunk statistics."""
    chunks_of: dict[int, list[int]] = defaultdict(list)
    for parent_oid, child_oid in inherits:
        chunks_of[parent_oid].append(child_oid)

    # (source hypertable, table it becomes, is a continuous aggregate)
    units: dict[tuple[str, str], tuple[tuple[str, str], bool]] = {}
    for schema, name in hypertables:
        units[(schema, name)] = ((schema, name), False)
    for view_schema, view_name, mat_schema, mat_name in caggs:
        units[(mat_schema, mat_name)] = ((view_schema, view_name), True)

    idx_by_table: dict[int, list[tuple[int, str]]] = defaultdict(list)
    for idx_oid, tbl_oid, definition in indexes:
        idx_by_table[tbl_oid].append((idx_oid, definition))

    stats_by_table: dict[tuple[str, str], list] = defaultdict(list)
    for (s, t, a, inh), vals in att_stats.items():
        if not inh:
            stats_by_table[(s, t)].append((a, vals))

    flattened_hypertables, flattened_caggs = [], []

    for (h_schema, h_name), (target, is_cagg) in units.items():
        parent = rel_by_name.get((h_schema, h_name))
        if parent is None:
            continue

        # A continuous aggregate becomes a table with the view's columns.  Its
        # materialization chunks can carry other columns (partial-aggregate state in the
        # older format, internal bookkeeping); statistics for those have no column to
        # attach to and would make pg_restore_attribute_stats() fail at load.
        cols: list[tuple[str, str]] = []
        if is_cagg:
            view = rel_by_name.get(target)
            cols = view_columns.get(view[0], []) if view else []
            if not cols:
                continue  # no table can be emitted, so no statistics either
        allowed = {name for name, _ in cols} if is_cagg else None

        pages = tuples = allvis = 0.0
        analyzed_chunks = 0
        col_parts: dict[str, list] = defaultdict(list)
        idx_totals: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
        for chunk_oid in chunks_of.get(parent[0], ()):
            chunk = rel_by_oid.get(chunk_oid)
            if chunk is None:
                continue
            if chunk[5] < 0:
                continue  # a never-analyzed chunk contributes nothing known
            analyzed_chunks += 1
            c_schema, c_name = chunk[1], chunk[2]
            c_rows = chunk[5]
            pages += chunk[4]
            tuples += c_rows
            allvis += chunk[6]
            for a, vals in stats_by_table.get((c_schema, c_name), ()):
                if allowed is None or a in allowed:
                    col_parts[a].append((c_rows, vals))
            for idx_oid, definition in idx_by_table.get(chunk[0], ()):
                i = rel_by_oid.get(idx_oid)
                if i:
                    tot = idx_totals[_index_signature(definition)]
                    tot[0] += i[4]
                    tot[1] += max(i[5], 0.0)

        if analyzed_chunks:
            rel_stats[target] = [int(pages), tuples, int(allvis)]
            for column, parts in col_parts.items():
                att_stats[(target[0], target[1], column, False)] = _merge_column_stats(parts)
        else:
            # no chunk has statistics: unknown size, not zero rows
            rel_stats.pop(target, None)
            if never_analyzed is not None:
                never_analyzed.add(target)

        if is_cagg:
            qualified = f"{_ident(target[0])}.{_ident(target[1])}"
            extra_ddl.append(
                f"CREATE TABLE {qualified} (\n    " + ",\n    ".join(f"{_ident(n)} {t}" for n, t in cols) + "\n);"
            )
            for n, (_idx_oid, definition) in enumerate(sorted(idx_by_table.get(parent[0], ())), start=1):
                new_name = f"{target[1]}_idx{n}"
                head, using, tail = definition.partition(" USING ")
                unique = "UNIQUE " if head.startswith("CREATE UNIQUE") else ""
                extra_ddl.append(f"CREATE {unique}INDEX {_ident(new_name)} ON {qualified}{using}{tail};")
                tot = idx_totals.get(_index_signature(definition))
                if tot and tot[1] > 0:
                    rel_stats[(target[0], new_name)] = [int(tot[0]), tot[1], 0]
            flattened_caggs.append(f"{target[0]}.{target[1]}")
        else:
            for idx_oid, definition in idx_by_table.get(parent[0], ()):
                i = rel_by_oid.get(idx_oid)
                tot = idx_totals.get(_index_signature(definition))
                if i and tot and tot[1] > 0:
                    rel_stats[(i[1], i[2])] = [int(tot[0]), tot[1], 0]
            flattened_hypertables.append(f"{h_schema}.{h_name}")

    # TimescaleDB internals never reach the snapshot.
    for key in [k for k in rel_stats if _TS_INTERNAL.search(k[0])]:
        del rel_stats[key]
    for key in [k for k in att_stats if _TS_INTERNAL.search(k[0])]:
        del att_stats[key]
    if never_analyzed is not None:
        never_analyzed.difference_update([k for k in never_analyzed if _TS_INTERNAL.search(k[0])])

    return {"flattened": True, "hypertables": sorted(flattened_hypertables), "continuous_aggregates": sorted(flattened_caggs)}
