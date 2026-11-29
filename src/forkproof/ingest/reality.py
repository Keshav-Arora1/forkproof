"""Layer B: what the data actually contains, measured with DuckDB.

Metadata says a join is N:1 or a column holds dollars. The profiler checks:
row counts, null ratios, distinct counts, quantiles, soft-deleted share,
unit evidence, and the real fan-out of every declared join.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import duckdb

from ..graph import Batch

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
NUMERIC_TYPES = ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT", "UTINYINT", "USMALLINT",
                 "UINTEGER", "UBIGINT", "FLOAT", "DOUBLE", "REAL")


def _q(name: str) -> str:
    if not _IDENT.match(name):
        raise ValueError(f"unsafe identifier: {name!r}")
    return f'"{name}"'


def connect_data_dir(data_dir: Path, con: Optional[duckdb.DuckDBPyConnection] = None) -> Tuple[duckdb.DuckDBPyConnection, List[str]]:
    con = con or duckdb.connect()
    tables = []
    for path in sorted(Path(data_dir).glob("*")):
        if path.suffix not in {".parquet", ".csv"} or not _IDENT.match(path.stem):
            continue
        reader = "read_parquet" if path.suffix == ".parquet" else "read_csv_auto"
        literal = str(path).replace("'", "''")
        con.execute(f"CREATE OR REPLACE VIEW {_q(path.stem)} AS SELECT * FROM {reader}('{literal}')")
        tables.append(path.stem)
    return con, tables


def _columns(con: duckdb.DuckDBPyConnection, table: str) -> List[Tuple[str, str]]:
    rows = con.execute(f"DESCRIBE {_q(table)}").fetchall()
    return [(r[0], str(r[1]).upper()) for r in rows]


def infer_unit(name: str, dtype: str, stats: Dict[str, Any]) -> Tuple[str, str, float]:
    """Returns (unit_code, method, confidence)."""
    lname = name.lower()
    if lname.endswith("_cents") or lname.endswith("_minor"):
        return "cents", "name_suffix", 0.95
    if lname.endswith("_usd") or lname.endswith("_dollars"):
        return "dollars", "name_suffix", 0.9
    if lname.endswith("_ms"):
        return "milliseconds", "name_suffix", 0.9
    if lname.endswith("_bps"):
        return "basis_points", "name_suffix", 0.9
    if dtype.startswith("TIMESTAMP WITH TIME ZONE") or dtype == "TIMESTAMPTZ":
        return "utc", "type", 0.9
    if dtype.startswith("TIMESTAMP"):
        return "local_naive", "type", 0.7
    money_words = ("amount", "price", "revenue", "total", "fee", "cost", "charge")
    if any(w in lname for w in money_words) and stats.get("p50") is not None:
        is_int = any(dtype.startswith(t) for t in ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT"))
        frac = stats.get("fractional_ratio") or 0.0
        if is_int and (stats.get("p50") or 0) >= 500:
            return "cents", "integer_magnitude", 0.75
        if frac > 0.2:
            return "dollars", "two_decimal_values", 0.8
        if is_int:
            return "dollars", "small_integer_magnitude", 0.5
    return "", "", 0.0


def _profile_column(con, table: str, col: str, dtype: str, row_count: int) -> Dict[str, Any]:
    qt, qc = _q(table), _q(col)
    nulls, distinct = con.execute(
        f"SELECT COUNT(*) - COUNT({qc}), COUNT(DISTINCT {qc}) FROM {qt}"
    ).fetchone()
    out: Dict[str, Any] = {
        "row_count": int(row_count),
        "null_count": int(nulls),
        "null_ratio": float(nulls) / row_count if row_count else 0.0,
        "distinct_count": int(distinct),
        "data_type": dtype,
    }
    if any(dtype.startswith(t) for t in NUMERIC_TYPES) or dtype.startswith("DECIMAL"):
        mn, mx, p50, p99, frac = con.execute(
            f"SELECT MIN({qc})::DOUBLE, MAX({qc})::DOUBLE, QUANTILE_CONT({qc}, 0.5)::DOUBLE, "
            f"QUANTILE_CONT({qc}, 0.99)::DOUBLE, "
            f"AVG(CASE WHEN {qc} IS NULL THEN NULL WHEN {qc}::DOUBLE <> FLOOR({qc}::DOUBLE) THEN 1.0 ELSE 0.0 END) "
            f"FROM {qt}"
        ).fetchone()
        out.update({"min": mn, "max": mx, "p50": p50, "p99": p99, "fractional_ratio": frac or 0.0})
    return out


def profile_tables(con: duckdb.DuckDBPyConnection, tables: Iterable[str], spec: Dict[str, Any]) -> Batch:
    onto = spec.get("ontology", spec)
    declared = onto.get("tables") or {}
    batch = Batch()
    present = set(tables)
    for tname in sorted(present):
        row_count = con.execute(f"SELECT COUNT(*) FROM {_q(tname)}").fetchone()[0]
        tdef = declared.get(tname) or {}
        stats: Dict[str, Any] = {"table": tname, "row_count": int(row_count), "soft_deleted_ratio": 0.0, "soft_deleted_rows": 0}
        cols = _columns(con, tname)
        soft = tdef.get("soft_delete")
        if soft and soft in {c for c, _ in cols}:
            deleted = con.execute(f"SELECT COUNT(*) FROM {_q(tname)} WHERE {_q(soft)} IS NOT NULL").fetchone()[0]
            stats["soft_deleted_rows"] = int(deleted)
            stats["soft_deleted_ratio"] = float(deleted) / row_count if row_count else 0.0
        s_uid = batch.node(f"stats:{tname}", "TableStats", **stats)
        t_uid = batch.node(f"table:{tname}", "Table", name=tname, fqn=tname, profiled=True)
        batch.rel(t_uid, "HAS_STATS", s_uid)
        for cname, dtype in cols:
            prof = _profile_column(con, tname, cname, dtype, row_count)
            unit, method, conf = infer_unit(cname, dtype, prof)
            c_uid = batch.node(f"col:{tname}.{cname}", "Column", name=cname, table=tname, fqn=f"{tname}.{cname}")
            if cname not in ((tdef.get("columns") or {})):
                batch.node(c_uid, physical_only=True, data_type=dtype)
                batch.rel(t_uid, "HAS_COLUMN", c_uid)
            p_uid = batch.node(f"prof:{tname}.{cname}", "ColumnProfile", column=f"{tname}.{cname}", **prof)
            batch.rel(c_uid, "HAS_PROFILE", p_uid)
            if unit:
                u_uid = batch.node(f"unit:{unit}", "UnitSignature", code=unit)
                batch.rel(p_uid, "OBSERVED_UNIT", u_uid, method=method, confidence=conf)

    for jname, jdef in (onto.get("joins") or {}).items():
        lt, lc = jdef["left"].split(".")
        rt, rc = jdef["right"].split(".")
        if lt not in present or rt not in present:
            continue
        # Fan-out is measured per left *row*: how many right rows does one
        # left row join to? Grouping by the left key value would wrongly count
        # many orders of one customer as fan-out on an N:1 join.
        fan_max, fan_avg, unmatched, left_rows = con.execute(
            f"""
            WITH right_counts AS (
              SELECT {_q(rc)} AS k, COUNT(*) AS m FROM {_q(rt)} WHERE {_q(rc)} IS NOT NULL GROUP BY {_q(rc)}
            )
            SELECT COALESCE(MAX(COALESCE(rcnt.m, 0)), 0)::DOUBLE, COALESCE(AVG(COALESCE(rcnt.m, 0)), 0)::DOUBLE,
                   COALESCE(AVG(CASE WHEN rcnt.m IS NULL THEN 1.0 ELSE 0.0 END), 0)::DOUBLE, COUNT(*)
            FROM {_q(lt)} l LEFT JOIN right_counts rcnt ON l.{_q(lc)} = rcnt.k
            WHERE l.{_q(lc)} IS NOT NULL
            """
        ).fetchone()
        orphans = con.execute(
            f"SELECT COUNT(*) FROM {_q(rt)} r LEFT JOIN {_q(lt)} l ON l.{_q(lc)} = r.{_q(rc)} "
            f"WHERE r.{_q(rc)} IS NOT NULL AND l.{_q(lc)} IS NULL"
        ).fetchone()[0]
        jt_uid = batch.node(
            f"jtel:{jname}",
            "JoinTelemetry",
            rule=jname,
            fanout_max=float(fan_max),
            fanout_avg=float(fan_avg),
            left_unmatched_ratio=float(unmatched),
            right_orphan_rows=int(orphans),
            left_keys=int(left_rows),
        )
        batch.rel(jt_uid, "MEASURED_JOIN", f"join:{jname}")
    return batch


def profile_data_dir(data_dir: Path, spec: Dict[str, Any]) -> Batch:
    con, tables = connect_data_dir(Path(data_dir))
    try:
        return profile_tables(con, tables, spec)
    finally:
        con.close()
