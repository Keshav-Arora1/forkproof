"""Turns a proposed SQL statement into a ``ProposedQuery`` subgraph.

Parsing is structural (sqlglot), so the gates can reason about which
columns are aggregated, at what scale, through which joins, and with which
filters, instead of pattern-matching the SQL text.
"""
from __future__ import annotations

import hashlib
from typing import Any, Dict, List, Optional, Set, Tuple

import sqlglot
from sqlglot import exp

from ..graph import Batch

AGG_TYPES = (exp.Sum, exp.Avg, exp.Count, exp.Max, exp.Min)


class SqlContext:
    def __init__(self, columns: Dict[str, Set[str]], joins: List[Dict[str, str]]):
        self.columns = columns
        self.joins = joins

    @property
    def tables(self) -> Set[str]:
        return set(self.columns)


def _scale_of(node: exp.Expression) -> float:
    """Multiplier applied to an aggregate by its enclosing arithmetic."""
    scale = 1.0
    parent = node.parent
    child = node
    while isinstance(parent, (exp.Div, exp.Mul, exp.Paren, exp.Cast)):
        if isinstance(parent, exp.Div) and parent.this is child:
            lit = parent.expression
            if isinstance(lit, exp.Literal) and not lit.is_string:
                scale /= float(lit.this)
        elif isinstance(parent, exp.Mul):
            other = parent.expression if parent.this is child else parent.this
            if isinstance(other, exp.Literal) and not other.is_string:
                scale *= float(other.this)
        child, parent = parent, parent.parent
    return scale


def _inner_scale(agg: exp.Expression) -> float:
    arg = agg.this
    if isinstance(arg, exp.Div) and isinstance(arg.expression, exp.Literal) and not arg.expression.is_string:
        return 1.0 / float(arg.expression.this)
    if isinstance(arg, exp.Mul):
        for side in (arg.this, arg.expression):
            if isinstance(side, exp.Literal) and not side.is_string:
                return float(side.this)
    return 1.0


def _select_scope(tree: exp.Expression) -> exp.Select:
    select = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
    if select is None:
        raise ValueError("only SELECT statements are supported")
    return select


def _same_scope(node: exp.Expression, scope: exp.Select) -> bool:
    return node.find_ancestor(exp.Select) is scope


def analyze_sql(sql: str, ctx: SqlContext, dialect: str = "duckdb") -> Dict[str, Any]:
    tree = sqlglot.parse_one(sql, read=dialect)
    scope = _select_scope(tree)
    aliases: Dict[str, str] = {}
    subqueries: Dict[str, Dict[str, Any]] = {}

    from_ = scope.args.get("from") or scope.args.get("from_")
    sources = []
    if from_ is not None:
        sources.append((from_.this, None))
    for join in scope.args.get("joins") or []:
        sources.append((join.this, join))

    for src, _join in sources:
        if isinstance(src, exp.Table):
            aliases[src.alias_or_name] = src.name
        elif isinstance(src, exp.Subquery):
            inner = src.this if isinstance(src.this, exp.Select) else src.find(exp.Select)
            inner_tables = [t.name for t in inner.find_all(exp.Table)]
            grouped = inner.args.get("group") is not None
            subqueries[src.alias_or_name] = {"tables": inner_tables, "grouped": grouped}
            if inner_tables:
                aliases[src.alias_or_name] = inner_tables[0]

    def resolve(col: exp.Column) -> Optional[str]:
        name = col.name
        if col.table:
            table = aliases.get(col.table, col.table)
            return f"{table}.{name}"
        owners = [t for t in set(aliases.values()) if name in ctx.columns.get(t, set())]
        if len(owners) == 1:
            return f"{owners[0]}.{name}"
        if len(set(aliases.values())) == 1:
            return f"{next(iter(aliases.values()))}.{name}"
        return None

    base_tables = sorted(set(aliases.values()))

    aggregates = []
    for agg in scope.find_all(*AGG_TYPES):
        if not _same_scope(agg, scope):
            continue
        cols = [resolve(c) for c in agg.find_all(exp.Column)]
        scale = _scale_of(agg) * _inner_scale(agg)
        alias = agg.find_ancestor(exp.Alias)
        for c in cols:
            if c:
                aggregates.append({"column": c, "func": type(agg).__name__.upper(), "scale": scale,
                                   "alias": alias.alias if alias else ""})

    joins = []
    for join in scope.args.get("joins") or []:
        on = join.args.get("on")
        kind = (join.side or join.kind or "INNER").upper()
        target = join.this
        target_alias = target.alias_or_name
        pre_aggregated = bool(subqueries.get(target_alias, {}).get("grouped"))
        key_cols = [resolve(c) for c in on.find_all(exp.Column)] if on is not None else []
        key_cols = [k for k in key_cols if k]
        rule = None
        for jr in ctx.joins:
            pair = {f"{jr['left_table']}.{jr['left_column']}", f"{jr['right_table']}.{jr['right_column']}"}
            if pair <= set(key_cols):
                rule = jr["name"]
                break
        joins.append({"kind": kind, "rule": rule, "pre_aggregated": pre_aggregated, "keys": key_cols,
                      "target_table": aliases.get(target_alias, target_alias), "sql": join.sql(dialect=dialect)})

    filters = []
    where = scope.args.get("where")
    if where is not None:
        for cond in where.this.flatten() if isinstance(where.this, exp.And) else [where.this]:
            for c in cond.find_all(exp.Column):
                fq = resolve(c)
                if fq:
                    filters.append({"column": fq, "predicate": cond.sql(dialect=dialect)})

    for j in joins:
        if j["kind"] == "LEFT":
            nullified = [f for f in filters if f["column"].split(".")[0] == j["target_table"] and "IS NULL" not in f["predicate"].upper()]
            j["nullifies_outer_join"] = bool(nullified)

    outputs = [s.alias_or_name for s in scope.expressions]
    unknown = [t for t in base_tables if t not in ctx.tables]
    return {
        "sql": sql,
        "tables": base_tables,
        "aggregates": aggregates,
        "joins": joins,
        "filters": filters,
        "outputs": outputs,
        "unknown_tables": unknown,
    }


