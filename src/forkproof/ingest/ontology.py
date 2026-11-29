"""Layer A: tables, columns, joins, and business metrics from ``forkproof.yaml``.

The file is a compact authoring format. ``to_ogs_yaml`` converts it into an
Ontology Graph Spec 1.1.0 document so Relate can store it natively through
``db.ontology.set``.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

import yaml

from ..embed import embed
from ..graph import Batch

_FILTER = re.compile(r"^\s*(?P<col>[A-Za-z_][\w]*\.[A-Za-z_][\w]*)\s*(?P<op>.+)$")


def split_filter(predicate: str) -> Tuple[str, str]:
    match = _FILTER.match(predicate)
    if not match:
        raise ValueError(f"required filter must start with table.column: {predicate!r}")
    return match.group("col"), match.group("op").strip()


def ontology_batch(spec: Dict[str, Any]) -> Batch:
    onto = spec.get("ontology", spec)
    batch = Batch()
    onto_id = onto.get("id", "workspace")
    batch.node(f"onto:{onto_id}", "OntologyVersion", id=onto_id, version=str(onto.get("version", "1")))

    for tname, tdef in (onto.get("tables") or {}).items():
        tdef = tdef or {}
        t_uid = batch.node(
            f"table:{tname}",
            "Table",
            name=tname,
            fqn=tname,
            description=tdef.get("description", ""),
            key=tdef.get("key", ""),
            soft_delete_column=tdef.get("soft_delete", ""),
            pii=bool(tdef.get("pii", False)),
        )
        for cname, cdef in (tdef.get("columns") or {}).items():
            cdef = cdef or {}
            c_uid = batch.node(
                f"col:{tname}.{cname}",
                "Column",
                name=cname,
                table=tname,
                fqn=f"{tname}.{cname}",
                data_type=str(cdef.get("type", "ANY")).upper(),
                declared_unit=cdef.get("unit", ""),
                description=cdef.get("description", ""),
            )
            batch.rel(t_uid, "HAS_COLUMN", c_uid)

    for jname, jdef in (onto.get("joins") or {}).items():
        left, right = jdef["left"], jdef["right"]
        lt, lc = left.split(".")
        rt, rc = right.split(".")
        j_uid = batch.node(
            f"join:{jname}",
            "JoinRule",
            name=jname,
            left_table=lt,
            left_column=lc,
            right_table=rt,
            right_column=rc,
            declared_card=jdef.get("cardinality", "N:1"),
        )
        batch.rel(j_uid, "LEFT_KEY", f"col:{lt}.{lc}")
        batch.rel(j_uid, "RIGHT_KEY", f"col:{rt}.{rc}")
        batch.rel(f"table:{lt}", "JOINS_WITH", f"table:{rt}", rule=jname, declared_card=jdef.get("cardinality", "N:1"))

    for mname, mdef in (onto.get("metrics") or {}).items():
        mdef = mdef or {}
        description = mdef.get("description", "")
        m_uid = batch.node(
            f"metric:{mname}",
            "MetricDef",
            id=mname,
            name=mname.replace("_", " "),
            description=description,
            aggregation=str(mdef.get("aggregation", "SUM")).upper(),
            unit=mdef.get("unit", ""),
            grain=mdef.get("grain", ""),
            is_deprecated=bool(mdef.get("deprecated", False)),
            sql_template=mdef.get("sql", ""),
            embedding=embed(f"{mname} {description}"),
        )
        if mdef.get("measures"):
            batch.rel(m_uid, "MEASURES", f"col:{mdef['measures']}", aggregation=str(mdef.get("aggregation", "SUM")).upper())
        for pred in mdef.get("required_filters") or []:
            col, op = split_filter(pred)
            batch.rel(m_uid, "REQUIRES_FILTER", f"col:{col}", predicate=pred, op=op)
        if mdef.get("replaced_by"):
            batch.rel(m_uid, "REPLACED_BY", f"metric:{mdef['replaced_by']}", reason=mdef.get("deprecation_reason", ""))
        for other in mdef.get("excludes_domain") or []:
            batch.rel(m_uid, "CONFLICTS_WITH", f"metric:{other}", reason="declared exclusive domains")
    return batch


def to_ogs_yaml(spec: Dict[str, Any]) -> str:
    """Ontology Graph Spec 1.1.0 view of the tables and joins."""
    onto = spec.get("ontology", spec)
    type_map = {"INTEGER": "INTEGER", "INT": "INTEGER", "BIGINT": "INTEGER", "FLOAT": "FLOAT", "DOUBLE": "FLOAT",
                "DECIMAL": "FLOAT", "BOOLEAN": "BOOLEAN", "TIMESTAMP": "LOCAL DATETIME", "DATE": "DATE"}
    nodes: Dict[str, Any] = {}
    for tname, tdef in (onto.get("tables") or {}).items():
        label = "".join(part.capitalize() for part in tname.split("_"))
        props = {}
        for cname, cdef in ((tdef or {}).get("columns") or {}).items():
            ctype = type_map.get(str((cdef or {}).get("type", "STRING")).upper(), "STRING")
            entry: Dict[str, Any] = {"type": ctype}
            if cname == (tdef or {}).get("key"):
                entry["key"] = True
            props[cname] = entry
        nodes[label] = {"label": label, "properties": props}
    rels: Dict[str, Any] = {}
    for jname, jdef in (onto.get("joins") or {}).items():
        lt = jdef["left"].split(".")[0]
        rt = jdef["right"].split(".")[0]
        rel_type = jname.upper()
        rels[rel_type] = {
            "type": rel_type,
            "from": {"node": "".join(p.capitalize() for p in lt.split("_"))},
            "to": {"node": "".join(p.capitalize() for p in rt.split("_"))},
        }
    doc = {
        "schema": "https://neo4j.com/docs/ontology-graph-spec/1.1.0/schema.json",
        "id": onto.get("id", "workspace"),
        "version": str(onto.get("version", "1")),
        "name": onto.get("name", onto.get("id", "workspace")),
        "nodes": nodes,
        "relationships": rels,
    }
    return yaml.safe_dump(doc, sort_keys=False)


def metric_names(spec: Dict[str, Any]) -> List[str]:
    return list(((spec.get("ontology", spec)).get("metrics") or {}).keys())
