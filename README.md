# FORKPROOF

FORKPROOF verifies a change an AI agent proposes before anything real is touched. The change can be a SQL metric, a code refactor, a workflow edit, or a schema migration. FORKPROOF copies the workspace graph into a disposable [Relate](https://relatedb.ai) `:memory:` fork, applies the change there, and checks it against what the data, the code, and the workflows actually do.

It runs offline on a laptop, in Colab, or in Kaggle. No API key is needed. If you have a model, weak or strong, FORKPROOF feeds it the failure and lets it try again.

> **Pinned Versions (Verified):** Browser Studio pins **`@relate/relate-wasm@1.4.0`** (`src/forkproof/studio/__init__.py`). Python core targets **`relate-db>=1.4.0`** (`pyproject.toml`, Python `>=3.9`), verified green in CI on **`relate-db==1.6.0`** (for strict baseline lock, `pip install relate-db==1.4.0` or `pip install -e .`).

```
pip install "git+https://github.com/Keshav-Arora1/forkproof.git"
forkproof demo            # builds a sample company, verifies 11 agent proposals, writes forkproof_report.html
forkproof studio          # writes site/index.html: the same checks re-run on Relate WASM in your browser
forkproof mcp -w project  # lets Kiro, Claude Code, or Cursor call FORKPROOF before they edit
```

Or open [`notebooks/forkproof_demo.ipynb`](notebooks/forkproof_demo.ipynb) in Colab or Kaggle. It needs only a free CPU runtime. In this repository's sandbox the notebook executes in about 35 seconds after the packages are installed.

## What it catches

| Gate | Evidence it uses | Example from the demo |
| --- | --- | --- |
| Data reality | DuckDB profiles of every table and declared join | A revenue query joins line items. The join is declared 1:N, and the data shows up to 5 items per order. It also sums cents as dollars and lets 335 refunded orders through. FORKPROOF runs both the proposal and the canonical metric on the data: 121,152,743.00 against 357,300.45, a 339x error. |
| Control flow | Tree-sitter control-flow graphs of Python and TypeScript, base and proposed side by side, following calls into helpers | A refactor drops `@require_auth` and `require_role`, swallows payment errors, and builds SQL from the order id. The project's mocked unit tests pass before and after. Moving the write into a helper does not hide it. |
| Concurrency | Breadth-first search over every interleaving of the workflow actors | Removing the invoice lock lets a retry and the original run both call `stripe.charge`. The counterexample is 4 steps long. |
| Skill drift | Agent skills linked to the graph nodes they mention, pinned by content hash | A migration renames `invoices.total` to `invoices.total_cents` and retires `open_ar`. A skill still teaches both. FORKPROOF rewrites the skill's SQL, including `/ 100.0`, and re-verifies it. |
| Observability | `eval`, dynamic imports, `getattr` dispatch, syntax errors, unprofiled tables | Returns INCOMPLETE instead of SAFE. |

Every verdict is one of SAFE, WARN, INCOMPLETE, or BLOCK. SAFE means every gate passed and nothing the change touches crossed an opaque boundary.

## How a verification runs

1. The canonical store holds five layers in one Relate graph: ontology, data profiles, code, workflows, and skills. It is snapshotted, then hydrated into a fresh `:memory:` store in about 22 ms for the demo's 179 nodes.
2. The proposal is applied to the fork only. A SQL proposal becomes a `ProposedQuery` subgraph parsed with sqlglot. A code change is ingested as a second revision next to the base. A workflow change is ingested as a proposed state graph.
3. The gates run as Cypher 25 queries in the fork. The control-flow gate uses quantified path patterns with `SHORTEST 1` to find a path from a function's entry, through its blocks and into the helpers it calls, to a payment or write that avoids every auth guard.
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
forkproof arena                                                        # free models attempt the tasks, all verified
forkproof bench                                                         # generated suite plus ablations
```

## Browser studio (zero install)

`forkproof studio` writes one HTML file (`site/index.html`). The included GitHub Actions workflow publishes it to GitHub Pages on every push. Opened in a browser, it:

- loads `@relate/relate-wasm` 1.4.0 in a dedicated worker and writes the canonical graph to OPFS (`opfs://forkproof-<workspace>`), reopening it on later visits; where OPFS is unavailable it says so and uses `:memory:`;
- rebuilds any proposal's fork in the page (a copy of the OPFS store plus the proposal's delta) and replays every gate query the native engine ran. In headless Chromium verification, all 138 gate queries across the 11 demo proposals returned exactly the native rows (forks built in 74 to 128 ms);
- model-checks workflow YAML you edit, with the graph built and searched in the page;
- runs your own Cypher (or any of the 5 one-click preset queries, including `SHORTEST 1` call-to-sink paths and measured join fan-out vs declared cardinality) against a scratch fork.

