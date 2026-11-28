"""Strict loaders for db-guard.yaml and the snapshot directory."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from . import scrub
from .report import Blocked, Missing

SNAPSHOT_FILES = ("schema.sql", "stats.sql", "manifest.json")

# Planner settings the snapshot may carry over from the source database.
PLANNER_SETTINGS = (
    "random_page_cost",
    "seq_page_cost",
    "cpu_tuple_cost",
    "cpu_index_tuple_cost",
    "cpu_operator_cost",
    "parallel_setup_cost",
    "parallel_tuple_cost",
    "effective_cache_size",
    "work_mem",
    "hash_mem_multiplier",
    "max_parallel_workers_per_gather",
    "jit",
)


# Settings that steer or re-price the planner.  Naming one in a statement that
# also sets configuration is treated as an attempt to force a plan.
FORBIDDEN_GUCS = frozenset(
    """
    enable_async_append enable_bitmapscan enable_distinct_reordering enable_gathermerge
    enable_group_by_reordering enable_hashagg enable_hashjoin enable_incremental_sort
    enable_indexonlyscan enable_indexscan enable_material enable_memoize enable_mergejoin
    enable_nestloop enable_parallel_append enable_parallel_hash enable_partition_pruning
    enable_partitionwise_aggregate enable_partitionwise_join enable_presorted_aggregate
    enable_self_join_elimination enable_seqscan enable_sort enable_tidscan
    random_page_cost seq_page_cost cpu_tuple_cost cpu_index_tuple_cost cpu_operator_cost
    parallel_setup_cost parallel_tuple_cost effective_cache_size work_mem hash_mem_multiplier
    jit jit_above_cost jit_inline_above_cost jit_optimize_above_cost
    join_collapse_limit from_collapse_limit geqo geqo_threshold plan_cache_mode
    cursor_tuple_fraction constraint_exclusion default_statistics_target
    max_parallel_workers_per_gather min_parallel_table_scan_size min_parallel_index_scan_size
    recursive_worktable_factor session_preload_libraries local_preload_libraries
    """.split()
)


_SEARCH_PATH_ITEM = re.compile(r'^(?:\$user|"\$user"|[^\W\d]\w*|"[^"\\,;\x00-\x1f]+")$')
_CUSTOM_SETTING = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_$]*)+$")


def valid_search_path(value: str) -> bool:
    """A plain comma-separated list of schema identifiers and `$user`, nothing else."""
    items = [i.strip() for i in value.split(",")]
    return 0 < len(items) <= 32 and all(_SEARCH_PATH_ITEM.match(i) for i in items)


def check_session_setting(name: str, value: str) -> str | None:
    """Why this setting may not be declared in db-guard.yaml, or None if it may.

    Allowed: `search_path`, and custom `namespace.name` settings that application
    views and functions read with current_setting().  Everything else is refused,
    planner settings first of all: those come from the snapshot, not from policy.
    """
    lowered = name.lower()
    if lowered in FORBIDDEN_GUCS:
        return f"'{name}' is a planner setting; planner settings come from the snapshot and cannot be declared here"
    if len(value) > 1000 or "\x00" in value:
        return f"the value of '{name}' is too long or contains a NUL byte"
    if lowered == "search_path":
        if not valid_search_path(value):
            return "search_path must be a comma-separated list of schema names (and $user)"
        return None
    if not _CUSTOM_SETTING.match(name):
        return f"'{name}' is a server setting; only search_path and custom 'namespace.name' settings are allowed"
    if lowered.startswith("db_guard."):
        return f"'{name}' uses the reserved db_guard prefix"
    return None


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SnapshotCfg(_Strict):
    path: str = ".db-guard/snapshot"
    max_age_days: float = Field(gt=0)


class LargeRelation(_Strict):
    min_rows: int = Field(gt=0)
    min_bytes: int = Field(gt=0)


class Ceilings(_Strict):
    max_estimated_rows: int = Field(gt=0)
    max_estimated_bytes: int = Field(gt=0)
    max_planner_cost: float = Field(gt=0)
    max_nested_loop_outer_rows: int = Field(gt=0)
    max_sort_hash_bytes: int = Field(default=64 * 1024 * 1024, gt=0)


class ProtectedObjects(_Strict):
    tables: list[str] = []
    continuous_aggregates: list[str] = []
    views: list[str] = []
    materialized_views: list[str] = []
    indexes: list[str] = []
    policies: list[str] = []


class CaggAggregate(_Strict):
    name: str
    bucket_column: str | None = None
    granularity: str | None = None


class CaggMapping(_Strict):
    raw_relation: str
    aggregates: list[CaggAggregate] = Field(min_length=1)


class AgentCfg(_Strict):
    max_iterations: int = Field(default=4, gt=0)


class Config(_Strict):
    version: Literal[1]
    snapshot: SnapshotCfg
    large_relation_threshold: LargeRelation
    ceilings: Ceilings
    protected_objects: ProtectedObjects = ProtectedObjects()
    cagg_mappings: list[CaggMapping] = []
    # Settings applied to the evaluation session: search_path and custom namespace.name
    # settings only.  Declared here by a human, never exported from the source database.
    session_settings: dict[str, str] = {}
    agent: AgentCfg = AgentCfg()

    @field_validator("session_settings")
    @classmethod
    def _allowed_session_settings(cls, v: dict[str, str]) -> dict[str, str]:
        for name, value in v.items():
            problem = check_session_setting(name, value)
            if problem:
                raise ValueError(problem)
        return v


class ManifestSource(_Strict):
    server_version: str
    server_version_num: int
    timescaledb: dict | None = None


class RelationInfo(_Strict):
    rows: float
    bytes: int


class PiiScrub(_Strict):
    verified: Literal[True]
    stats_sha256: str


class Manifest(_Strict):
    format_version: Literal[1]
    created_at: datetime
    source: ManifestSource
    relation_count: int
    relations: dict[str, RelationInfo]
    planner_settings: dict[str, str] = {}
    # The source session's search_path, so unqualified names resolve as they do there.
    search_path: str | None = None
    # Tables with no statistics on the source (never analyzed); they carry none here either.
    unanalyzed_relations: list[str] = []
    files: dict[str, str]
    pii_scrub: PiiScrub
    checksum: str

    @field_validator("search_path")
    @classmethod
    def _plain_search_path(cls, v: str | None) -> str | None:
        if v is not None and not valid_search_path(v):
            raise ValueError("search_path is not a plain list of schema names")
        return v

    @field_validator("planner_settings")
    @classmethod
    def _known_settings(cls, v: dict[str, str]) -> dict[str, str]:
        for name, value in v.items():
            if name not in PLANNER_SETTINGS:
                raise ValueError(f"planner setting '{name}' is not allowed")
            if not re.fullmatch(r"[A-Za-z0-9_.\-]+", value):
                raise ValueError(f"planner setting '{name}' has an invalid value")
        return v


@dataclass
class Snapshot:
    directory: Path
    manifest: Manifest
    schema_sql: str
    stats: scrub.ParsedStats
    checksum: str
    age_hours: float


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def snapshot_checksum(schema_hash: str, stats_hash: str, planner_settings: dict[str, str]) -> str:
    body = json.dumps([schema_hash, stats_hash, sorted(planner_settings.items())])
    return sha256_bytes(body.encode())


def _format_errors(err: ValidationError) -> str:
    parts = []
    for e in err.errors():
        loc = ".".join(str(p) for p in e["loc"]) or "<root>"
        parts.append(f"{loc}: {e['msg']}")
    return "; ".join(parts)


def load_config(path: Path) -> Config:
    if not path.is_file():
        raise Blocked(
            Missing(
                "CONFIG_MISSING",
                f"Policy file {path} does not exist.",
                "Create db-guard.yaml in the project root (copy examples/db-guard.yaml) and have a "
                "human set the thresholds, protected objects and CAGG mappings.",
            )
        )
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise Blocked(
            Missing("CONFIG_INVALID", f"{path} is not valid YAML: {e}", f"Fix the YAML syntax in {path}.")
        ) from e
    try:
        return Config.model_validate(raw)
    except ValidationError as e:
        raise Blocked(
            Missing(
                "CONFIG_INVALID",
                f"{path} fails schema validation: {_format_errors(e)}",
                f"Correct the listed fields in {path} (see examples/db-guard.yaml for the schema).",
            )
        ) from e


def load_snapshot(directory: Path, max_age_days: float | None, now: datetime | None = None) -> Snapshot:
    """Validate a snapshot directory end to end; raises Blocked on any defect."""
    regen = f'db-guard snapshot --dsn "$READONLY_METADATA_DSN" --out {directory.as_posix()}'
    human = "Ask an engineer or the CI job to regenerate the snapshot: " + regen

    if not directory.is_dir():
        raise Blocked(Missing("SNAPSHOT_MISSING", f"Directory {directory.as_posix()} does not exist.", human))
    absent = [f for f in SNAPSHOT_FILES if not (directory / f).is_file()]
    if absent:
        raise Blocked(
            Missing("SNAPSHOT_MISSING", f"Snapshot in {directory.as_posix()} is missing {', '.join(absent)}.", human)
        )

    try:
        manifest = Manifest.model_validate(json.loads((directory / "manifest.json").read_text(encoding="utf-8")))
    except (ValidationError, json.JSONDecodeError) as e:
        detail = _format_errors(e) if isinstance(e, ValidationError) else str(e)
        raise Blocked(Missing("SNAPSHOT_CORRUPT", f"manifest.json is invalid: {detail}", human)) from e

    schema_bytes = (directory / "schema.sql").read_bytes()
    stats_bytes = (directory / "stats.sql").read_bytes()
    schema_hash, stats_hash = sha256_bytes(schema_bytes), sha256_bytes(stats_bytes)

    # The PII gate runs before the checksum so a poisoned file is always named as such.
    try:
        stats_text = stats_bytes.decode("utf-8")
        schema_text = schema_bytes.decode("utf-8")
    except UnicodeDecodeError as e:
        raise Blocked(Missing("SNAPSHOT_CORRUPT", f"Snapshot file is not UTF-8: {e}", human)) from e
    violations, parsed = scrub.verify_stats_sql(stats_text)
    violations += scrub.verify_schema_sql(schema_text)
    if violations:
        shown = "; ".join(violations[:5]) + (f" (+{len(violations) - 5} more)" if len(violations) > 5 else "")
        raise Blocked(
            Missing(
                "SNAPSHOT_POISONED",
                f"Snapshot failed PII-scrub verification and was not loaded: {shown}",
                "Delete the snapshot directory and regenerate it: " + regen,
            )
        )

    expected = snapshot_checksum(schema_hash, stats_hash, manifest.planner_settings)
    if (
        manifest.files.get("schema.sql") != schema_hash
        or manifest.files.get("stats.sql") != stats_hash
        or manifest.pii_scrub.stats_sha256 != stats_hash
        or manifest.checksum != expected
    ):
        raise Blocked(
            Missing(
                "SNAPSHOT_CORRUPT",
                "Snapshot files do not match the hashes recorded in manifest.json.",
                human,
            )
        )

    now = now or datetime.now(timezone.utc)
    created = manifest.created_at if manifest.created_at.tzinfo else manifest.created_at.replace(tzinfo=timezone.utc)
    age_hours = (now - created).total_seconds() / 3600
    if max_age_days is not None and age_hours > max_age_days * 24:
        raise Blocked(
            Missing(
                "SNAPSHOT_STALE",
                f"Snapshot is {age_hours / 24:.1f} days old; the limit is {max_age_days:g} days.",
                human,
            )
        )

    return Snapshot(
        directory=directory,
        manifest=manifest,
        schema_sql=schema_text,
        stats=parsed,
        checksum=manifest.checksum,
        age_hours=age_hours,
    )


def build_manifest(
    schema_sql: str,
    stats_sql: str,
    *,
    server_version: str,
    server_version_num: int,
    planner_settings: dict[str, str] | None = None,
    timescaledb: dict | None = None,
    unanalyzed_relations: list[str] | None = None,
    search_path: str | None = None,
    now: datetime | None = None,
) -> dict:
    """Build manifest.json content.  Refuses stats that fail the PII gate."""
    violations, parsed = scrub.verify_stats_sql(stats_sql)
    violations += scrub.verify_schema_sql(schema_sql)
    if violations:
        raise ValueError("PII-scrub verification failed: " + "; ".join(violations[:5]))

    planner_settings = planner_settings or {}
    schema_hash = sha256_bytes(schema_sql.encode("utf-8"))
    stats_hash = sha256_bytes(stats_sql.encode("utf-8"))
    relations = {
        f"{r.schema}.{r.name}": {"rows": max(r.reltuples, 0.0), "bytes": r.relpages * 8192}
        for r in parsed.relations
    }
    manifest = {
        "format_version": 1,
        "created_at": (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": {
            "server_version": server_version,
            "server_version_num": server_version_num,
            "timescaledb": timescaledb,
        },
        "relation_count": len(relations),
        "relations": relations,
        "planner_settings": planner_settings,
        "search_path": search_path,
        "unanalyzed_relations": sorted(unanalyzed_relations or []),
        "files": {"schema.sql": schema_hash, "stats.sql": stats_hash},
        "pii_scrub": {"verified": True, "stats_sha256": stats_hash},
        "checksum": snapshot_checksum(schema_hash, stats_hash, planner_settings),
    }
    Manifest.model_validate(manifest)
    return manifest


def write_snapshot(directory: Path, schema_sql: str, stats_sql: str, manifest: dict) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "schema.sql").write_bytes(schema_sql.encode("utf-8"))
    (directory / "stats.sql").write_bytes(stats_sql.encode("utf-8"))
    (directory / "manifest.json").write_bytes((json.dumps(manifest, indent=2) + "\n").encode("utf-8"))
