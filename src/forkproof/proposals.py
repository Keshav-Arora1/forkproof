"""What an agent can propose. Each proposal is applied only inside a fork."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class SqlChange:
    sql: str
    metric: Optional[str] = None
    title: str = ""
    kind: str = "sql"

    def describe(self) -> Dict[str, Any]:
        return {"kind": self.kind, "title": self.title or "SQL query", "metric": self.metric, "sql": self.sql}


@dataclass
class CodeChange:
    files: Dict[str, str]
    title: str = ""
    kind: str = "code"

    def describe(self) -> Dict[str, Any]:
        return {"kind": self.kind, "title": self.title or "code change", "files": sorted(self.files)}


@dataclass
class WorkflowChange:
    path: str
    text: str
    title: str = ""
    kind: str = "workflow"

    def describe(self) -> Dict[str, Any]:
        return {"kind": self.kind, "title": self.title or f"workflow {self.path}", "path": self.path}


@dataclass
class SchemaMigration:
    """Column renames (``orders.amount -> orders.amount_cents``), unit changes, and metric deprecations."""

    renames: Dict[str, str] = field(default_factory=dict)
    units: Dict[str, str] = field(default_factory=dict)
    deprecate: Dict[str, Optional[str]] = field(default_factory=dict)
    title: str = ""
    kind: str = "migration"

    def describe(self) -> Dict[str, Any]:
        return {"kind": self.kind, "title": self.title or "schema migration", "renames": self.renames,
                "units": self.units, "deprecate": self.deprecate}


@dataclass
class SkillChange:
    path: str
    text: str
    title: str = ""
    kind: str = "skill"

    def describe(self) -> Dict[str, Any]:
        return {"kind": self.kind, "title": self.title or f"skill {self.path}", "path": self.path}


@dataclass
class Composite:
    parts: List[Any]
    title: str = ""
    kind: str = "composite"

    def describe(self) -> Dict[str, Any]:
        return {"kind": self.kind, "title": self.title or "composite change", "parts": [p.describe() for p in self.parts]}


Proposal = Any
