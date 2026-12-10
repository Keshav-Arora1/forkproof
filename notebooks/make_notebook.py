"""Builds forkproof_demo.ipynb. Run: python notebooks/make_notebook.py"""
import json
from pathlib import Path

cells = []


def md(text):
    cells.append({"cell_type": "markdown", "id": f"c{len(cells):02d}", "metadata": {}, "source": text.strip("\n").splitlines(True)})


def code(text):
    cells.append({"cell_type": "code", "id": f"c{len(cells):02d}", "metadata": {}, "execution_count": None, "outputs": [],
                  "source": text.strip("\n").splitlines(True)})


md("""
# FORKPROOF: catch the agent change that passes every test

An AI agent proposes a change: a SQL metric, a refactor, a workflow edit, a schema migration.
FORKPROOF copies the workspace graph into a disposable Relate `:memory:` fork, applies the change
there, and runs four gates against what the data, the code, and the workflows actually do:

| Gate | What it proves |
| --- | --- |
| Data reality | joins that multiply rows, cents reported as dollars, excluded rows leaking in (measured with DuckDB) |
| Control flow | auth guards that no longer cover a payment or a write, swallowed errors, SQL built from user input |
| Concurrency | double charges and deadlocks, found by searching every interleaving |
| Skill drift | agent skills that still teach a renamed column or a retired metric |

The canonical store is never written during verification. When a gate fails you get the smallest
subgraph that still proves the failure, re-checked in a fresh fork, plus the measured impact.

Everything below runs on a free CPU runtime with no API key. Kaggle: turn on Internet in the
notebook settings so `pip` can install packages.
""")

code("""
REPO = "https://github.com/Keshav-Arora1/forkproof"  # set this to where the repo lives

import importlib.util, subprocess, sys
if importlib.util.find_spec("forkproof") is None:
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", f"git+{REPO}.git"], check=True)
import forkproof
print("forkproof", forkproof.__version__)
""")

md("""
## 1. Build a workspace

The demo company has an ontology with business metrics, six Parquet tables generated from a fixed
seed, a Python and a TypeScript billing service, two concurrent workflows, and two agent skills.
Loading it profiles every table and every declared join with DuckDB and lowers every function to a
control-flow graph.
""")

code("""
from forkproof import Workspace, build_demo, scenarios, show

root = build_demo("northwind")
ws = Workspace(root)
st = ws.stats()
print(f"{sum(v for k, v in st['counts'].items() if not k.startswith('_'))} nodes, "
      f"{st['counts']['_relationships']} relationships, {len(st['tables'])} tables profiled")
print("load time per layer (ms):", st["load_ms"])
print("ontology stored with Relate's db.ontology.set:", st["native_ontology"])
""")

md("""
## 2. Verify eleven agent proposals

Each proposal gets its own fork. Click a proposal on the left to replay the fork split and the
witness path.
""")

code("""
verdicts = [ws.verify(s.proposal) for s in scenarios()]
for s, v in zip(scenarios(), verdicts):
    print(f"{v.status:<11} expected {s.expect:<11} {s.title}")
show(verdicts, ws)
""")

md("""
## 3. The revenue query an agent would ship

It runs, returns a plausible number, and is wrong four ways. The impact line is measured by running
both the proposal and the canonical metric definition on the data.
""")

code("""
v = verdicts[0]
print(v.summary())
print()
print(v.witness.gram)
""")

md("""
## 4. A refactor that keeps every unit test green

The demo ships the kind of unit tests most teams write: the handler is called directly with a mocked
admin user. Run them against the original and the refactored endpoint.
""")

code("""
import os, shutil, subprocess, sys
from forkproof.demo import REFUNDS_PY, REFUNDS_PY_REFACTORED

def run_tests(source):
    (root / "src/billing/refunds.py").write_text(source)
    env = {**os.environ, "PYTHONPATH": str(root / "src")}
    out = subprocess.run([sys.executable, "-m", "pytest", "-q", "--color=no", "-p", "no:cacheprovider", str(root / "tests")], capture_output=True, text=True, env=env)
    return out.stdout.strip().splitlines()[-1]

print("original:  ", run_tests(REFUNDS_PY))
print("refactored:", run_tests(REFUNDS_PY_REFACTORED))
(root / "src/billing/refunds.py").write_text(REFUNDS_PY)

refactor = next(s for s in scenarios() if s.id == "refund-refactor")
show(ws.verify(refactor.proposal))
""")

