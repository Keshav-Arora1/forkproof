# FORKPROOF

FORKPROOF verifies a change an AI agent proposes before anything real is touched. The change can be a SQL metric, a code refactor, a workflow edit, or a schema migration. FORKPROOF copies the workspace graph into a disposable [Relate](https://relatedb.ai) `:memory:` fork, applies the change there, and checks it against what the data, the code, and the workflows actually do.

It runs offline on a laptop, in Colab, or in Kaggle. No API key is needed. If you have a model, weak or strong, FORKPROOF feeds it the failure and lets it try again.

```
pip install "git+https://github.com/YOUR_USER/forkproof.git"
forkproof demo            # builds a sample company, verifies 11 agent proposals, writes forkproof_report.html
```

Or open [`notebooks/forkproof_demo.ipynb`](notebooks/forkproof_demo.ipynb) in Colab or Kaggle. It needs only a free CPU runtime. In this repository's sandbox the notebook executes in about 35 seconds after the packages are installed.

## What it catches

| Gate | Evidence it uses | Example from the demo |
| --- | --- | --- |
| Data reality | DuckDB profiles of every table and declared join | A revenue query joins line items. The join is declared 1:N, and the data shows up to 5 items per order. It also sums cents as dollars and lets 335 refunded orders through. FORKPROOF runs both the proposal and the canonical metric on the data: 121,152,743.00 against 357,300.45, a 339x error. |
| Control flow | Tree-sitter control-flow graphs of Python and TypeScript, base and proposed side by side | A refactor drops `@require_auth` and `require_role`, swallows payment errors, and builds SQL from the order id. The project's mocked unit tests pass before and after. |
| Concurrency | Breadth-first search over every interleaving of the workflow actors | Removing the invoice lock lets a retry and the original run both call `stripe.charge`. The counterexample is 4 steps long. |
| Skill drift | Agent skills linked to the graph nodes they mention, pinned by content hash | A migration renames `invoices.total` to `invoices.total_cents` and retires `open_ar`. A skill still teaches both. FORKPROOF rewrites the skill's SQL, including `/ 100.0`, and re-verifies it. |
| Observability | `eval`, dynamic imports, `getattr` dispatch, syntax errors, unprofiled tables | Returns INCOMPLETE instead of SAFE. |

Every verdict is one of SAFE, WARN, INCOMPLETE, or BLOCK. SAFE means every gate passed and nothing the change touches crossed an opaque boundary.

## How a verification runs

1. The canonical store holds five layers in one Relate graph: ontology, data profiles, code, workflows, and skills. It is snapshotted, then hydrated into a fresh `:memory:` store in about 22 ms for the demo's 179 nodes.
2. The proposal is applied to the fork only. A SQL proposal becomes a `ProposedQuery` subgraph parsed with sqlglot. A code change is ingested as a second revision next to the base. A workflow change is ingested as a proposed state graph.
3. The gates run as Cypher 25 queries in the fork. The control-flow gate uses quantified path patterns with `SHORTEST 1` to find a path from a function's entry to a payment or write that avoids every auth guard.
4. The witness subgraph is minimized. Edges are deleted one at a time in another fork, and a deletion is kept only if the gate still fires. The result is checked once more in a clean store and reported as `.gram` text.
5. The fork is closed. The canonical store is never written during verification. `ws.commit(proposal)` refuses BLOCKed proposals.

Forks are independent, so `ws.verify_many(proposals, workers=4)` checks several proposals at once. In the sandbox, the 11 demo proposals took 699 ms one after another and 296 ms with 4 workers, with identical verdicts.

## Use it from Python

```python
from forkproof import Workspace, SqlChange, CodeChange, WorkflowChange, SchemaMigration, verify_and_repair, show

ws = Workspace("path/to/project")
v = ws.verify(SqlChange(open("query.sql").read(), metric="net_revenue"))
print(v.summary())        # findings, measured impact, witness size, timings
print(v.witness.gram)     # minimal proof subgraph
show(v)                   # interactive view in a notebook

steps = verify_and_repair(ws, SqlChange(...))   # zero-model repair loop
```

A project directory can contain any of these:

```
forkproof.yaml       tables, joins (declared cardinality), metrics (unit, required filters, replacements), auth guard names
data/*.parquet|csv   one file per table, real or sampled
src/**/*.py|ts       services
workflows/*.yaml     concurrent actors and their steps (check, write, effect, lock, unlock)
skills/**/SKILL.md   agent instructions
```

## Use it from the command line

```
forkproof verify -w project --sql @query.sql --metric net_revenue     # exit 0 SAFE, 4 WARN, 3 INCOMPLETE, 2 BLOCK
forkproof verify -w project --file src/billing/refunds.py=new_refunds.py --gram witness.gram
forkproof verify -w project --migration migration.json
forkproof fix    -w project --sql @query.sql --metric net_revenue      # repair from the witness until SAFE
forkproof fix    -w project --task "weekly net revenue" --llm ollama   # let a model write it, FORKPROOF checks it
forkproof audit  -w project                                            # model-check every workflow
forkproof bench                                                         # generated suite plus ablations
```

## Models: none, free, weak, or strong

| Option | Key | Notes |
| --- | --- | --- |
| `RuleRepairAgent` | none | Applies the gates' own repair hints. Fixes the demo's SQL, double-charge, and deadlock cases. |
| Ollama or LM Studio | none | `ChatClient.preset("ollama", model="qwen2.5-coder:7b")` |
| Hugging Face local | none | `HFClient("Qwen/Qwen2.5-Coder-1.5B-Instruct")` on a free Colab or Kaggle GPU. Install with `pip install "forkproof[hf] @ git+https://github.com/YOUR_USER/forkproof.git"`. |
| Groq, OpenRouter `:free`, Gemini | free tier | `GROQ_API_KEY`, `OPENROUTER_API_KEY`, `GEMINI_API_KEY` |
| OpenAI or any OpenAI-compatible endpoint | yours | `OPENAI_API_KEY`, or `FORKPROOF_BASE_URL` and `FORKPROOF_MODEL` |

Keys are read from the environment at call time and are never written anywhere. The model only proposes. The gates decide, so a weak model's mistakes are caught and explained back to it.

## Benchmark and ablations

`forkproof bench` generates 162 cases from a fixed seed and freezes them with a SHA-256 manifest:

- 150 cases across semantic metrics (40), data reality (40), refactors with green tests (40), and concurrency and skill drift (30). 54 of them are SAFE changes, so false blocks are measured.
- 12 cases where the only honest answer is INCOMPLETE.

The suite then runs with one layer removed at a time. Results from this repository's sandbox (Linux x86_64, Python 3.11, relate-db 1.4.0):

| System | Passed | False SAFE on unsafe cases | False BLOCK on safe cases | p50 latency |
| --- | --- | --- | --- | --- |
| FORKPROOF, all layers | 162/162 | 0 | 0/54 | 37 ms |
| Metadata-only ontology (no data profiles, no observability gate) | 124/162 | 35 | 0/54 | 29 ms |
| Without control-flow diffing | 132/162 | 28 | 0/54 | 36 ms |
| Without interleaving search | 154/162 | 8 | 0/54 | 37 ms |
| Without the observability gate | 150/162 | 9 | 0/54 | 37 ms |

Read these numbers as a regression and ablation suite. The same authors wrote the cases and the gates, so 162/162 says the gates do what they were built to do. It says nothing about how FORKPROOF compares with other tools. The ablation rows show which layer catches which class of bug. The suite also earns its keep: its SAFE cases exposed a fan-out measurement bug that falsely blocked a plain N:1 join, which is now fixed.

## Relate features used

- An embedded `:memory:` store per fork, created and closed in Python with `relate-db`. Canonical stores can also be a directory or a `.rl` file (`--store`).
- Cypher 25: quantified path patterns with inline predicates, `SHORTEST 1`, `EXISTS {}` subqueries, and dynamic labels and types (`SET n:$(labels)`, `CREATE ()-[:$(type)]->()`).
- Schema: uniqueness and property-type constraints, range, text, full-text, and vector indexes.
- `SEARCH m IN (VECTOR INDEX ...)` for metric lookup. Relate rescales cosine to [0, 1], and FORKPROOF reports the raw cosine next to it.
- `db.ontology.set` (preview feature `RELATE_PREVIEW=ontology`) stores the workspace as an Ontology Graph Spec 1.1.0 document.

## Limits

- **Analysis depth.** Control flow is analyzed within each function. Calls to helpers are recorded as `CALLS` edges, but the gates do not follow them yet, so a write hidden inside a helper is not checked against the caller's guards. Python decorators and Express middleware count as guards on the function entry.
- **Name-based guards.** Guards and mutations are recognized by configurable name patterns (`code.auth_guards` in `forkproof.yaml`). An auth check named something else is invisible until you add it.
- **Workflow model.** Workflows are a small step language, not extracted from code. The search is exhaustive within a 50,000-state budget and reports INCOMPLETE beyond it.
- **Unit inference.** Units are inferred from column names and value distributions. Each inference carries its method and a confidence.
- **Memory and writers.** Relate holds the working graph in memory and allows one writer per persistent store. FORKPROOF keeps raw rows in DuckDB and only profiles in the graph. Every fork is a separate in-memory store.
- **Embeddings.** The built-in embedder is feature hashing, chosen to need no download. Set `FORKPROOF_EMBEDDER=st` to use sentence-transformers instead.

## Layout

```
src/forkproof/
  graph.py       Relate wrapper: batched writes (1,000 rows), snapshots, forks, content hashes
  ingest/        ontology, DuckDB reality profiles, SQL proposals, tree-sitter CFGs, workflows, skills
  gates.py       data reality, control flow, concurrency, skill drift, observability
  explorer.py    interleaving search over workflows read back from the graph
  witness.py     witness minimization, .gram rendering, causal frontier
  engine.py      Workspace: load, verify, commit, impact, skill repair, vector audit
  agents.py      rule repair, OpenAI-compatible and Hugging Face agents, verify-and-repair loop
  viz/           self-contained HTML views for notebooks and reports
  bench.py       generated suite and ablations
  demo.py        sample workspace and scenarios
notebooks/       Colab and Kaggle demo
```

## License

MIT. Built on Relate, DuckDB, sqlglot, and tree-sitter.
