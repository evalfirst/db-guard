"""Deterministic evaluators.

Everything here is a pure function of PostgreSQL planner JSON, catalog state
read from the engine, the statement's token stream, and db-guard.yaml.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.tokens import TokenType

# sqlglot warns when it keeps a statement as an opaque Command; that is expected here.
logging.getLogger("sqlglot").setLevel(logging.ERROR)

from .config import FORBIDDEN_GUCS, Config

BLCKSZ = 8192

TXN_CONTROL = frozenset({"BEGIN", "START", "COMMIT", "END", "ROLLBACK", "ABORT", "SAVEPOINT", "RELEASE", "PREPARE"})

SEQ_SCAN_NODES = ("Seq Scan", "Parallel Seq Scan")
# WindowAgg is deliberately absent: a window function neither reduces the number of
# rows read or returned nor corresponds to a continuous-aggregate rollup.
AGGREGATE_NODES = ("Aggregate", "Group")


# --------------------------------------------------------------------------- #
# Statement analysis (token level)
# --------------------------------------------------------------------------- #


@dataclass
class Statement:
    sql: str
    exec_sql: str  # what the engine runs inside the transaction
    concurrently: bool = False
    forbidden_guc: str | None = None
    txn_control: str | None = None


_PARAM_GLUED = re.compile(r"\$\d+(?=\S)")


def analysis_text(sql: str) -> tuple[str, list[int]]:
    """Text for sqlglot, plus the offsets (in that text) of the spaces added.

    sqlglot reads `$1,$` in `VALUES ($1,$2)` as the opening tag of a dollar-quoted
    string.  PostgreSQL does not (a tag cannot start with a digit), so a space is put
    after every positional parameter for analysis.  PostgreSQL always receives the
    original text.
    """
    out: list[str] = []
    added: list[int] = []
    last = 0
    for m in _PARAM_GLUED.finditer(sql):
        out.append(sql[last : m.end()])
        added.append(m.end() + len(added))
        out.append(" ")
        last = m.end()
    out.append(sql[last:])
    return "".join(out), added


def _original_offset(offset: int, added: list[int]) -> int:
    return offset - sum(1 for a in added if a < offset)


_STRING_TOKENS = frozenset(
    t
    for name in ("STRING", "HEREDOC_STRING", "RAW_STRING", "NATIONAL_STRING", "BYTE_STRING", "UNICODE_STRING",
                 "BIT_STRING", "HEX_STRING")  # fmt: skip
    if (t := getattr(TokenType, name, None)) is not None
)
_GUC_ALTERNATION = "|".join(sorted(FORBIDDEN_GUCS, key=len, reverse=True))
# Inside a procedural body (DO block, function source) the statement is only text.
_BODY_SET = re.compile(rf"\bset\s+(?:local\s+|session\s+)?\"?({_GUC_ALTERNATION})\b", re.I)
_BODY_SET_CONFIG = re.compile(r"\bset_config\s*\(\s*(?:'([^']*)')?", re.I)

# Statements whose SET clause assigns columns, not configuration.
_DML = (exp.Select, exp.SetOperation, exp.Subquery, exp.Insert, exp.Update, exp.Delete, exp.Merge)


@dataclass(frozen=True)
class Token:
    token_type: TokenType
    text: str
    start: int
    end: int  # inclusive


def tokenise(text: str) -> list[Token]:
    """Tokens with offsets into `text`.  Raises SqlglotError if it cannot be tokenised.

    For statements sqlglot treats as opaque commands (DO, REFRESH, REINDEX, ...) its
    tokenizer returns the whole remainder as one string; that remainder is tokenised
    again so keywords and literals inside it are told apart.
    """
    tokens = [Token(t.token_type, t.text, t.start, t.end) for t in sqlglot.tokenize(text, read="postgres")]
    if len(tokens) == 2 and tokens[0].token_type == TokenType.COMMAND and tokens[1].token_type in _STRING_TOKENS:
        base = tokens[0].end + 1
        base += len(text[base:]) - len(text[base:].lstrip())
        try:
            inner = sqlglot.tokenize(text[base:], read="postgres")
        except SqlglotError:
            return tokens
        tokens = [tokens[0]] + [Token(t.token_type, t.text, t.start + base, t.end + base) for t in inner]
    return tokens


def _is_string(tok: Token) -> bool:
    return tok.token_type in _STRING_TOKENS


def _has_procedural_body(tokens: list[Token]) -> bool:
    """DO blocks and function / procedure definitions carry SQL as a string body."""
    words = [t.text.upper() for t in tokens[:6] if not _is_string(t)]
    if not words:
        return False
    if words[0] == "DO":
        return True
    return words[0] == "CREATE" and any(w in ("FUNCTION", "PROCEDURE") for w in words[1:])


def _guc_set_clause(tokens: list[Token]) -> str | None:
    """`SET [LOCAL|SESSION] <forbidden guc>` as keywords, never inside a literal."""
    for i, tok in enumerate(tokens):
        if tok.token_type != TokenType.SET:
            continue
        j = i + 1
        while j < len(tokens) and not _is_string(tokens[j]) and tokens[j].text.upper() in ("LOCAL", "SESSION"):
            j += 1
        if j < len(tokens) and not _is_string(tokens[j]) and tokens[j].text.lower() in FORBIDDEN_GUCS:
            return tokens[j].text.lower()
    return None


def _guc_in_body(tokens: list[Token]) -> str | None:
    for tok in tokens:
        if not _is_string(tok):
            continue
        m = _BODY_SET.search(tok.text)
        if m:
            return m.group(1).lower()
        for m in _BODY_SET_CONFIG.finditer(tok.text):
            name = m.group(1)
            if name is None:
                return "set_config(<dynamic name>)"
            if name.lower() in FORBIDDEN_GUCS:
                return name.lower()
    return None


def _guc_via_set_config(tree: exp.Expression) -> str | None:
    """set_config('<guc>', ...) anywhere in the statement, including inside a SELECT."""
    for fn in tree.find_all(exp.Anonymous):
        if fn.name.lower() != "set_config":
            continue
        first = fn.expressions[0] if fn.expressions else None
        if isinstance(first, exp.Literal) and first.is_string:
            if first.this.lower() in FORBIDDEN_GUCS:
                return first.this.lower()
        else:
            # A parameter or expression as the setting name cannot be proven harmless.
            return "set_config(<dynamic name>)"
    return None


def forbidden_guc(text: str, tokens: list[Token]) -> str | None:
    """Name of the planner setting this statement tries to change, if any.

    The statement kind comes from the parse tree, so `UPDATE t SET enable_sort = $1`
    (a column) is not confused with `SET enable_sort = off` (configuration).
    """
    try:
        tree = sqlglot.parse_one(text, read="postgres")
    except SqlglotError:
        tree = None

    if tree is None:
        # Unparseable: stay strict rather than guess the statement kind.
        if any(t.token_type == TokenType.SET or (not _is_string(t) and t.text.lower() == "set_config") for t in tokens):
            return next((t.text.lower() for t in tokens if t.text.lower() in FORBIDDEN_GUCS), None)
        return _guc_in_body(tokens)

    hit = _guc_via_set_config(tree)
    if hit:
        return hit
    if isinstance(tree, _DML):
        return None
    # SET, ALTER ... SET, CREATE FUNCTION ... SET, and statements sqlglot keeps opaque
    # (ALTER ROLE / DATABASE / FUNCTION).  String literals are data, except where the
    # string is itself code: the body of a DO block or of a function.
    hit = _guc_set_clause(tokens)
    if hit is None and _has_procedural_body(tokens):
        hit = _guc_in_body(tokens)
    return hit


def analyse_statement(sql: str) -> Statement:
    """Analyse one statement.  Raises SqlglotError if it cannot be tokenised."""
    text, added = analysis_text(sql)
    tokens = tokenise(text)
    st = Statement(sql=sql, exec_sql=sql)

    if tokens and not _is_string(tokens[0]) and tokens[0].text.upper() in TXN_CONTROL:
        st.txn_control = tokens[0].text.upper()

    st.forbidden_guc = forbidden_guc(text, tokens)

    # CONCURRENTLY cannot run inside a transaction block; the engine executes the
    # statement without it and the lock check remembers it was there.  Only the keyword
    # counts: the word inside a string literal or a quoted identifier is data.
    for tok in tokens:
        if _is_string(tok) or tok.token_type == TokenType.IDENTIFIER:
            continue
        if tok.text.upper() == "CONCURRENTLY":
            st.concurrently = True
            begin, end = _original_offset(tok.start, added), _original_offset(tok.end + 1, added)
            st.exec_sql = sql[:begin] + sql[end:]
            break
    return st


# --------------------------------------------------------------------------- #
# Catalog state
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Rel:
    oid: int
    schema: str
    name: str
    kind: str
    relfilenode: int
    rows: float
    pages: int

    @property
    def bytes(self) -> int:
        return self.pages * BLCKSZ

    @property
    def qualified(self) -> str:
        return f"{self.schema}.{self.name}"


@dataclass(frozen=True)
class Constraint:
    oid: int
    name: str
    contype: str
    conrelid: int
    validated: bool
    conkey: tuple
    definition: str


@dataclass
class State:
    rels: dict[int, Rel] = field(default_factory=dict)
    columns: dict[int, dict[int, tuple[str, str]]] = field(default_factory=dict)  # oid -> attnum -> (name, type)
    indexes: dict[int, tuple[int, str]] = field(default_factory=dict)  # index oid -> (table oid, definition)
    constraints: dict[int, Constraint] = field(default_factory=dict)
    policies: dict[int, tuple] = field(default_factory=dict)  # oid -> (table oid, name, ...definition)
    views: dict[int, str] = field(default_factory=dict)

    def by_name(self, schema: str | None, name: str) -> Rel | None:
        for r in self.rels.values():
            if r.name == name and (schema is None or r.schema == schema):
                return r
        return None

    def find(self, ref: str, kinds: str) -> list[Rel]:
        """Resolve 'name' or 'schema.name' among relations of the given relkinds."""
        schema, _, name = ref.rpartition(".")
        return [
            r
            for r in self.rels.values()
            if r.kind in kinds and r.name == name and (not schema or r.schema == schema)
        ]

    def index_defs(self, table_oid: int) -> list[str]:
        return sorted(d for (t, d) in self.indexes.values() if t == table_oid)


def is_large(rel: Rel, cfg: Config) -> bool:
    t = cfg.large_relation_threshold
    return rel.rows >= t.min_rows or rel.bytes >= t.min_bytes


# --------------------------------------------------------------------------- #
# Protected objects and CAGG mappings
# --------------------------------------------------------------------------- #

_PROTECTED_KINDS = {
    "tables": "rp",
    "continuous_aggregates": "rpvm",
    "views": "v",
    "materialized_views": "m",
    "indexes": "iI",
}


@dataclass
class Protected:
    relations: dict[int, str] = field(default_factory=dict)  # oid -> object_type
    policies: dict[int, str] = field(default_factory=dict)  # oid -> name


def resolve_protected(state: State, cfg: Config) -> tuple[Protected, list[str]]:
    """Map protected_objects onto catalog oids.  Returns (protected, names not found)."""
    out = Protected()
    unknown: list[str] = []
    labels = {
        "tables": "table",
        "continuous_aggregates": "continuous_aggregate",
        "views": "view",
        "materialized_views": "materialized_view",
        "indexes": "index",
    }
    for attr, kinds in _PROTECTED_KINDS.items():
        for ref in getattr(cfg.protected_objects, attr):
            hits = state.find(ref, kinds)
            if not hits:
                unknown.append(f"{labels[attr]} '{ref}'")
            for r in hits:
                out.relations[r.oid] = labels[attr]
    for ref in cfg.protected_objects.policies:
        table, _, name = ref.rpartition(".")
        hits = [
            oid
            for oid, p in state.policies.items()
            if p[1] == name and (not table or state.rels.get(p[0]) and state.rels[p[0]].name == table)
        ]
        if not hits:
            unknown.append(f"policy '{ref}'")
        for oid in hits:
            out.policies[oid] = name
    return out, unknown


def resolve_cagg_mappings(state: State, cfg: Config) -> tuple[dict[int, list[dict]], list[str]]:
    """raw relation oid -> available aggregates (name + definition)."""
    mapping: dict[int, list[dict]] = {}
    unknown: list[str] = []
    for m in cfg.cagg_mappings:
        raws = state.find(m.raw_relation, "rp")
        if not raws:
            unknown.append(f"cagg_mappings raw_relation '{m.raw_relation}'")
            continue
        available = []
        for agg in m.aggregates:
            targets = state.find(agg.name, "rpvm")
            if not targets:
                unknown.append(f"cagg_mappings aggregate '{agg.name}'")
                continue
            t = targets[0]
            if t.oid in state.views:
                definition = state.views[t.oid]
            else:
                cols = ", ".join(f"{n} {ty}" for _, (n, ty) in sorted(state.columns.get(t.oid, {}).items()))
                definition = f"TABLE {t.qualified} ({cols})"
            available.append(
                {
                    "name": t.qualified,
                    "bucket_column": agg.bucket_column,
                    "granularity": agg.granularity,
                    "definition": definition,
                }
            )
        for r in raws:
            mapping[r.oid] = available
    return mapping, unknown


# --------------------------------------------------------------------------- #
# DDL checks: catalog diff across one migration statement
# --------------------------------------------------------------------------- #


def _not_null_check_exists(state: State, table_oid: int, column: str) -> bool:
    pat = re.compile(r'^CHECK \(\(+"?' + re.escape(column) + r'"? IS NOT NULL\)+\)$')
    return any(
        c.conrelid == table_oid and c.contype == "c" and c.validated and pat.match(c.definition)
        for c in state.constraints.values()
    )


def ddl_checks(before: State, after: State, stmt: Statement, cfg: Config, protected: Protected) -> list[dict]:
    checks: list[dict] = []

    # ---- protected_object_violation ---------------------------------------
    violations: list[dict] = []
    for oid, otype in protected.relations.items():
        old = before.rels.get(oid)
        if old is None:
            continue  # already reported by an earlier statement
        new = after.rels.get(oid)
        change = None
        if new is None:
            change = "dropped"
        elif new.qualified != old.qualified:
            change = "renamed"
        elif old.kind in "iI":
            if before.indexes.get(oid) != after.indexes.get(oid):
                change = "altered"
        elif old.kind in "vm" and before.views.get(oid) != after.views.get(oid):
            change = "replaced"
        elif old.kind in "rm" and new.relfilenode != old.relfilenode:
            change = "rewritten"
        elif old.kind in "rp":
            old_cols = set(before.columns.get(oid, {}).values())
            new_cols = set(after.columns.get(oid, {}).values())
            if not old_cols <= new_cols:
                change = "columns_altered"
        if change:
            violations.append({"object_type": otype, "object_name": old.qualified, "change": change})
    for oid, name in protected.policies.items():
        old = before.policies.get(oid)
        if old is None:
            continue
        new = after.policies.get(oid)
        if new is None or new != old:
            table = before.rels.get(old[0])
            violations.append(
                {
                    "object_type": "policy",
                    "object_name": f"{table.qualified}.{name}" if table else name,
                    "change": "dropped" if new is None else "altered",
                }
            )
    if violations:
        for v in violations:
            checks.append({"name": "protected_object_violation", "pass": False, **v, "ddl_statement": stmt.sql})
    else:
        checks.append({"name": "protected_object_violation", "pass": True})

    # ---- ddl_lock_hazard ---------------------------------------------------
    hazards: list[dict] = []

    def hazard(rel: Rel, kind: str) -> None:
        hazards.append(
            {
                "relation": rel.qualified,
                "table_approx_rows": int(rel.rows),
                "table_approx_bytes": rel.bytes,
                "hazard_type": kind,
            }
        )

    # index built without CONCURRENTLY on a large relation
    if not stmt.concurrently:
        for idx_oid, (table_oid, _) in after.indexes.items():
            if idx_oid in before.indexes:
                continue
            table = before.rels.get(table_oid)
            if table and table.kind in "rm" and is_large(table, cfg):
                hazard(table, "index_build_without_concurrently")

    for con_oid, con in after.constraints.items():
        if con_oid in before.constraints:
            continue
        table = before.rels.get(con.conrelid)
        if not table or table.kind not in "rm" or not is_large(table, cfg) or not con.validated:
            continue
        if con.contype == "f":
            hazard(table, "foreign_key_without_not_valid")
        elif con.contype == "c":
            # A CHECK added already validated scans the whole table under ACCESS EXCLUSIVE.
            # ADD ... NOT VALID followed by VALIDATE CONSTRAINT only flips an existing row.
            hazard(table, "check_constraint_without_not_valid")
        elif con.contype == "n":
            # A NOT NULL on a column that already existed forces a full scan under
            # ACCESS EXCLUSIVE, unless a validated CHECK (col IS NOT NULL) proves it.
            old_cols = before.columns.get(con.conrelid, {})
            for attnum in con.conkey:
                if attnum in old_cols and not _not_null_check_exists(before, con.conrelid, old_cols[attnum][0]):
                    hazard(table, "set_not_null_full_scan")

    # table rewrite (relfilenode replaced)
    for oid, old in before.rels.items():
        new = after.rels.get(oid)
        if new and old.kind in "rm" and new.relfilenode != old.relfilenode and is_large(old, cfg):
            hazard(old, "table_rewrite")

    if hazards:
        seen = set()
        for h in hazards:
            key = (h["relation"], h["hazard_type"])
            if key in seen:
                continue
            seen.add(key)
            checks.append({"name": "ddl_lock_hazard", "pass": False, **h, "ddl_statement": stmt.sql})
    else:
        checks.append({"name": "ddl_lock_hazard", "pass": True})

    return checks


# --------------------------------------------------------------------------- #
# Query shape (LIMIT / ORDER BY) from the statement text
# --------------------------------------------------------------------------- #


@dataclass
class QueryShape:
    parsed: bool
    has_limit: bool = False
    has_order_by: bool = False
    limit_value: str | None = None
    # Unknown shape is treated as "may group", the conservative reading for cagg_bypass.
    has_group_by: bool = True


# --------------------------------------------------------------------------- #
# Hardcoded range bounds
# --------------------------------------------------------------------------- #

_RANGE_OPS = (exp.GT, exp.GTE, exp.LT, exp.LTE)
# SQL-standard typed literals written as a prefix: DATE '2020-01-01'
_PREFIX_TYPES = frozenset({"DATE", "TIMESTAMP", "TIMESTAMPTZ", "TIME", "TIMETZ"})
# What may stand directly before a literal that is a plain range bound.
_BEFORE_BOUND = frozenset({">", ">=", "<", "<=", "(", "AND", "OR", "NOT", "BETWEEN", "WHERE", "HAVING"})


def _bound_literal(node: exp.Expression | None) -> tuple[exp.Literal, bool] | None:
    """(literal, negated) if `node` is a constant bound: 5, -5, '2020-01-01', '...'::date."""
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.Cast):
        node = node.this
        while isinstance(node, exp.Paren):
            node = node.this
    negated = isinstance(node, exp.Neg)
    if negated:
        node = node.this
    if isinstance(node, exp.Literal) and "start" in node.meta:
        return node, negated
    return None


def parameterize_range_literals(sql: str) -> tuple[str, int]:
    """Replace literal bounds of range predicates in WHERE / HAVING with new $N parameters.

    Returns (sql for planning, number of bounds replaced).  The statement is otherwise
    byte-for-byte the original: bounds are replaced by their exact source positions.

    Why: the snapshot carries no histograms, on purpose.  Without one PostgreSQL prices
    `col >= <constant>` at 0.5, so a closed range `col BETWEEN c1 AND c2` comes out as
    0.5 + 0.5 - 1 = 0, i.e. one row, however wide the range is.  A parameter in the same
    place is priced with the planner's defaults for an unknown bound (one third of the
    table for an open range, 0.5 % for a closed one), which is how the same query is
    priced when the application passes the bounds as parameters.

    Untouched: equality and IN literals, the select list, LIMIT / OFFSET, JOIN conditions,
    and anything that is not a plain literal (expressions, function calls, intervals).
    """
    text, added = analysis_text(sql)
    try:
        tree = sqlglot.parse_one(text, read="postgres")
        tokens = tokenise(text)
    except SqlglotError:
        return sql, 0
    if isinstance(tree, (exp.Command, exp.Create, exp.Alter, exp.Set, exp.Drop)):
        return sql, 0

    by_start = {t.start: i for i, t in enumerate(tokens)}
    highest = 0
    for i, t in enumerate(tokens[:-1]):
        if t.token_type == TokenType.PARAMETER and tokens[i + 1].token_type == TokenType.NUMBER:
            if tokens[i + 1].text.isdigit():
                highest = max(highest, int(tokens[i + 1].text))

    bounds: list[exp.Expression] = []
    for node in tree.find_all(exp.Between, *_RANGE_OPS):
        if node.find_ancestor(exp.Where, exp.Having) is None:
            continue
        if isinstance(node, exp.Between):
            subject, candidates = node.this, [node.args.get("low"), node.args.get("high")]
        else:
            left, right = _bound_literal(node.this), _bound_literal(node.expression)
            if (left is None) == (right is None):
                continue  # neither side, or both sides, are constants
            subject, candidates = (node.expression, [node.this]) if left else (node.this, [node.expression])
        if _bound_literal(subject) is not None:
            continue
        bounds += [c for c in candidates if _bound_literal(c) is not None]

    # (start, end exclusive, type suffix) in analysis-text coordinates
    spans: dict[int, tuple[int, int, str]] = {}
    for bound in bounds:
        literal, negated = _bound_literal(bound)
        i = by_start.get(literal.meta["start"])
        if i is None:
            continue
        tok = tokens[i]
        start, suffix = tok.start, ""
        j = i - 1
        if negated:
            if j < 0 or tokens[j].token_type != TokenType.DASH or tokens[j].end + 1 != tok.start:
                continue
            start = tokens[j].start
            j -= 1
        before = tokens[j].text.upper() if j >= 0 else ""
        if before in _PREFIX_TYPES and not negated and _is_string(tok):
            start, suffix = tokens[j].start, "::" + tokens[j].text
        elif before not in _BEFORE_BOUND or (j >= 0 and _is_string(tokens[j])):
            continue  # a construct this pass does not understand: leave the literal alone
        spans[start] = (start, tok.end + 1, suffix)

    if not spans:
        return sql, 0
    out = sql
    ordered = sorted(spans.values())
    numbered = [(s_, e_, f"${highest + n}{suffix}") for n, (s_, e_, suffix) in enumerate(ordered, start=1)]
    for s_, e_, replacement in reversed(numbered):
        out = out[: _original_offset(s_, added)] + replacement + out[_original_offset(e_, added) :]
    return out, len(numbered)


def _inside_exists(limit: exp.Expression) -> bool:
    """EXISTS (SELECT ... LIMIT n) stops at the first row whatever the LIMIT says."""
    node = limit.parent.parent if limit.parent is not None else None
    while isinstance(node, (exp.Subquery, exp.Paren)):
        node = node.parent
    return isinstance(node, exp.Exists)


def query_shape(sql: str) -> QueryShape:
    try:
        tree = sqlglot.parse_one(analysis_text(sql)[0], read="postgres")
    except SqlglotError:
        return QueryShape(parsed=False)
    # Every LIMIT / FETCH FIRST in the statement counts, including ones inside
    # subqueries, CTEs and DML, so a bare LIMIT cannot hide one level down.
    grouped = tree.find(exp.Group) is not None
    limits = [x for x in tree.find_all(exp.Limit, exp.Fetch) if not _inside_exists(x)]
    if not limits:
        return QueryShape(parsed=True, has_group_by=grouped)

    def ordered(limit: exp.Expression) -> bool:
        return limit.parent is not None and limit.parent.args.get("order") is not None

    limit = next((x for x in limits if not ordered(x)), limits[0])
    value = limit.args.get("expression") or limit.args.get("count")
    return QueryShape(
        parsed=True,
        has_limit=True,
        has_order_by=ordered(limit),
        limit_value=value.sql(dialect="postgres") if value is not None else None,
        has_group_by=grouped,
    )


# --------------------------------------------------------------------------- #
# Planner checks
# --------------------------------------------------------------------------- #


def _walk(node: dict, ancestors: tuple = ()):
    yield node, ancestors
    for child in node.get("Plans", ()):
        yield from _walk(child, ancestors + (node,))


def _node_label(node: dict) -> str:
    t = node["Node Type"]
    if node.get("Parallel Aware") and not t.startswith("Parallel "):
        return "Parallel " + t
    return t


def _is_seq_scan(node: dict) -> bool:
    return node["Node Type"] in SEQ_SCAN_NODES


def _node_rel(node: dict, state: State) -> Rel | None:
    # Only scans read a relation; ModifyTable also carries "Relation Name" (its target).
    name = node.get("Relation Name")
    if not name or not node["Node Type"].endswith("Scan"):
        return None
    return state.by_name(node.get("Schema"), name)


def _has_condition(node: dict) -> bool:
    return any(k in node for k in ("Index Cond", "Recheck Cond", "TID Cond"))


def _parallel_factor(ancestors: tuple) -> float:
    """Rows beneath a Gather are per-worker; this is the planner's own divisor."""
    for a in reversed(ancestors):
        if a["Node Type"] in ("Gather", "Gather Merge"):
            workers = int(a.get("Workers Planned", 0))
            return workers + max(0.0, 1.0 - 0.3 * workers) if workers else 1.0
    return 1.0