The browser does not parse SQL or source code. Proposals of those kinds are analyzed natively when the page is built, then re-verified in the browser by replay.

## For coding agents: MCP

`forkproof mcp -w project` serves seven tools over MCP stdio (revision 2025-06-18): `forkproof_schema`, `forkproof_verify_sql`, `forkproof_fix_sql`, `forkproof_verify_code`, `forkproof_verify_workflow`, `forkproof_verify_migration`, and `forkproof_find_metric`. Register it in Kiro (`.kiro/settings/mcp.json`), Claude Code, or Cursor:

```json
{"mcpServers": {"forkproof": {"command": "forkproof", "args": ["mcp", "-w", "/path/to/project"]}}}
```

The server tells the agent to verify every query, edit, and migration before applying it, to never apply a BLOCK, and to treat INCOMPLETE as not proven.

## Models: none, free, weak, or strong

| Option | Key | Notes |
| --- | --- | --- |
| `RuleRepairAgent` | none | Applies the gates' own repair hints. Fixes the demo's SQL, double-charge, and deadlock cases. |
| Ollama or LM Studio | none | `ChatClient.preset("ollama", model="qwen2.5-coder:7b")` |
| Hugging Face local | none | `HFClient("Qwen/Qwen2.5-Coder-1.5B-Instruct")` on a free Colab or Kaggle GPU. Install with `pip install "forkproof[hf] @ git+https://github.com/Keshav-Arora1/forkproof.git"`. |
| Groq, OpenRouter `:free`, Gemini | free tier | `GROQ_API_KEY`, `OPENROUTER_API_KEY`, `GEMINI_API_KEY` |
| OpenAI or any OpenAI-compatible endpoint | yours | `OPENAI_API_KEY`, or `FORKPROOF_BASE_URL` and `FORKPROOF_MODEL` |

Keys are read from the environment at call time and are never written anywhere. The model only proposes. The gates decide, so a weak model's mistakes are caught and explained back to it.

## The arena: many free models at once, every answer verified

`forkproof arena` points a pool of free models at the same tasks and verifies every answer in a fork. It demonstrates the whole thesis in one run: a verifier plus the proof turns unreliable free models into ones that land on the correct, data-checked query.

```
forkproof arena                 # uses whichever of the keys below are set; writes forkproof_arena.html
```

| Provider | Keys | Set up |
| --- | --- | --- |
| Groq | `GROQ_API_KEY` | gpt-oss-20b/120b, qwen3 |
| Cloudflare Workers AI | `CLOUDFLARE_API_TOKEN` + `CLOUDFLARE_ACCOUNT_ID` | llama-3.3-70b, qwen2.5-coder-32b, mistral-small, granite |
| NVIDIA NIM | `NVIDIA_API_KEY` | nemotron, laguna |
| Gemini | `GEMINI_API_KEY` | gemini-flash-lite |

The router in `forkproof/providers.py` gives every provider a thread-safe token bucket for requests per minute and, where the provider exposes it, tokens per minute (serialized at 5,000 TPM on Groq so parallel workers never collide on its 8,000 TPM free ceiling), plus a daily budget (Cloudflare neurons). On a 429, a 503, or a timeout it puts the model on a short cooldown and fails over cleanly, stopping immediately if a provider reports its daily allocation exhausted. A real 10-model, 40-attempt run across Groq, Cloudflare Workers AI, NVIDIA NIM, and Gemini finished with zero errors and stayed inside every free tier: 35 of 40 attempts reached a verified-safe query, 31 on the first try and 4 fixed by the witness after a blocked first attempt. `forkproof_arena.html` in the bundle is that run.

```python
from forkproof import Workspace, build_demo, Router, run_arena
ws = Workspace(build_demo("demo"))
result = run_arena(ws, Router())          # only the providers whose keys are set take part
```

## Benchmark and ablations

`forkproof bench` generates 162 cases from a fixed seed and freezes them with a SHA-256 manifest:

- 150 cases across semantic metrics (40), data reality (40), refactors with green tests (40), and concurrency and skill drift (30). 55 of them are SAFE changes, so false blocks are measured.
- 12 cases where the only honest answer is INCOMPLETE.

The suite then runs with one layer removed at a time. Results from this repository's sandbox (Linux x86_64, Python 3.11, relate-db 1.4.0):