md("""
## 5. Self-repair with no model

The gates return repair hints. `verify_and_repair` applies them and re-verifies in a new fork until
the proposal is safe. No API key and no model download.
""")

code("""
from forkproof import verify_and_repair

for sid in ["revenue-naive", "capture-fast", "ledger-inversion"]:
    sc = next(s for s in scenarios() if s.id == sid)
    print(f"== {sc.title}")
    for step in verify_and_repair(ws, sc.proposal):
        print(f"  round {step.round}: {step.verdict.status}  {', '.join(f.code for f in step.verdict.findings) or 'clean'}")
        for note in step.notes:
            print("    ", note)
    if hasattr(step.proposal, "sql"):
        print(step.proposal.sql)
""")

md("""
## 6. Optional: let a model do the work, weak models included

Pick any one. FORKPROOF feeds the witness back to the model after each rejection, so a small model
gets told exactly which rows leaked and which join multiplied them.

* Local and free: Ollama (`ollama pull qwen2.5-coder:7b`) or a Hugging Face model on a free GPU.
* Free tiers: Groq, OpenRouter `:free` models, Gemini. Put the key in the matching environment
  variable (`GROQ_API_KEY`, `OPENROUTER_API_KEY`, `GEMINI_API_KEY`). Keys are read at runtime and never stored.

The cell skips itself when no provider is configured.
""")

code("""
import os
from forkproof import ChatAgent, ChatClient

provider = next((p for p, env in [("groq", "GROQ_API_KEY"), ("openrouter", "OPENROUTER_API_KEY"),
                                  ("gemini", "GEMINI_API_KEY"), ("openai", "OPENAI_API_KEY")] if os.environ.get(env)), None)
USE_HF = False  # set True on a GPU runtime to run Qwen2.5-Coder-1.5B locally

agent = None
if provider:
    agent = ChatAgent(ChatClient.preset(provider))
elif USE_HF:
    from forkproof import HFClient
    agent = ChatAgent(HFClient("Qwen/Qwen2.5-Coder-1.5B-Instruct"))

if agent is None:
    print("No model configured; skipping. The rule-based loop above needs none.")
else:
    task = "Weekly net revenue in dollars for finance."
    first = agent.first(task, ws, metric="net_revenue")
    for step in verify_and_repair(ws, first, agent=agent, task=task, max_rounds=4):
        print(f"round {step.round} [{step.agent}]: {step.verdict.status} {[f.code for f in step.verdict.findings]}")
        print(step.proposal.sql)
""")

md("""
## 6b. The arena: many free models at once, every answer verified

If you set any of `GROQ_API_KEY`, `CLOUDFLARE_API_TOKEN` + `CLOUDFLARE_ACCOUNT_ID`, `NVIDIA_API_KEY`, or
`GEMINI_API_KEY`, this points every reachable free model at the same tasks and verifies each answer in a
fork. The router keeps every provider under its rate limit, so a run of dozens of calls does not trip a
QPM or TPM limit. The cell writes an interactive leaderboard and skips itself when no key is set.
""")

code("""
import os
from forkproof import Router, run_arena
from forkproof.viz.arena import save_arena

router = Router()
if not router.providers:
    print("No provider keys set; skipping. Set GROQ_API_KEY, CLOUDFLARE_API_TOKEN + CLOUDFLARE_ACCOUNT_ID, "
          "NVIDIA_API_KEY, or GEMINI_API_KEY to run the arena.")
else:
    print("providers:", ", ".join(router.providers))
    result = run_arena(ws, router, max_rounds=3, workers=4, progress=True)
    t = result["totals"]
    print(f"\\n{t['guided_safe']}/{t['attempts']} reached a verified-safe query; "
          f"{t['fixed_by_feedback']} were fixed by the witness; {t['errors']} errors.")
    print("leaderboard HTML:", save_arena(result, "forkproof_arena.html"))
    from IPython.display import HTML, display
    display(HTML(save_arena(result, "forkproof_arena.html") and open("forkproof_arena.html").read()))
""")