def _total_rows(node: dict, ancestors: tuple) -> int:
    return round(node["Plan Rows"] * _parallel_factor(ancestors))


def _aggregate_outputs(node: dict) -> list[str]:
    keys = set(node.get("Group Key", ()))
    return [o for o in node.get("Output", ()) if o not in keys and "(" in o]


def _is_real_aggregation(node: dict, shape: "QueryShape") -> bool:
    """PostgreSQL also uses Aggregate nodes to de-duplicate (DISTINCT, IN-lists).

    Those compute nothing: their output is exactly their group key.  They count
    as aggregation only when the statement itself has a GROUP BY.
    """
    if _aggregate_outputs(node):
        return True
    return shape.has_group_by


def _passed(name: str, **facts) -> dict:
    return {"name": name, "pass": True, **facts}


def modified(root: dict) -> tuple[int, int] | None:
    """(rows, bytes) a data-modifying statement is estimated to write; None for a pure read.

    PostgreSQL reports Plan Rows = 0 and Plan Width = 0 on a ModifyTable without
    RETURNING, so the write is measured on the plan node(s) feeding it.
    """
    rows = size = None
    for node, ancestors in _walk(root):
        if node["Node Type"] != "ModifyTable":
            continue
        rows, size = rows or 0, size or 0
        for child in node.get("Plans", ()):
            if child.get("Parent Relationship") in ("InitPlan", "SubPlan"):
                continue
            fed = _total_rows(child, ancestors + (node,))
            rows += fed
            size += fed * int(child["Plan Width"])
    return None if rows is None else (rows, size)


