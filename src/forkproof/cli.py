"""Command line: ``forkproof demo | verify | fix | audit | bench | arena | studio | mcp | stats``.

Exit codes: 0 SAFE, 4 WARN, 3 INCOMPLETE, 2 BLOCK, 1 error.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, List

EXIT = {"SAFE": 0, "WARN": 4, "INCOMPLETE": 3, "BLOCK": 2}


def _print_verdicts(verdicts: List[Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps([v.to_dict() for v in verdicts], indent=2, default=str))
        return
    for v in verdicts:
        print(v.summary())
        print()


def _proposal_from_args(args: argparse.Namespace) -> Any:
    from .proposals import CodeChange, Composite, SchemaMigration, SkillChange, SqlChange, WorkflowChange

    parts = []
    if args.sql:
        sql = Path(args.sql[1:]).read_text() if args.sql.startswith("@") else args.sql
        parts.append(SqlChange(sql, metric=args.metric, title=args.title or "CLI SQL"))
    for spec in args.file or []:
        target, _, source = spec.partition("=")
        parts.append(CodeChange({target: Path(source).read_text()}, title=args.title or f"edit {target}"))
    for spec in args.workflow or []:
        target, _, source = spec.partition("=")
        parts.append(WorkflowChange(target, Path(source).read_text(), title=args.title or f"edit {target}"))
    for spec in args.skill or []:
        target, _, source = spec.partition("=")
        parts.append(SkillChange(target, Path(source).read_text(), title=args.title or f"edit {target}"))
    if args.migration:
        m = json.loads(Path(args.migration).read_text())
        parts.append(SchemaMigration(renames=m.get("renames", {}), units=m.get("units", {}),
                                     deprecate=m.get("deprecate", {}), title=args.title or m.get("title", "migration")))
    if not parts:
        raise SystemExit("nothing to verify: pass --sql, --file, --workflow, --skill, or --migration")
    return parts[0] if len(parts) == 1 else Composite(parts, title=args.title or "change set")


def cmd_demo(args: argparse.Namespace) -> int:
    from .demo import build_demo, scenarios
    from .engine import Workspace
    from .viz import save_report

    root = build_demo(args.out)
    ws = Workspace(root)
    st = ws.stats()
    if not args.json:
        total = sum(v for k, v in st["counts"].items() if not k.startswith("_"))
        print(f"workspace {root}: {total} nodes, {st['counts'].get('_relationships', 0)} relationships, "
              f"{len(st['tables'])} tables profiled, loaded in {sum(st['load_ms'].values()):.0f} ms, "
              f"ontology stored natively: {st['native_ontology']}\n")
    verdicts, mismatches = [], 0
    for sc in scenarios():
        v = ws.verify(sc.proposal)
        verdicts.append(v)
        if v.status != sc.expect:
            mismatches += 1
    _print_verdicts(verdicts, args.json)
    if args.report:
        path = save_report(ws, verdicts, args.report)
        if not args.json:
            print(f"report written to {path}")
    if not args.json:
        print(f"{len(verdicts) - mismatches}/{len(verdicts)} scenarios matched their expected verdict")
    return 0 if mismatches == 0 else 1


def cmd_verify(args: argparse.Namespace) -> int:
    from .engine import Workspace
    from .viz import save_report

    ws = Workspace(args.workspace, store=args.store)
    v = ws.verify(_proposal_from_args(args))
    _print_verdicts([v], args.json)
    if args.gram and v.witness:
        Path(args.gram).write_text(v.witness.gram)
    if args.report:
        save_report(ws, [v], args.report)
    if args.commit and v.status in {"SAFE", "WARN"}:
        ws.commit(_proposal_from_args(args), v)
        if not args.json:
            print("committed to the canonical store")
    return EXIT[v.status]


def cmd_fix(args: argparse.Namespace) -> int:
    from .agents import ChatAgent, ChatClient, verify_and_repair
    from .engine import Workspace

    ws = Workspace(args.workspace)
    agent = None
    if args.llm:
        agent = ChatAgent(ChatClient.preset(args.llm, model=args.model))
    proposal = _proposal_from_args(args)
    if args.task and agent is not None:
        proposal = agent.first(args.task, ws, metric=args.metric)
    steps = verify_and_repair(ws, proposal, agent=agent, task=args.task or "", max_rounds=args.rounds)
    for st in steps:
        print(f"round {st.round} [{st.agent}]: {st.verdict.status}  {', '.join(f.code for f in st.verdict.findings) or 'no findings'}")
        for n in st.notes:
            print(f"    {n}")
        if hasattr(st.proposal, "sql"):
            print("    " + st.proposal.sql.replace("\n", "\n    "))
    return EXIT[steps[-1].verdict.status]


def cmd_audit(args: argparse.Namespace) -> int:
    from .engine import Workspace
    from .proposals import WorkflowChange

    ws = Workspace(args.workspace)
    verdicts = [ws.verify(WorkflowChange(path, text, title=f"audit {path}")) for path, (_, text) in ws.workflows.items()]
    _print_verdicts(verdicts, args.json)
    worst = max((EXIT[v.status] for v in verdicts), default=0, key=lambda c: {0: 0, 4: 1, 3: 2, 2: 3}[c])
    return worst


def cmd_bench(args: argparse.Namespace) -> int:
    from .bench import run_benchmark

    result = run_benchmark(out=args.out, cases=args.cases, seed=args.seed, verbose=not args.json)
    if args.json:
        print(json.dumps(result, indent=2, default=str))
    return 0


def cmd_arena(args: argparse.Namespace) -> int:
    from .arena import run_arena
    from .engine import Workspace
    from .providers import Router
    from .viz.arena import save_arena

    router = Router()
    if not router.providers:
        print("No providers configured. Set any of GROQ_API_KEY, NVIDIA_API_KEY, GEMINI_API_KEY, "
              "or CLOUDFLARE_API_TOKEN with CLOUDFLARE_ACCOUNT_ID.", file=sys.stderr)
        return 1
    if args.workspace:
        ws = Workspace(args.workspace)
    else:
        from .demo import build_demo

        ws = Workspace(build_demo(args.demo_dir))
    print(f"providers: {', '.join(router.providers)}")
    result = run_arena(ws, router, max_rounds=args.rounds, workers=args.workers, progress=not args.json)
    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        t = result["totals"]
        print(f"\n{t['guided_safe']}/{t['attempts']} attempts reached a verified-safe query "
              f"({t['raw_safe']} on the first try, {t['fixed_by_feedback']} fixed by the witness, {t['errors']} errors)")
        for r in result["leaderboard"]:
            print(f"  {r['model']:<22} first {r['raw_safe']}/{r['tasks']}  guided {r['guided_safe']}/{r['tasks']}  "
                  f"fixed {r['fixed_by_feedback']}  {int(r['avg_latency_ms'])}ms")
    if args.report:
        import json as _json

        Path(args.out_json).write_text(_json.dumps(result, indent=2, default=str))
        print("arena page:", save_arena(result, args.report))
        print("arena data:", args.out_json)
    return 0


def cmd_studio(args: argparse.Namespace) -> int:
    from .engine import Workspace
    from .studio import export_studio

    if args.workspace:
        ws = Workspace(args.workspace)
        from .proposals import WorkflowChange

        proposals = [WorkflowChange(p, t, title=f"workflow {p}") for p, (_, t) in ws.workflows.items()]
    else:
        from .demo import build_demo, scenarios

        ws = Workspace(build_demo(args.demo_dir))
        proposals = [s.proposal for s in scenarios()]
    path = export_studio(ws, proposals, args.out)
    print(f"studio written to {path}; serve it over http(s), for example: python -m http.server -d {Path(path).parent}")
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    from .mcp import serve

    serve(args.workspace)
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    from .engine import Workspace

    ws = Workspace(args.workspace)
    print(json.dumps(ws.stats(), indent=2, default=str))
    return 0


def main(argv: List[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="forkproof", description="Verify AI agent changes in disposable Relate graph forks.")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("demo", help="build the demo workspace and run every scenario")
    d.add_argument("--out", default="forkproof_demo")
    d.add_argument("--report", default="forkproof_report.html")
    d.add_argument("--json", action="store_true")
    d.set_defaults(fn=cmd_demo)

    def proposal_args(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--workspace", "-w", required=True)
        sp.add_argument("--sql", help="SQL text, or @path to read it from a file")
        sp.add_argument("--metric")
        sp.add_argument("--file", action="append", help="TARGET=SOURCE: replace a source file")
        sp.add_argument("--workflow", action="append", help="TARGET=SOURCE: replace a workflow file")
        sp.add_argument("--skill", action="append", help="TARGET=SOURCE: replace a skill file")
        sp.add_argument("--migration", help="JSON file with renames, units, deprecate")
        sp.add_argument("--title")

    v = sub.add_parser("verify", help="verify one proposal against a workspace")
    proposal_args(v)
    v.add_argument("--store", default=":memory:", help="canonical store: :memory:, a directory, or a .rl file")
    v.add_argument("--json", action="store_true")
    v.add_argument("--gram", help="write the witness .gram text here")
    v.add_argument("--report", help="write an HTML report here")
    v.add_argument("--commit", action="store_true", help="commit to the canonical store when SAFE or WARN")
    v.set_defaults(fn=cmd_verify)

    f = sub.add_parser("fix", help="verify, then repair from the witness until SAFE")
    proposal_args(f)
    f.add_argument("--task", help="natural-language task for the model to start from")
    f.add_argument("--llm", choices=["ollama", "lmstudio", "groq", "openrouter", "gemini", "openai"])
    f.add_argument("--model")
    f.add_argument("--rounds", type=int, default=4)
    f.set_defaults(fn=cmd_fix)

    a = sub.add_parser("audit", help="model-check every workflow in a workspace")
    a.add_argument("--workspace", "-w", required=True)
    a.add_argument("--json", action="store_true")
    a.set_defaults(fn=cmd_audit)

    b = sub.add_parser("bench", help="run the generated adversarial benchmark")
    b.add_argument("--out", default="forkproof_bench")
    b.add_argument("--cases", type=int, default=150)
    b.add_argument("--seed", type=int, default=20261111)
    b.add_argument("--json", action="store_true")
    b.set_defaults(fn=cmd_bench)

    ar = sub.add_parser("arena", help="free LLMs attempt the tasks; FORKPROOF verifies each and feeds the witness back")
    ar.add_argument("--workspace", "-w", help="workspace to use; omit for the demo")
    ar.add_argument("--demo-dir", default="forkproof_demo")
    ar.add_argument("--rounds", type=int, default=3)
    ar.add_argument("--workers", type=int, default=4)
    ar.add_argument("--report", default="forkproof_arena.html", help="write the leaderboard HTML here")
    ar.add_argument("--out-json", default="forkproof_arena.json")
    ar.add_argument("--json", action="store_true")
    ar.set_defaults(fn=cmd_arena)

    st = sub.add_parser("studio", help="write the zero-install browser studio (Relate WASM) as one HTML file")
    st.add_argument("--workspace", "-w", help="workspace to export; omit to export the demo with its scenarios")
    st.add_argument("--demo-dir", default="forkproof_demo")
    st.add_argument("--out", default="site/index.html")
    st.set_defaults(fn=cmd_studio)

    m = sub.add_parser("mcp", help="serve the verification tools to coding agents over MCP stdio")
    m.add_argument("--workspace", "-w", required=True)
    m.set_defaults(fn=cmd_mcp)

    s = sub.add_parser("stats", help="print graph counts and load timings")
    s.add_argument("--workspace", "-w", required=True)
    s.set_defaults(fn=cmd_stats)

    args = p.parse_args(argv)
    try:
        return args.fn(args)
    except SystemExit:
        raise
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
