"""Ephemeral PostgreSQL 18 engine (Docker) holding a snapshot's schema and statistics.

One container per (project, snapshot checksum).  It contains zero rows; the
db_guard_planner hook makes the planner size relations from the restored
pg_class statistics.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import psycopg

from .checks import Constraint, Rel, State
from .config import Snapshot
from .report import RUNTIME_UNAVAILABLE, Blocked, Missing

IMAGE_DIR = Path(__file__).parent / "docker"
DB_NAME = "dbguard"
EVAL_ROLE = "db_guard_eval"
LABEL = "db-guard"


def docker_bin() -> str:
    return os.environ.get("DB_GUARD_DOCKER", "docker")


def docker(args: list[str], *, input: bytes | None = None, timeout: float = 120) -> subprocess.CompletedProcess:
    try:
        return subprocess.run([docker_bin(), *args], input=input, capture_output=True, timeout=timeout)
    except (FileNotFoundError, PermissionError, subprocess.TimeoutExpired) as e:
        raise Blocked(RUNTIME_UNAVAILABLE) from e


def docker_available() -> bool:
    try:
        return docker(["version", "--format", "{{.Server.Version}}"], timeout=30).returncode == 0
    except Blocked:
        return False


def image_tag() -> str:
    h = hashlib.sha256()
    for path in sorted(p for p in IMAGE_DIR.rglob("*") if p.is_file()):
        h.update(path.relative_to(IMAGE_DIR).as_posix().encode())
        h.update(path.read_bytes().replace(b"\r\n", b"\n"))
    return f"db-guard-engine:{h.hexdigest()[:12]}"


def ensure_image() -> str:
    tag = image_tag()
    if docker(["image", "inspect", tag]).returncode == 0:
        return tag
    built = docker(["build", "-t", tag, str(IMAGE_DIR)], timeout=1800)
    if built.returncode != 0:
        raise Blocked(
            Missing(
                "ENGINE_IMAGE_BUILD_FAILED",
                "Building the db-guard PostgreSQL 18 engine image failed: "
                + built.stderr.decode(errors="replace").strip()[-600:],
                "Check that Docker can pull postgres:18 and reach the PostgreSQL apt repository, then re-run.",
            )
        )
    return tag


def project_id(config_path: Path) -> str:
    return hashlib.sha256(str(config_path.resolve()).lower().encode()).hexdigest()[:8]


def project_containers(project: str) -> list[str]:
    out = docker(["ps", "-a", "--filter", f"label={LABEL}.project={project}", "--format", "{{.Names}}"])
    return out.stdout.decode().split() if out.returncode == 0 else []


def remove_containers(names: list[str]) -> None:
    if names:
        docker(["rm", "-f", "-v", *names])


@dataclass
class Engine:
    name: str
    port: int
    token: str

    def connect(self, *, admin: bool = False) -> psycopg.Connection:
        """Evaluation connects as the non-superuser owner role; only loading uses postgres."""
        return psycopg.connect(
            host="127.0.0.1",
            port=self.port,
            user="postgres" if admin else EVAL_ROLE,
            password=self.token,
            dbname=DB_NAME,
            connect_timeout=5,
        )

    def wait_ready(self, timeout: float = 90) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                with self.connect(admin=True) as conn:
                    conn.execute("SELECT 1")
                return True
            except psycopg.Error:
                time.sleep(0.25)
        return False

    def loaded_checksum(self) -> str | None:
        try:
            conn = self.connect()
        except psycopg.OperationalError:
            return None  # no evaluation role yet: the snapshot was never fully loaded
        with conn:
            privileged = conn.execute(
                "SELECT rolsuper OR rolcreaterole OR rolcreatedb OR rolbypassrls OR rolreplication "
                "FROM pg_roles WHERE rolname = current_user"
            ).fetchone()
            if privileged is None or privileged[0]:
                raise Blocked(
                    Missing(
                        "ENGINE_ROLE_PRIVILEGED",
                        "The evaluation role in the engine has elevated privileges.",
                        "Remove the engine with `db-guard engine stop` and re-run db-guard check to rebuild it.",
                    )
                )
            hook = conn.execute("SELECT current_setting('db_guard.hook', true)").fetchone()[0]
            if hook != "on":
                raise Blocked(
                    Missing(
                        "ENGINE_HOOK_INACTIVE",
                        "The db_guard_planner library is not loaded in the engine, so plans would not use snapshot statistics.",
                        "Remove the engine with `db-guard engine stop` and re-run db-guard check to rebuild it.",
                    )
                )
            row = conn.execute(
                "SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = current_database()"
            ).fetchone()
        marker = row[0] or ""
        return marker.removeprefix("db-guard:") if marker.startswith("db-guard:") else None

    def remove(self) -> None:
        remove_containers([self.name])


def _inspect(name: str) -> dict | None:
    out = docker(["inspect", "--type", "container", name])
    if out.returncode != 0:
        if not docker_available():
            raise Blocked(RUNTIME_UNAVAILABLE)
        return None
    return json.loads(out.stdout)[0]


def _engine_from(info: dict) -> Engine | None:
    try:
        port = int(info["NetworkSettings"]["Ports"]["5432/tcp"][0]["HostPort"])
        token = info["Config"]["Labels"][f"{LABEL}.token"]
    except (KeyError, TypeError, IndexError, ValueError):
        return None
    return Engine(name=info["Name"].lstrip("/"), port=port, token=token)


def _load_failed(detail: str) -> Blocked:
    return Blocked(
        Missing(
            "SNAPSHOT_LOAD_FAILED",
            "The snapshot could not be loaded into the PostgreSQL 18 engine: " + detail,
            "Regenerate the snapshot with `db-guard snapshot`. If the schema depends on an extension "
            "that is not in the stock postgres:18 image, that extension is not supported in v0.1.",
        )
    )


def _load(engine: Engine, snap: Snapshot) -> None:
    psql = docker(
        ["exec", "-i", engine.name, "psql", "-U", "postgres", "-d", DB_NAME, "-X", "-q", "-v", "ON_ERROR_STOP=1"],
        input=snap.schema_sql.encode("utf-8"),
        timeout=600,
    )
    if psql.returncode != 0:
        raise _load_failed(psql.stderr.decode(errors="replace").strip()[-600:])

    failures: list[str] = []
    notices: list[str] = []
    with engine.connect(admin=True) as conn:
        conn.add_notice_handler(lambda d: notices.append(d.message_primary or ""))
        for stmt in snap.stats.statements:
            notices.clear()
            try:
                ok = conn.execute(stmt).fetchone()[0]
            except psycopg.Error as e:
                conn.rollback()
                ok, notices[:] = False, [str(e).strip()]
            if not ok:
                failures.append(f"{stmt[:120]} -> {notices[-1] if notices else 'refused'}")
        if failures:
            conn.rollback()
            raise _load_failed("; ".join(failures[:3]) + (f" (+{len(failures) - 3} more)" if len(failures) > 3 else ""))
        # Hand everything to a non-superuser role; evaluation never runs as postgres.
        try:
            conn.execute(
                f"CREATE ROLE {EVAL_ROLE} LOGIN PASSWORD '{engine.token}' "
                "NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"
            )
            conn.execute(f"GRANT CREATE, TEMPORARY ON DATABASE {DB_NAME} TO {EVAL_ROLE}")
            conn.execute(_TRANSFER_OWNERSHIP)
            left = conn.execute(_NOT_TRANSFERRED).fetchone()[0]
        except psycopg.Error as e:
            conn.rollback()
            raise _load_failed(f"could not transfer ownership to {EVAL_ROLE}: {str(e).strip()}") from e
        if left:
            conn.rollback()
            raise _load_failed(f"{left} schema objects could not be transferred to {EVAL_ROLE}")
        conn.execute(f"COMMENT ON DATABASE {DB_NAME} IS 'db-guard:{snap.checksum}'")
        conn.commit()


_USER_SCHEMA = "n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname !~ '^pg_(toast|temp)'"


def _not_extension_member(catalog: str, oid: str) -> str:
    return (
        "NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = "
        f"'{catalog}'::regclass AND d.objid = {oid} AND d.deptype = 'e')"
    )


# Sequences owned by a column follow their table, so they are not altered directly.
_TRANSFERABLE_RELS = f"""
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE {_USER_SCHEMA} AND c.relkind IN ('r', 'p', 'v', 'm', 'S')
      AND {_not_extension_member('pg_class', 'c.oid')}
      AND NOT (c.relkind = 'S' AND EXISTS (
            SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid
              AND d.deptype IN ('a', 'i')))"""

_TRANSFER_OWNERSHIP = f"""
DO $own$
DECLARE r record;
BEGIN
    FOR r IN SELECT n.nspname FROM pg_namespace n
             WHERE {_USER_SCHEMA} AND {_not_extension_member('pg_namespace', 'n.oid')}
    LOOP
        EXECUTE format('ALTER SCHEMA %I OWNER TO {EVAL_ROLE}', r.nspname);
    END LOOP;
    FOR r IN SELECT c.oid::regclass::text AS obj {_TRANSFERABLE_RELS}
    LOOP
        EXECUTE format('ALTER TABLE %s OWNER TO {EVAL_ROLE}', r.obj);
    END LOOP;
    FOR r IN SELECT p.oid::regprocedure::text AS obj
             FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
             WHERE {_USER_SCHEMA} AND {_not_extension_member('pg_proc', 'p.oid')}
    LOOP
        EXECUTE format('ALTER ROUTINE %s OWNER TO {EVAL_ROLE}', r.obj);
    END LOOP;
    FOR r IN SELECT t.oid::regtype::text AS obj, t.typtype
             FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
             WHERE {_USER_SCHEMA} AND {_not_extension_member('pg_type', 't.oid')}
               AND (t.typtype IN ('e', 'd', 'r')
                    OR (t.typtype = 'c' AND EXISTS (
                          SELECT 1 FROM pg_class k WHERE k.oid = t.typrelid AND k.relkind = 'c')))
    LOOP
        EXECUTE format('ALTER %s %s OWNER TO {EVAL_ROLE}',
                       CASE WHEN r.typtype = 'd' THEN 'DOMAIN' ELSE 'TYPE' END, r.obj);
    END LOOP;