def modified_rows(root: dict) -> int | None:
    written = modified(root)
    return None if written is None else written[0]


def plan_summary(root: dict) -> dict:
    rows = int(root["Plan Rows"])
    width = int(root["Plan Width"])
    summary = {
        "root_node": _node_label(root),
        "estimated_rows": rows,
        "plan_width_bytes": width,
        "estimated_bytes": rows * width,
        "planner_cost": root["Total Cost"],
    }
    written = modified(root)
    if written is not None:
        summary["operation"] = next(
            n.get("Operation") for n, _ in _walk(root) if n["Node Type"] == "ModifyTable"
        )
        summary["rows_written"], summary["bytes_written"] = written
    return summary


def planner_checks(
    root: dict,
    state: State,
    cfg: Config,
    cagg_map: dict[int, list[dict]],
    shape: QueryShape,
    query_id: str,
    existence: bool,
) -> list[dict]:
    c = cfg.ceilings
    checks: list[dict] = []
    nodes = list(_walk(root))

    # ---- seq_scan_large_relation (whole tree) ------------------------------
    found = False
    for node, _ in nodes:
        rel = _node_rel(node, state)
        if rel and _is_seq_scan(node) and is_large(rel, cfg):
            found = True
            checks.append(
                {
                    "name": "seq_scan_large_relation",
                    "pass": False,
                    "relation": rel.qualified,
                    "table_approx_rows": int(rel.rows),
                    "table_approx_bytes": rel.bytes,
                    "plan_node": _node_label(node),
                    "filter": node.get("Filter"),
                    "existing_indexes": state.index_defs(rel.oid),
                }
            )
    if not found:
        checks.append(_passed("seq_scan_large_relation"))

    # ---- root ceilings (root node only, so streaming LIMIT plans are judged
    #      on what they return, not on the pre-limit estimate beneath) --------
    rows, width, cost = int(root["Plan Rows"]), int(root["Plan Width"]), root["Total Cost"]
    label = _node_label(root)

    # An UPDATE / DELETE / INSERT without RETURNING reports 0 rows at its root; what it
    # must be judged on is the number of rows it writes, i.e. the rows fed into it.
    write = modified(root)
    written, written_bytes = write if write is not None else (None, None)
    judged = max(rows, written) if written is not None else rows
    facts = {"estimated_rows": judged, "ceiling_rows": c.max_estimated_rows}
    if written is not None:
        facts["rows_written"] = written
    if judged > c.max_estimated_rows:
        checks.append({"name": "estimated_rows_ceiling", "pass": False, **facts, "plan_node": label})
    else:
        checks.append(_passed("estimated_rows_ceiling", **facts))

    # Bytes returned to the client, or bytes written, whichever is larger.
    est_bytes = rows * width
    byte_facts: dict = {"estimated_bytes": est_bytes, "ceiling_bytes": c.max_estimated_bytes}
    if written_bytes is not None:
        byte_facts["bytes_written"] = written_bytes
        byte_facts["estimated_bytes"] = est_bytes = max(est_bytes, written_bytes)
    if est_bytes > c.max_estimated_bytes:
        checks.append(
            {
                "name": "estimated_payload_bytes",
                "pass": False,
                "estimated_rows": judged,
                "plan_width_bytes": width if written_bytes is None or rows * width >= written_bytes
                else round(written_bytes / written) if written else 0,
                **byte_facts,
            }
        )
    else:
        checks.append(_passed("estimated_payload_bytes", **byte_facts))

    if cost > c.max_planner_cost:
        dominant, best = root, -1.0
        for node, _ in nodes:
            own = node["Total Cost"] - sum(ch["Total Cost"] for ch in node.get("Plans", ()))
            if own > best:
                dominant, best = node, own
        dom = _node_label(dominant)
        if dominant.get("Relation Name"):
            dom += f" on {dominant['Relation Name']}"
        elif dominant.get("Index Name"):
            dom += f" using {dominant['Index Name']}"
        checks.append(
            {
                "name": "planner_cost_ceiling",
                "pass": False,
                "planner_cost": cost,
                "ceiling_cost": c.max_planner_cost,
                "dominant_node": dom,
            }
        )
    else:
        checks.append(_passed("planner_cost_ceiling", planner_cost=cost, ceiling_cost=c.max_planner_cost))

    # ---- dangerous_plan_node (whole tree) ----------------------------------
    found = False
    for node, ancestors in nodes:
        t = node["Node Type"]
        if t == "Nested Loop" and node.get("Plans"):
            outer = next((p for p in node["Plans"] if p.get("Parent Relationship") == "Outer"), node["Plans"][0])
            outer_rows = _total_rows(outer, ancestors + (node,))
            if outer_rows >= c.max_nested_loop_outer_rows:
                found = True
                checks.append(
                    {
                        "name": "dangerous_plan_node",
                        "pass": False,
                        "plan_node": "Nested Loop",
                        "outer_rows": outer_rows,
                        "threshold": c.max_nested_loop_outer_rows,
                    }
                )
        elif t in ("Sort", "Incremental Sort", "Hash"):
            node_rows = _total_rows(node, ancestors)
            # A Sort directly under a Limit is a bounded top-N sort.
            if t != "Hash" and ancestors and ancestors[-1]["Node Type"] == "Limit":
                node_rows = min(node_rows, int(ancestors[-1]["Plan Rows"]))
            node_bytes = node_rows * int(node["Plan Width"])
            if node_bytes > c.max_sort_hash_bytes:
                found = True
                checks.append(
                    {
                        "name": "dangerous_plan_node",
                        "pass": False,
                        "plan_node": t,
                        "estimated_rows": node_rows,
                        "estimated_bytes": node_bytes,
                        "threshold": c.max_sort_hash_bytes,
                    }
                )
    if not found:
        checks.append(_passed("dangerous_plan_node"))

    # ---- unbounded_read_large_relation (whole tree) ------------------------
    found = False
    for node, ancestors in nodes:
        rel = _node_rel(node, state)
        if not rel or not is_large(rel, cfg):
            continue
        kinds = {a["Node Type"] for a in ancestors}
        has_limit = "Limit" in kinds
        # An aggregate returns a bounded result; scanning for it is priced by the
        # seq-scan and cost checks instead.
        bounded_agg = bool(kinds & set(AGGREGATE_NODES))
        if has_limit or bounded_agg or _has_condition(node):
            continue
        found = True
        checks.append(
            {
                "name": "unbounded_read_large_relation",
                "pass": False,
                "relation": rel.qualified,
                "table_approx_rows": int(rel.rows),
                "estimated_rows": _total_rows(node, ancestors),
                "plan_node": _node_label(node),
                "has_limit": has_limit,
                "has_where": "Filter" in node,
            }
        )
    if not found:
        checks.append(_passed("unbounded_read_large_relation"))

    # ---- cagg_bypass (whole tree) ------------------------------------------
    bypass: dict[int, dict] = {}
    for node, ancestors in nodes:
        rel = _node_rel(node, state)
        if not rel or rel.oid not in cagg_map:
            continue
        aggs = []
        for a in reversed(ancestors):
            if a["Node Type"] == "ModifyTable":
                break  # an aggregate over RETURNING rows does not aggregate the table
            if a["Node Type"] in AGGREGATE_NODES and _is_real_aggregation(a, shape):
                aggs.append(a)
        if not aggs:
            continue
        entry = bypass.setdefault(
            rel.oid,
            {
                "name": "cagg_bypass",
                "pass": False,
                "relation": rel.qualified,
                "available_caggs": cagg_map[rel.oid],
                "detected_aggregates": [],
            },
        )
        for a in aggs:
            for out in _aggregate_outputs(a):
                if out not in entry["detected_aggregates"]:
                    entry["detected_aggregates"].append(out)
            for k in a.get("Group Key", ()):
                tag = f"GROUP BY {k}"
                if tag not in entry["detected_aggregates"]:
                    entry["detected_aggregates"].append(tag)
    if bypass:
        checks.extend(bypass.values())
    else:
        checks.append(_passed("cagg_bypass"))

    # ---- arbitrary_limit_warning -------------------------------------------
    checks.append(_limit_check(root, nodes, shape, query_id, existence))
    return checks


def _limit_check(root: dict, nodes: list, shape: QueryShape, query_id: str, existence: bool) -> dict:
    name = "arbitrary_limit_warning"
    if not shape.has_limit or shape.has_order_by:
        return _passed(name)
    # Unique lookup: the planner expects at most one row beneath the Limit.
    # It must hold for every Limit in the plan, or an outer LIMIT 1 would excuse an inner one.
    plan_limits = [n for n, _ in nodes if n["Node Type"] == "Limit" and n.get("Plans")]
    if plan_limits and all(int(n["Plans"][0]["Plan Rows"]) <= 1 for n in plan_limits):
        return _passed(name, limit_value=shape.limit_value, single_row_lookup=True)
    if existence and shape.limit_value == "1":
        return _passed(name, limit_value=shape.limit_value, existence_check=True)
    return {
        "name": name,
        "pass": False,
        "query_id": query_id,
        "limit_value": shape.limit_value,
        "has_order_by": False,
    }


def guc_failure(stmt: Statement) -> dict:
    return {"name": "planner_guc_override", "pass": False, "forbidden_statement": stmt.sql.strip()}
