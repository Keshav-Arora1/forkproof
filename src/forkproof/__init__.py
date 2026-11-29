"""FORKPROOF: verify AI agent changes in disposable Relate graph forks.

    from forkproof import Workspace, SqlChange, build_demo
    ws = Workspace(build_demo("demo"))
    ws.verify(SqlChange("SELECT ...", metric="net_revenue"))
"""
from .agents import ChatAgent, ChatClient, HFClient, RuleRepairAgent, verify_and_repair
from .bench import run_benchmark
from .demo import build_demo, scenarios
from .engine import Workspace
from .proposals import CodeChange, Composite, SchemaMigration, SkillChange, SqlChange, WorkflowChange
from .verdict import Finding, Verdict
from .viz import report_html, save_report, show

__version__ = "0.1.0"

__all__ = [
    "Workspace", "SqlChange", "CodeChange", "WorkflowChange", "SchemaMigration", "SkillChange", "Composite",
    "Verdict", "Finding", "build_demo", "scenarios", "run_benchmark", "verify_and_repair", "RuleRepairAgent",
    "ChatAgent", "ChatClient", "HFClient", "report_html", "save_report", "show", "__version__",
]