END
$own$"""

_NOT_TRANSFERRED = f"""
SELECT (SELECT count(*) {_TRANSFERABLE_RELS} AND c.relowner <> '{EVAL_ROLE}'::regrole)
     + (SELECT count(*) FROM pg_namespace n
        WHERE {_USER_SCHEMA} AND {_not_extension_member('pg_namespace', 'n.oid')}
          AND n.nspowner <> '{EVAL_ROLE}'::regrole)"""


def acquire(snap: Snapshot, project: str) -> Engine:
    """Return a ready engine for this snapshot, reusing a cached container when possible."""
    tag = image_tag()
    name = f"db-guard-{project}-{snap.checksum[:12]}"

    info = _inspect(name)
    if info is not None:
        if info["Config"]["Labels"].get(f"{LABEL}.image") == tag:
            if not info["State"]["Running"]:
                docker(["start", name])
                info = _inspect(name)
            engine = _engine_from(info) if info else None
            if engine and engine.wait_ready(30) and engine.loaded_checksum() == snap.checksum:
                return engine
        remove_containers([name])

    ensure_image()
    # The snapshot checksum (or the engine image) changed: drop this project's old engines.
    remove_containers(project_containers(project))

    token = secrets.token_hex(16)
    run = docker(
        [
            "run", "-d", "--name", name,
            "--label", f"{LABEL}.project={project}",
            "--label", f"{LABEL}.checksum={snap.checksum}",
            "--label", f"{LABEL}.image={tag}",
            "--label", f"{LABEL}.token={token}",
            "-e", f"POSTGRES_PASSWORD={token}",
            "-e", f"POSTGRES_DB={DB_NAME}",
            "-p", "127.0.0.1::5432",
            tag,
        ]
    )  # fmt: skip
    if run.returncode != 0:
        raise Blocked(
            Missing(
                "ENGINE_START_FAILED",
                "Could not start the engine container: " + run.stderr.decode(errors="replace").strip()[-400:],
                "Check `docker ps -a` for a conflicting container, run `db-guard engine stop`, then re-run.",
            )
        )
    engine = None
    for _ in range(40):  # the published port can appear a moment after `docker run` returns
        engine = _engine_from(_inspect(name) or {})
        if engine is not None:
            break
        time.sleep(0.25)
    if engine is None or not engine.wait_ready():
        remove_containers([name])
        raise Blocked(
            Missing(
                "ENGINE_START_FAILED",
                "The PostgreSQL 18 engine container did not become ready.",
                "Inspect Docker (disk space, port publishing on 127.0.0.1), then re-run db-guard check.",
            )
        )
    try:
        _load(engine, snap)
        if engine.loaded_checksum() != snap.checksum:  # also asserts the hook and the role
            raise _load_failed("the evaluation role could not connect after loading")
    except Blocked:
        engine.remove()
        raise
    return engine


def apply_session_settings(conn: psycopg.Connection, settings: dict[str, str]) -> dict[str, str]:
    """Set each setting for the current transaction only; return what is now in force."""
    applied = {}
    for name, value in settings.items():
        conn.execute("SELECT set_config(%s, %s, true)", (name, value))
        applied[name] = conn.execute("SELECT current_setting(%s)", (name,)).fetchone()[0]
    return applied


def execute_single(conn: psycopg.Connection, sql: str) -> psycopg.Cursor:
    """Run exactly one statement.

    PostgreSQL itself decides what "one statement" is: a parse-only Prepare
    rejects multi-command strings.  Execution then uses the simple protocol,
    which is what lets EXPLAIN (GENERIC_PLAN) accept unbound $n parameters.
    """
    result = conn.pgconn.prepare(b"", sql.encode("utf-8"))
    if result.status != psycopg.pq.ExecStatus.COMMAND_OK:
        raise psycopg.errors.error_from_result(result, encoding="utf-8")
    return conn.execute(sql)


# --------------------------------------------------------------------------- #
# Catalog state
# --------------------------------------------------------------------------- #

_USER_NS = "n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname !~ '^pg_toast'"

_Q_RELS = f"""
SELECT c.oid::bigint, n.nspname, c.relname, c.relkind::text, c.relfilenode::bigint,
       c.reltuples::float8, c.relpages::bigint
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE {_USER_NS} AND c.relkind IN ('r', 'm', 'p', 'v', 'i', 'I')"""

_Q_COLS = f"""
SELECT a.attrelid::bigint, a.attnum::int, a.attname, format_type(a.atttypid, a.atttypmod)
FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE {_USER_NS} AND c.relkind IN ('r', 'm', 'p', 'v') AND a.attnum > 0 AND NOT a.attisdropped"""

_Q_IDX = f"""
SELECT i.indexrelid::bigint, i.indrelid::bigint, pg_get_indexdef(i.indexrelid)
FROM pg_index i JOIN pg_class c ON c.oid = i.indrelid JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE {_USER_NS}"""

_Q_CON = f"""
SELECT k.oid::bigint, k.conname, k.contype::text, k.conrelid::bigint, k.convalidated,
       COALESCE(k.conkey::int[], '{{}}'), pg_get_constraintdef(k.oid)
