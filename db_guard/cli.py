"""Command line entry point: snapshot, check, verify-snapshot, engine stop."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .report import EXIT_BLOCKED, EXIT_PASS, Blocked, Missing, blocked_report


def _emit(report: dict, code: int) -> int:
    json.dump(report, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return code


def _cmd_check(args: argparse.Namespace) -> int:
    from .runner import run_check

    if args.input and args.input != "-":
        path = Path(args.input)
        if not path.is_file():
            return _emit(
                blocked_report(
                    [Missing("NO_INPUT", f"Input file {path} does not exist.", "Write the payload file first.", True)]
                ),
                EXIT_BLOCKED,
            )
        text = path.read_text(encoding="utf-8-sig")
    else:
        text = None if sys.stdin.isatty() else sys.stdin.read()
    return _emit(*run_check(Path(args.config), text, ephemeral=args.ephemeral))


def _cmd_snapshot(args: argparse.Namespace) -> int:
    from . import snapshot

    dsn = args.dsn or os.environ.get("DB_GUARD_DSN")
    if not dsn:
        return _emit(
            blocked_report(
                [Missing("DSN_MISSING", "No DSN given.", "Pass --dsn or set DB_GUARD_DSN (engineer or CI only).")]
            ),
            EXIT_BLOCKED,
        )
    try:
        manifest = snapshot.export(dsn, Path(args.out), lock_wait_timeout_ms=args.lock_wait_timeout_ms)
    except Blocked as b:
        return _emit(blocked_report(b.items), EXIT_BLOCKED)
    return _emit(
        {
            "verdict": "ok",
            "out": Path(args.out).as_posix(),
            "created_at": manifest["created_at"],
            "source_version": manifest["source"]["server_version"],
            "relation_count": manifest["relation_count"],
            "unanalyzed_relations": manifest["unanalyzed_relations"],
            "search_path": manifest["search_path"],
            "timescaledb": manifest["source"]["timescaledb"],
            "pii_scrub_verified": True,
            "checksum": manifest["checksum"],
        },
        EXIT_PASS,
    )


def _cmd_verify(args: argparse.Namespace) -> int:
    from .config import load_config, load_snapshot

    try:
        max_age = args.max_age_days
        directory = Path(args.snapshot) if args.snapshot else None
        if directory is None or max_age is None:
            config_path = Path(args.config)
            if directory is None or config_path.is_file():
                cfg = load_config(config_path)
                directory = directory or (config_path.parent / cfg.snapshot.path)
                max_age = cfg.snapshot.max_age_days if max_age is None else max_age
        snap = load_snapshot(directory.resolve(), max_age)
    except Blocked as b:
        return _emit(blocked_report(b.items), EXIT_BLOCKED)
    return _emit(
        {
            "verdict": "ok",
            "snapshot": snap.directory.as_posix(),
            "snapshot_age_hours": round(snap.age_hours, 1),
            "relation_count": snap.manifest.relation_count,
            "statistics_statements": len(snap.stats.statements),
            "pii_scrub_verified": True,
            "checksum": snap.checksum,
        },
        EXIT_PASS,
    )


def _cmd_engine_stop(args: argparse.Namespace) -> int:
    from . import engine

    try:
        names = engine.project_containers(engine.project_id(Path(args.config)))
        engine.remove_containers(names)
    except Blocked as b:
        return _emit(blocked_report(b.items), EXIT_BLOCKED)
    return _emit({"verdict": "ok", "removed": names}, EXIT_PASS)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="db-guard", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("check", help="evaluate new queries and migrations against the snapshot")
    p.add_argument("--input", "-i", help="JSON payload file, or - for stdin (default: stdin)")
    p.add_argument("--config", "-c", default="db-guard.yaml")
    p.add_argument("--ephemeral", action="store_true", help="remove the engine container after the run")
    p.set_defaults(func=_cmd_check)

    p = sub.add_parser("snapshot", help="export schema + scrubbed statistics (engineer or CI only)")
    p.add_argument("--dsn", help="source database DSN (or set DB_GUARD_DSN)")
    p.add_argument("--out", default=".db-guard/snapshot")
    p.add_argument(
        "--lock-wait-timeout-ms",
        type=int,
        default=5000,
        help="give up if pg_dump cannot lock a table within this many milliseconds (default 5000)",
    )
    p.set_defaults(func=_cmd_snapshot)

    p = sub.add_parser("verify-snapshot", help="validate a snapshot directory (hashes, PII gate, age)")
    p.add_argument("--snapshot", help="snapshot directory (default: snapshot.path from the config)")
    p.add_argument("--config", "-c", default="db-guard.yaml")
    p.add_argument("--max-age-days", type=float, help="override the configured maximum age")
    p.set_defaults(func=_cmd_verify)

    p = sub.add_parser("engine", help="manage the local PostgreSQL 18 engine container")
    esub = p.add_subparsers(dest="engine_command", required=True)
    s = esub.add_parser("stop", help="remove this project's engine containers")
    s.add_argument("--config", "-c", default="db-guard.yaml")
    s.set_defaults(func=_cmd_engine_stop)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
