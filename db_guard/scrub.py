"""PII gate for snapshot files.

`stats.sql` is accepted only if every line is one of two exact statement
shapes whose arguments come from a fixed whitelist and whose values are
numbers, booleans, or (for the three name arguments) identifiers.  Anything
else is a violation, so value-bearing statistics cannot ride along in a form
the gate does not know about.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

STATS_HEADER = "-- db-guard scrubbed statistics v1"

FORBIDDEN_STATS = frozenset(
    {
        "most_common_vals",
        "most_common_freqs",
        "histogram_bounds",
        "most_common_elems",
        "most_common_elem_freqs",
        "elem_count_histogram",
        # range-type statistics carry values as well
        "range_length_histogram",
        "range_empty_frac",
        "range_bounds_histogram",
    }
)

# argument name -> value kind
RELATION_ARGS = {
    "schemaname": "name",
    "relname": "name",
    "relpages": "integer",
    "reltuples": "real",
    "relallvisible": "integer",
}
ATTRIBUTE_ARGS = {
    "schemaname": "name",
    "relname": "name",
    "attname": "name",
    "inherited": "bool",
    "null_frac": "real",
    "avg_width": "integer",
    "n_distinct": "real",
    "correlation": "real",
}

_LINE = re.compile(r"^SELECT pg_catalog\.pg_restore_(relation|attribute)_stats\((.*)\);$")
_ARG = re.compile(
    r"""\s*(?:
        '(?P<str>(?:[^']|'')*)'
      | (?P<num>-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)::(?P<typ>integer|real)
      | (?P<bool>true|false)
    )\s*(?P<sep>,|$)""",
    re.X,
)
_ROW_DATA = re.compile(r"^\s*(COPY\s|INSERT\s+INTO\s|\\\.\s*$)", re.I | re.M)
_STATS_CALL = re.compile(r"pg_restore_(relation|attribute)_stats|pg_statistic", re.I)


@dataclass
class RelStat:
    schema: str
    name: str
    relpages: int = 0
    reltuples: float = 0.0
    relallvisible: int = 0


@dataclass
class AttStat:
    schema: str
    table: str
    column: str
    inherited: bool = False
    values: dict = field(default_factory=dict)


@dataclass
class ParsedStats:
    relations: list[RelStat] = field(default_factory=list)
    attributes: list[AttStat] = field(default_factory=list)
    statements: list[str] = field(default_factory=list)


def _split_args(text: str) -> list[tuple[str, object]] | None:
    """Tokenise an argument list; None if any part is not a whitelisted literal."""
    out: list[tuple[str, object]] = []
    pos = 0
    if not text.strip():
        return None
    while pos < len(text):
        m = _ARG.match(text, pos)
        if not m:
            return None
        if m.group("str") is not None:
            out.append(("str", m.group("str").replace("''", "'")))
        elif m.group("num") is not None:
            typ = m.group("typ")
            raw = m.group("num")
            if typ == "integer":
                if not re.fullmatch(r"-?\d+", raw):
                    return None
                out.append(("integer", int(raw)))
            else:
                out.append(("real", float(raw)))
        else:
            out.append(("bool", m.group("bool") == "true"))
        pos = m.end()
        if m.group("sep") == "" and pos < len(text):
            return None
    return out


def verify_stats_sql(text: str) -> tuple[list[str], ParsedStats]:
    """Return (violations, parsed).  An empty violation list means the file is clean."""
    violations: list[str] = []
    parsed = ParsedStats()

    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.rstrip("\r")
        if not line.strip() or line == STATS_HEADER:
            continue
        m = _LINE.match(line)
        if not m:
            hit = next((f for f in FORBIDDEN_STATS if f in line), None)
            if hit:
                violations.append(f"line {lineno}: value-bearing statistic '{hit}'")
            else:
                violations.append(f"line {lineno}: not a whitelisted statistics statement")
            continue

        kind, argtext = m.group(1), m.group(2)
        allowed = RELATION_ARGS if kind == "relation" else ATTRIBUTE_ARGS
        args = _split_args(argtext)
        if args is None or len(args) % 2:
            hit = next((f for f in FORBIDDEN_STATS if f in line), None)
            if hit:
                violations.append(f"line {lineno}: value-bearing statistic '{hit}'")
            else:
                violations.append(f"line {lineno}: argument list contains a non-whitelisted literal")
            continue

        values: dict[str, object] = {}
        bad = False
        for (ktype, key), (vtype, value) in zip(args[0::2], args[1::2]):
            if ktype != "str":
                violations.append(f"line {lineno}: argument name is not a string literal")
                bad = True
                break
            if key in FORBIDDEN_STATS:
                violations.append(f"line {lineno}: value-bearing statistic '{key}'")
                bad = True
                break
            want = allowed.get(key)
            if want is None:
                violations.append(f"line {lineno}: argument '{key}' is not whitelisted")
                bad = True
                break
            if key in values:
                violations.append(f"line {lineno}: argument '{key}' given twice")
                bad = True
                break
            got = "name" if vtype == "str" else vtype
            if got != want:
                violations.append(f"line {lineno}: argument '{key}' must be {want}, got {got}")
                bad = True
                break
            values[key] = value
        if bad:
            continue

        required = ("schemaname", "relname") if kind == "relation" else ("schemaname", "relname", "attname", "inherited")
        if any(r not in values for r in required):
            violations.append(f"line {lineno}: missing one of {', '.join(required)}")
            continue

        if kind == "relation":
            parsed.relations.append(
                RelStat(
                    schema=values["schemaname"],
                    name=values["relname"],
                    relpages=int(values.get("relpages", 0)),
                    reltuples=float(values.get("reltuples", 0.0)),
                    relallvisible=int(values.get("relallvisible", 0)),
                )
            )
        else:
            parsed.attributes.append(
                AttStat(
                    schema=values["schemaname"],
                    table=values["relname"],
                    column=values["attname"],
                    inherited=bool(values["inherited"]),
                    values={k: v for k, v in values.items() if k in ("null_frac", "avg_width", "n_distinct", "correlation")},
                )
            )
        parsed.statements.append(line)

    return violations, parsed


def verify_schema_sql(text: str) -> list[str]:
    """schema.sql must be DDL only: no row data and no statistics import."""
    violations: list[str] = []
    for m in _ROW_DATA.finditer(text):
        lineno = text.count("\n", 0, m.start()) + 1
        violations.append(f"schema.sql line {lineno}: row data statement ({m.group(1).strip()})")
    for m in _STATS_CALL.finditer(text):
        lineno = text.count("\n", 0, m.start()) + 1
        violations.append(f"schema.sql line {lineno}: statistics import is not allowed in schema.sql")
    for name in FORBIDDEN_STATS:
        if name in text:
            violations.append(f"schema.sql: value-bearing statistic '{name}'")
    return violations