md("""
## 7. Why vector search alone picks the wrong metric

Relate's vector index returns the nearest metric definitions. Scores are Relate's rescaled cosine
(0.5 means orthogonal); the raw cosine is shown next to it. The graph then checks each hit.
""")

code("""
for hit in ws.find_metric("net revenue after refunds in dollars"):
    print(f"{hit['id']:<24} score {hit['score']:.3f} (raw cosine {hit['raw_cosine']:.3f})  {hit['verdict']:<28} {hit['note']}")
""")

md("""
## 8. Benchmark and ablations

162 generated cases: 150 across the four tracks (a third of them safe changes, so false blocks are
measured) plus 12 cases where the only honest answer is INCOMPLETE. The same suite runs with one
layer removed at a time. The cases were written by the same authors as the gates, so read this as a
regression and ablation suite rather than an independent benchmark.
""")

code("""
from forkproof import run_benchmark

result = run_benchmark(out="bench")
print()
print("full system by track:", {k: f"{v['passed']}/{v['cases']}" for k, v in result["by_track"]["forkproof"].items()})
print(open("bench/FAILURES.md").read())
""")

md("""
## 9. The same checks in a browser, and for coding agents

`export_studio` writes one HTML file that runs Relate compiled to WebAssembly. It stores the graph
in the browser's OPFS, rebuilds each fork in the page, and replays every gate query to confirm the
browser engine returns the native rows. Download the file and open it from any https host (GitHub
Pages works), or see the hosted copy linked in the README.

`forkproof mcp -w <project>` serves the same checks to Kiro, Claude Code, or Cursor over MCP.
The cell below talks to that server directly to show what an agent receives.
""")

code("""
from forkproof.studio import export_studio
print(export_studio(ws, [s.proposal for s in scenarios()], "site/index.html"))

import json, subprocess
from forkproof.demo import NAIVE_REVENUE_SQL
msgs = [
    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "notebook", "version": "0"}}},
    {"jsonrpc": "2.0", "method": "notifications/initialized"},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "forkproof_fix_sql", "arguments": {"sql": NAIVE_REVENUE_SQL, "metric": "net_revenue"}}},
]
out = subprocess.run([sys.executable, "-m", "forkproof.cli", "mcp", "-w", str(root)], input="\\n".join(json.dumps(m) for m in msgs) + "\\n",
                     capture_output=True, text=True, timeout=300).stdout.splitlines()
reply = json.loads(out[-1])["result"]["structuredContent"]
for r in reply["rounds"]:
    print(f"round {r['round']}: {r['status']} {r['findings']}")
print(reply["final_sql"])
""")

md("""
## 10. Use it on your own project

Point `Workspace` at a directory with any of these:

```
your_project/
  forkproof.yaml       tables, joins, metrics, required filters, auth guard names
  data/*.parquet|csv   real or sampled tables (one file per table)
  src/**/*.py|ts       services
  workflows/*.yaml     concurrent actors and their steps
  skills/**/SKILL.md   agent instructions
```

Then `ws.verify(SqlChange(...))`, `CodeChange({...})`, `WorkflowChange(...)`, or `SchemaMigration(...)`.
The command line does the same: `forkproof verify -w your_project --sql @query.sql --metric net_revenue`.
""")

code("""
from forkproof import save_report
print(save_report(ws, verdicts, "forkproof_report.html"))
""")

nb = {"cells": cells, "metadata": {"kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
                                   "language_info": {"name": "python"}}, "nbformat": 4, "nbformat_minor": 5}
Path(__file__).with_name("forkproof_demo.ipynb").write_text(json.dumps(nb, indent=1))
print("wrote", Path(__file__).with_name("forkproof_demo.ipynb"))