| System | Passed | False SAFE on unsafe cases | False BLOCK on safe cases | p50 latency |
| --- | --- | --- | --- | --- |
| FORKPROOF, all layers | 162/162 | 0 | 0/55 | 38 ms |
| Metadata-only ontology (no data profiles, no observability gate) | 124/162 | 35 | 0/55 | 28 ms |
| Without control-flow diffing | 133/162 | 26 | 0/55 | 36 ms |
| Without interleaving search | 154/162 | 8 | 0/55 | 38 ms |
| Without the observability gate | 150/162 | 9 | 0/55 | 38 ms |

Read these numbers as a regression and ablation suite. The same authors wrote the cases and the gates, so 162/162 says the gates do what they were built to do. It says nothing about how FORKPROOF compares with other tools. The ablation rows show which layer catches which class of bug. The suite also earns its keep: its SAFE cases exposed a fan-out measurement bug that falsely blocked a plain N:1 join, which is now fixed.

## Algorithms

- **Witness minimization by QuickXplain.** A failing gate hands back the node and edge ids it used. The minimizer reduces that to a 1-minimal core: removing any remaining element makes the finding disappear. It uses Junker's QuickXplain, a divide-and-conquer search that needs O(k log(n/k)) gate re-runs for a core of size k, instead of one re-run per element. The gates are monotone under element removal, which is exactly QuickXplain's precondition. Minimization never changes a verdict; it only shrinks the displayed proof, so it carries no correctness risk. On the demo it cuts, for example, capture-fast to 3 of 7 edges and the migration proof to 2 of 5. Every minimized proof is re-verified in a clean fork before it is shown, including the control-flow proofs, which carry one guarded base path so the before/after difference is reproducible on the subgraph alone.
- **Symmetry-reduced model checking.** Two retry workers running the same steps produce states that differ only by swapping the workers. The interleaving search folds each state to the lexicographically smallest relabelling of interchangeable actor instances, a sound quotient for reachability of a bad state. On the invoice-capture workflow it explores 36 to 37 percent fewer states; where actors differ it changes nothing. It is verified to give identical verdicts and counterexamples to the exhaustive search on every concurrency case.
- **Hybrid retrieval by reciprocal-rank fusion.** Metric lookup fuses two rankings, cosine over the vector index and BM25 over the full-text index, with RRF (sum of 1 / (60 + rank)), which stays invariant to the two scores living on different scales. The graph then audits each hit for deprecation, unit drift, and conflicting domains. Retrieval only orders candidates; the gates decide, so this cannot affect a verdict.

Planned next: scoped dependency-slice forks, so verification latency stays flat as the canonical graph grows. This needs a per-gate slice that is provably complete for the absence-based gates (a naive slice would make `UNPROFILED_TABLE` fire on a table whose profile was sliced out), so it ships only once it is validated to match full-graph verdicts on every case.

## Relate features used

- An embedded `:memory:` store per fork, created and closed in Python with `relate-db`. Canonical stores can also be a directory or a `.rl` file (`--store`).
- Cypher 25: quantified path patterns with inline predicates, `SHORTEST 1`, `EXISTS {}` subqueries, and dynamic labels and types (`SET n:$(labels)`, `CREATE ()-[:$(type)]->()`).
- Schema: uniqueness and property-type constraints, range, text, full-text, and vector indexes.
- `SEARCH m IN (VECTOR INDEX ...)` for metric lookup. Relate rescales cosine to [0, 1], and FORKPROOF reports the raw cosine next to it.
- `db.ontology.set` (preview feature `RELATE_PREVIEW=ontology`) stores the workspace as an Ontology Graph Spec 1.1.0 document.

## Limits

- **Analysis depth.** Paths follow calls from changed functions into helpers, whether the helper is in a changed file or unchanged code. A change to a helper is checked through callers in the changed files, not through callers elsewhere. Calls are resolved by function name. Python decorators and Express middleware count as guards on the function entry.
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
  studio/        browser studio on @relate/relate-wasm: OPFS store, fork replay, workflow lab, Cypher console
  mcp.py         MCP stdio server for coding agents
  bench.py       generated suite and ablations
  demo.py        sample workspace and scenarios
tests/           pytest regression, invariant, MCP protocol, and rate-limiter suite
notebooks/       Colab and Kaggle demo
```

## License and Disclosure

MIT. Built on Relate, DuckDB, sqlglot, and tree-sitter. Built with AI coding agent assistance (Kiro Agent) and verified end-to-end with pytest, live free-tier model arena runs, and headless Chromium `@relate/relate-wasm` checks.