FROM pg_constraint k JOIN pg_namespace n ON n.oid = k.connamespace
WHERE {_USER_NS} AND k.conrelid <> 0"""

_Q_POL = """
SELECT p.oid::bigint, p.polrelid::bigint, p.polname, p.polcmd::text, p.polpermissive,
       p.polroles::bigint[]::text, pg_get_expr(p.polqual, p.polrelid), pg_get_expr(p.polwithcheck, p.polrelid)
FROM pg_policy p"""

_Q_VIEWS = f"""
SELECT c.oid::bigint, pg_get_viewdef(c.oid)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE {_USER_NS} AND c.relkind IN ('v', 'm')"""


_Q_FINGERPRINT = """
SELECT c.oid::bigint,
       md5(c::text),
       (SELECT md5(string_agg(a::text, '|' ORDER BY a.attnum))
          FROM pg_attribute a WHERE a.attrelid = c.oid),
       (SELECT md5(string_agg(d::text, '|' ORDER BY d::text))
          FROM pg_depend d WHERE d.refclassid = 'pg_class'::regclass AND d.refobjid = c.oid)
FROM pg_class c
WHERE c.oid = ANY(%s)"""


def fingerprints(conn: psycopg.Connection, oids: list[int]) -> dict[int, tuple]:
    """A digest per relation of its pg_class row, its columns, and everything that
    depends on it (indexes, constraints including foreign keys that reference it, views,
    policies, triggers, defaults).  A dropped relation is simply absent.

    Any difference across a statement means the statement touched the relation.
    """
    if not oids:
        return {}
    return {row[0]: tuple(row[1:]) for row in conn.execute(_Q_FINGERPRINT, (oids,))}


def load_state(conn: psycopg.Connection) -> State:
    """Read the catalog facts the checks compare.

    pg_get_viewdef(), pg_get_constraintdef() and friends qualify names depending on
    search_path, so the same object would read differently under different paths.  The
    catalog is therefore always read with an empty search_path, which makes every name
    fully qualified, and the caller's path is put back afterwards.
    """
    previous = conn.execute("SELECT current_setting('search_path')").fetchone()[0]
    conn.execute("SELECT set_config('search_path', '', true)")
    try:
        return _read_state(conn)
    finally:
        if conn.info.transaction_status == psycopg.pq.TransactionStatus.INTRANS:
            conn.execute("SELECT set_config('search_path', %s, true)", (previous,))


def _read_state(conn: psycopg.Connection) -> State:
    st = State()
    for oid, schema, name, kind, node, tuples, pages in conn.execute(_Q_RELS):
        st.rels[oid] = Rel(oid, schema, name, kind, node, max(tuples, 0.0), pages)
    for relid, attnum, attname, typ in conn.execute(_Q_COLS):
        st.columns.setdefault(relid, {})[attnum] = (attname, typ)
    for idx, tbl, definition in conn.execute(_Q_IDX):
        st.indexes[idx] = (tbl, definition)
    for oid, name, contype, relid, valid, conkey, definition in conn.execute(_Q_CON):
        st.constraints[oid] = Constraint(oid, name, contype, relid, valid, tuple(conkey), definition)
    for row in conn.execute(_Q_POL):
        st.policies[row[0]] = tuple(row[1:])
    for oid, definition in conn.execute(_Q_VIEWS):
        st.views[oid] = definition
    return st
