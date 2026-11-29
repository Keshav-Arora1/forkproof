"""Layer E: agent skills (SKILL.md, AGENTS.md) as hash-pinned graph artifacts.

A skill's references (tables, columns, metrics, functions) are resolved to
graph nodes and pinned to each node's content hash. When a migration
renames a column or deprecates a metric, the pin no longer matches and the
skill is reported STALE. ``repair_skill`` rewrites the SQL with sqlglot so
aliases and unit scaling survive the rename.
"""
from __future__ import annotations

import difflib
import re
from typing import Any, Dict, List, Optional, Set, Tuple

import sqlglot
import yaml
from sqlglot import exp

from ..graph import Batch

_FRONT = re.compile(r"^---\n(.*?)\n---\n", re.S)
_FENCE = re.compile(r"```(sql|cypher|python|ts|typescript|bash|sh)?\n(.*?)```", re.S | re.I)
_DOTTED = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)\b")
_TICK = re.compile(r"`([^`\n]+)`")


def split_frontmatter(text: str) -> Tuple[Dict[str, Any], str]:
    m = _FRONT.match(text)
    if not m:
        return {}, text
    try:
        meta = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError:
        meta = {}
    return meta, text[m.end():]


def _sql_refs(sql: str) -> Tuple[Set[str], Set[str]]:
    tables, columns = set(), set()
    try:
        trees = sqlglot.parse(sql, read="duckdb")
    except Exception:
        return tables, columns
    for tree in trees:
        if tree is None:
            continue
        aliases = {}
        for t in tree.find_all(exp.Table):
            tables.add(t.name)
            aliases[t.alias_or_name] = t.name
        output_aliases = {a.alias for a in tree.find_all(exp.Alias)}
        single = next(iter(aliases.values())) if len(set(aliases.values())) == 1 else None
        for c in tree.find_all(exp.Column):
            if not c.table and c.name in output_aliases:
                continue
            table = aliases.get(c.table, c.table) if c.table else single
            if table:
                columns.add(f"{table}.{c.name}")
    return tables, columns


def extract_refs(text: str, known: Dict[str, Set[str]]) -> Dict[str, Set[str]]:
    """Candidate references: ``known`` maps kind -> names present in the graph."""
    _, body = split_frontmatter(text)
    tables, columns, metrics, functions = set(), set(), set(), set()
    for lang, code in _FENCE.findall(body):
        if (lang or "").lower() == "sql":
            t, c = _sql_refs(code)
            tables |= t
            columns |= c
    for a, b in _DOTTED.findall(body):
        if a in known.get("tables", set()):
            columns.add(f"{a}.{b}")
    for token in _TICK.findall(body) + re.findall(r"\b[a-z][a-z0-9_]{3,}\b", body):
        tok = token.strip().rstrip("()")
        if tok in known.get("metrics", set()):
            metrics.add(tok)
        if tok in known.get("functions", set()):
            functions.add(tok)
    return {"tables": tables, "columns": columns, "metrics": metrics, "functions": functions}


def ref_uids(refs: Dict[str, Set[str]], function_uids: Dict[str, str]) -> List[Tuple[str, str, str]]:
    out = []
    for t in sorted(refs["tables"]):
        out.append((f"table:{t}", "table", t))
    for c in sorted(refs["columns"]):
        out.append((f"col:{c}", "column", c))
    for m in sorted(refs["metrics"]):
        out.append((f"metric:{m}", "metric", m))
    for f in sorted(refs["functions"]):
        if f in function_uids:
            out.append((function_uids[f], "function", f))
    return out


