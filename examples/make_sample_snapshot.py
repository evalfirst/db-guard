"""Regenerate examples/sample-snapshot/stats.sql and manifest.json.

The numbers are invented (a 2.1M-row / 4.4 GB events table and friends); no
database is contacted.  Run this to refresh the manifest timestamp when the
sample has gone past `snapshot.max_age_days`:

    uv run python examples/make_sample_snapshot.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from db_guard import scrub  # noqa: E402
from db_guard.config import build_manifest  # noqa: E402
from db_guard.snapshot import attribute_line, relation_line  # noqa: E402

HERE = Path(__file__).resolve().parent / "sample-snapshot"

# name: (relpages, reltuples, relallvisible)
RELATIONS = {
    "orgs": (80, 5_000, 80),
    "orgs_pkey": (21, 5_000, 0),
    "orgs_slug_key": (21, 5_000, 0),
    "users": (3_200, 250_000, 3_200),
    "users_pkey": (687, 250_000, 0),
    "users_org_id_idx": (700, 250_000, 0),
    "users_created_at_idx": (687, 250_000, 0),
    "kinds": (1, 40, 1),
    "kinds_pkey": (2, 40, 0),
    "events": (537_109, 2_100_000, 530_000),
    "events_pkey": (5_761, 2_100_000, 0),
    "events_org_slug_idx": (8_100, 2_100_000, 0),
    "events_ts_idx": (5_761, 2_100_000, 0),
    "events_hourly": (7_400, 600_000, 7_400),
    "events_hourly_org_bucket_kind_idx": (4_600, 600_000, 0),
    "events_hourly_bucket_idx": (1_650, 600_000, 0),
}

# (table, column): (null_frac, avg_width, n_distinct, correlation)
COLUMNS = {
    ("orgs", "id"): (0, 16, -1, 0.01),
    ("orgs", "slug"): (0, 12, -1, 0.02),
    ("orgs", "name"): (0, 20, -1, 0.0),
    ("orgs", "created_at"): (0, 8, -1, 0.9),
    ("users", "id"): (0, 8, -1, 1.0),
    ("users", "org_id"): (0, 16, 5_000, 0.01),
    ("users", "email"): (0, 24, -1, 0.0),
    ("users", "last_event_id"): (0.1, 8, -0.9, 0.1),
    ("users", "created_at"): (0, 8, -1, 0.99),
    ("kinds", "kind"): (0, 9, -1, 0.5),
    ("kinds", "label"): (0, 16, -1, 0.1),
    ("events", "id"): (0, 8, -1, 1.0),
    ("events", "org_id"): (0, 16, 5_000, 0.02),
    ("events", "org_slug"): (0, 14, 5_000, 0.02),
    ("events", "kind"): (0, 9, 40, 0.05),
    ("events", "created_at"): (0, 8, -0.98, 0.99),
    ("events", "payload"): (0.01, 1_900, -0.9, 0.1),
    ("events_hourly", "bucket"): (0, 8, 8_760, 0.99),
    ("events_hourly", "org_id"): (0, 16, 5_000, 0.02),
    ("events_hourly", "kind"): (0, 9, 40, 0.05),
    ("events_hourly", "event_count"): (0, 8, 300, 0.0),
}


def main() -> None:
    lines = [scrub.STATS_HEADER]
    for name, (pages, tuples, allvis) in RELATIONS.items():
        lines.append(relation_line("public", name, pages, tuples, allvis))
    for (table, column), (nf, width, nd, corr) in COLUMNS.items():
        lines.append(attribute_line("public", table, column, False, nf, width, nd, corr))
    stats_sql = "\n".join(lines) + "\n"

    schema_sql = (HERE / "schema.sql").read_bytes().decode("utf-8")
    manifest = build_manifest(schema_sql, stats_sql, server_version="16.4 (synthetic)", server_version_num=160004)
    (HERE / "stats.sql").write_bytes(stats_sql.encode("utf-8"))
    (HERE / "manifest.json").write_bytes((json.dumps(manifest, indent=2) + "\n").encode("utf-8"))
    print(f"wrote {HERE / 'stats.sql'} and manifest.json ({manifest['relation_count']} relations)")


if __name__ == "__main__":
    main()