def proposal_batch(analysis: Dict[str, Any], proposal_id: str, metric: Optional[str], known_metrics: Set[str]) -> Batch:
    batch = Batch()
    p_uid = batch.node(
        f"proposal:{proposal_id}",
        "ProposedQuery",
        id=proposal_id,
        sql=analysis["sql"],
        dialect="sql",
        outputs=analysis["outputs"],
    )
    for t in analysis["tables"]:
        if t in analysis["unknown_tables"]:
            batch.node(f"table:{t}", "Table", name=t, fqn=t, declared=False, profiled=False)
        batch.rel(p_uid, "REFERENCES_TABLE", f"table:{t}")
    for agg in analysis["aggregates"]:
        batch.rel(p_uid, "AGGREGATES", f"col:{agg['column']}", func=agg["func"], scale=agg["scale"], alias=agg["alias"])
    for j in analysis["joins"]:
        if j["rule"]:
            batch.rel(p_uid, "USES_JOIN", f"join:{j['rule']}", kind=j["kind"], pre_aggregated=j["pre_aggregated"],
                      nullifies_outer_join=j.get("nullifies_outer_join", False), sql=j["sql"])
        for k in j["keys"]:
            batch.rel(p_uid, "JOIN_KEY", f"col:{k}", kind=j["kind"])
    for f in analysis["filters"]:
        batch.rel(p_uid, "FILTERS", f"col:{f['column']}", predicate=f["predicate"])
    bound = set()
    if metric:
        bound.add(metric)
    bound.update(o for o in analysis["outputs"] if o in known_metrics)
    bound.update(a["alias"] for a in analysis["aggregates"] if a["alias"] in known_metrics)
    for m in bound:
        batch.rel(p_uid, "REFERENCES_METRIC", f"metric:{m}")
    return batch


def proposal_id_for(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:10]


def filter_leak_sql(proposal_sql: str, table: str, required_predicate: str, dialect: str = "duckdb") -> Optional[str]:
    """SQL counting rows of ``table`` that pass the proposal's own filters but
    violate ``required_predicate``. Only conjuncts that touch ``table`` alone
    are kept, so the count is a lower bound on what leaks into the result."""
    try:
        tree = sqlglot.parse_one(proposal_sql, read=dialect)
        scope = _select_scope(tree)
    except Exception:
        return None
    aliases = {t.alias_or_name: t.name for t in scope.find_all(exp.Table) if _same_scope(t, scope)}
    if table not in aliases.values():
        return None
    single = len(set(aliases.values())) == 1

    def owner(col: exp.Column) -> Optional[str]:
        if col.table:
            return aliases.get(col.table, col.table)
        return table if single else None

    kept = []
    where = scope.args.get("where")
    if where is not None:
        conds = list(where.this.flatten()) if isinstance(where.this, exp.And) else [where.this]
        for cond in conds:
            cols = list(cond.find_all(exp.Column))
            if cols and all(owner(c) == table for c in cols) and not cond.find(exp.Subquery):
                kept.append(cond.copy())

    def requalify(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.Column):
            return exp.column(node.name, table="fp_t")
        return node

    try:
        required = sqlglot.parse_one(required_predicate, read=dialect)
    except Exception:
        return None
    parts = [k.transform(requalify).sql(dialect=dialect) for k in kept] or ["TRUE"]
    where_sql = " AND ".join(f"({p})" for p in parts)
    req_sql = required.transform(requalify).sql(dialect=dialect)
    return (f'SELECT COUNT(*) AS leaked, (SELECT COUNT(*) FROM "{table}" AS fp_t WHERE {where_sql}) AS passing '
            f'FROM "{table}" AS fp_t WHERE {where_sql} AND NOT COALESCE(({req_sql}), FALSE)')
