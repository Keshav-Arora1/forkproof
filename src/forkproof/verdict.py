"""Findings and verdicts.

Status lattice: SAFE < WARN < INCOMPLETE < BLOCK. A proposal is SAFE only
when no gate found a problem *and* nothing it touches crossed an opaque
boundary. INCOMPLETE is an honest "cannot prove safe", never a pass.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

ORDER = {"SAFE": 0, "WARN": 1, "INCOMPLETE": 2, "BLOCK": 3}

GATE_NAMES = {
    "G1_REALITY": "Data reality",
    "G2_CFG": "Control flow",
    "G3_RACE": "Concurrency",
    "G4_SKILL": "Skill drift",
    "G0_OPAQUE": "Observability",
}


@dataclass
class Finding:
    gate: str
    code: str
    severity: str
    message: str
    key: str
    witness: List[str] = field(default_factory=list)
    context: List[str] = field(default_factory=list)
    evidence: Dict[str, Any] = field(default_factory=dict)
    repair: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Witness:
    nodes: List[Dict[str, Any]]
    rels: List[Dict[str, Any]]
    gram: str
    minimized_from: int = 0
    lossless: Optional[bool] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Verdict:
    proposal: Dict[str, Any]
    status: str
    findings: List[Finding]
    witness: Optional[Witness]
    frontier: Dict[str, Any]
    timings_ms: Dict[str, float]
    fork: Dict[str, Any]
    impact: List[Dict[str, Any]] = field(default_factory=list)
    missing_evidence: List[str] = field(default_factory=list)
    repairs: List[Dict[str, Any]] = field(default_factory=list)

    @staticmethod
    def status_of(findings: List[Finding]) -> str:
        if not findings:
            return "SAFE"
        return max((f.severity for f in findings), key=lambda s: ORDER[s])

    @property
    def blocked(self) -> bool:
        return self.status == "BLOCK"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "proposal": self.proposal,
            "status": self.status,
            "findings": [f.to_dict() for f in self.findings],
            "witness": self.witness.to_dict() if self.witness else None,
            "frontier": self.frontier,
            "timings_ms": self.timings_ms,
            "fork": self.fork,
            "impact": self.impact,
            "missing_evidence": self.missing_evidence,
            "repairs": self.repairs,
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, default=str)

    def summary(self) -> str:
        lines = [f"[{self.status}] {self.proposal.get('title', self.proposal.get('kind', 'proposal'))}"]
        for f in self.findings:
            lines.append(f"  {f.severity:<10} {f.gate:<11} {f.code}: {f.message}")
        if self.missing_evidence:
            lines.append("  missing evidence: " + "; ".join(self.missing_evidence))
        for imp in self.impact:
            lines.append(f"  measured impact: {imp.get('text', '')}")
        if self.witness:
            lines.append(f"  witness: {len(self.witness.nodes)} nodes, {len(self.witness.rels)} edges"
                         f" (minimized from {self.witness.minimized_from} edges)")
        t = self.timings_ms
        lines.append(f"  fork {t.get('fork', 0):.1f} ms, gates {t.get('gates', 0):.1f} ms, total {t.get('total', 0):.1f} ms")
        return "\n".join(lines)

    def _repr_html_(self) -> str:
        from .viz import verdict_html

        return verdict_html(self)

    def __repr__(self) -> str:
        return self.summary()