def skill_batch(path: str, text: str, links: List[Tuple[str, str, str]], existing: Dict[str, str],
                pins: Dict[str, str], missing_pinned: List[str]) -> Batch:
    """``existing`` maps uid -> current sha for refs found in the graph."""
    meta, _ = split_frontmatter(text)
    batch = Batch()
    s_uid = batch.node(f"skill:{path}", "AgentSkill", file_path=path, name=str(meta.get("name", path)),
                       description=str(meta.get("description", "")), status="VALID", text=text,
                       ref_count=len(links))
    seen = set()
    for uid, kind, ref in links:
        seen.add(uid)
        if uid in existing:
            batch.rel(s_uid, "DEPENDS_ON_REF", uid, ref=ref, kind=kind,
                      pinned_hash=pins.get(uid, existing[uid]), binding_path=path)
        elif uid in pins or kind != "table":
            m_uid = batch.node(f"missing:{path}:{uid}", "MissingRef", ref=ref, ref_uid=uid, kind=kind,
                               pinned_hash=pins.get(uid, ""))
            batch.rel(s_uid, "DEPENDS_ON_MISSING", m_uid)
    for uid in missing_pinned:
        if uid in seen:
            continue
        if uid in existing:
            batch.rel(s_uid, "DEPENDS_ON_REF", uid, ref=uid.split(":", 1)[-1], kind=uid.split(":")[0],
                      pinned_hash=pins[uid], binding_path=path)
        else:
            m_uid = batch.node(f"missing:{path}:{uid}", "MissingRef", ref=uid.split(":", 1)[-1], ref_uid=uid,
                               kind=uid.split(":")[0], pinned_hash=pins.get(uid, ""))
            batch.rel(s_uid, "DEPENDS_ON_MISSING", m_uid)
    return batch


def _rewrite_sql(sql: str, renames: Dict[str, str], unit_scale: Dict[str, float]) -> str:
    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
    except Exception:
        return sql
    aliases = {t.alias_or_name: t.name for t in tree.find_all(exp.Table)}
    single = next(iter(aliases.values())) if len(set(aliases.values())) == 1 else None
    table_renames = {k.split(".")[0]: v.split(".")[0] for k, v in renames.items() if "." not in k}

    def transform(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.Column):
            table = aliases.get(node.table, node.table) if node.table else single
            fq = f"{table}.{node.name}" if table else None
            if fq and fq in renames:
                new_col = renames[fq].split(".")[1]
                new_node = exp.column(new_col, table=node.table or None)
                divisor = unit_scale.get(fq)
                if divisor and divisor != 1.0:
                    return exp.Paren(this=exp.Div(this=new_node, expression=exp.Literal.number(divisor)))
                return new_node
        if isinstance(node, exp.Table) and node.name in table_renames:
            return exp.table_(table_renames[node.name], alias=node.alias or None)
        return node

    return tree.transform(transform).sql(dialect="duckdb", pretty=False)


def repair_skill(text: str, renames: Dict[str, str], unit_scale: Dict[str, float],
                 metric_replacements: Dict[str, str]) -> Tuple[str, str]:
    """Returns (new_text, unified_diff). ``unit_scale`` maps an old column to the
    divisor that converts the renamed column back to the old unit."""

    def fix_fence(m: re.Match) -> str:
        lang, code = m.group(1) or "", m.group(2)
        if lang.lower() == "sql":
            new = _rewrite_sql(code, renames, unit_scale)
            for old, newm in metric_replacements.items():
                new = re.sub(rf"\b{re.escape(old)}\b", newm, new)
            return f"```{lang}\n{new.rstrip()}\n```"
        return m.group(0)

    new_text = _FENCE.sub(fix_fence, text)
    parts = re.split(r"(```.*?```)", new_text, flags=re.S)
    for i, part in enumerate(parts):
        if part.startswith("```"):
            continue
        for old, new in renames.items():
            part = re.sub(rf"\b{re.escape(old)}\b", new, part)
        for old, new in metric_replacements.items():
            part = re.sub(rf"\b{re.escape(old)}\b", new, part)
        parts[i] = part
    new_text = "".join(parts)
    diff = "".join(difflib.unified_diff(text.splitlines(True), new_text.splitlines(True), "a/SKILL.md", "b/SKILL.md"))
    return new_text, diff
