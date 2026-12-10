"""Server-rendered leaderboard for a FORKPROOF arena run.

Self-contained HTML, same palette as the report, no CDN and no JavaScript.
"""
from __future__ import annotations

import html
from pathlib import Path
from typing import Any, Dict, List

_HERE = Path(__file__).parent

STATUS = {"SAFE": "#52d690", "WARN": "#e7c94a", "INCOMPLETE": "#9cc8f0", "BLOCK": "#ff5a4a", "ERROR": "#8f9c95"}


def _e(x: Any) -> str:
    return html.escape(str(x))


def _bar(label: str, value: int, total: int, color: str) -> str:
    pct = (100 * value / total) if total else 0
    return (f'<div class="row"><span class="lab">{_e(label)}</span>'
            f'<span class="track"><i style="width:{pct:.0f}%;background:{color}"></i></span>'
            f'<b>{value}/{total}</b></div>')


def arena_html(result: Dict[str, Any], title: str = "FORKPROOF arena") -> str:
    tokens = (_HERE / "style.css").read_text()
    t = result["totals"]
    lb = result["leaderboard"]
    attempts = result["attempts"]
    n_models, n_tasks = t["models"], t["tasks"]

    # Hero figures.
    raw_pct = round(100 * t["raw_safe"] / t["attempts"]) if t["attempts"] else 0
    guided_pct = round(100 * t["guided_safe"] / t["attempts"]) if t["attempts"] else 0

    rows = []
    for r in lb:
        rows.append(
            '<tr>'
            f'<td class="m"><span>{_e(r["model"])}</span><em>{_e(r["provider"])}</em></td>'
            f'<td>{_bar("raw", r["raw_safe"], r["tasks"], "#6f7f78")}</td>'
            f'<td>{_bar("guided", r["guided_safe"], r["tasks"], STATUS["SAFE"])}</td>'
            f'<td class="num">{r["fixed_by_feedback"]}</td>'
            f'<td class="num">{r["avg_rounds"]}</td>'
            f'<td class="num">{int(r["avg_latency_ms"])} ms</td>'
            f'<td class="num">{r["tokens"]:,}</td>'
            f'<td class="num">{r["errors"]}</td>'
            '</tr>')

    # Attempt grid: one dot per attempt, raw colour with a ring if guided fixed it.
    by_model: Dict[str, List[Dict[str, Any]]] = {}
    for a in attempts:
        by_model.setdefault(a["model"], []).append(a)
    tasks_order = [a["task"] for a in attempts]
    seen = []
    for tk in tasks_order:
        if tk not in seen:
            seen.append(tk)
    grid_rows = []
    for model, atts in by_model.items():
        cells = []
        amap = {a["task"]: a for a in atts}
        for tk in seen:
            a = amap.get(tk)
            if not a:
                cells.append('<td></td>')
                continue
            raw_c = STATUS.get(a["raw_status"], "#8f9c95")
            fin_c = STATUS.get(a["final_status"], "#8f9c95")
            fixed = a["fixed_by_feedback"]
            title_txt = f'{a["task"]}: raw {a["raw_status"]} -> {a["final_status"]} in {a["rounds"]} round(s)'
            ring = f'box-shadow:0 0 0 2px {fin_c}' if fixed else ''
            cells.append(f'<td title="{_e(title_txt)}"><span class="dot" style="background:{raw_c};{ring}"></span></td>')
        grid_rows.append(f'<tr><th>{_e(model)}</th>{"".join(cells)}</tr>')
    grid_head = "".join(f'<th class="task">{_e(tk)}</th>' for tk in seen)

    budgets = "; ".join(
        f'{_e(b["provider"])} {b["requests_used"]} requests'
        + (f' ({b["units_used"]}/{b["daily_units"]} units)' if b.get("units_used") is not None else '')
        for b in result.get("budgets", []) if b["requests_used"])

    body = f"""
<header class="fp-mast">
  <span class="fp-brand">FORKPROOF</span>
  <span class="fp-ws">{_e(title)}</span>
  <dl class="fp-meter">
    <div><dt>Models</dt><dd>{n_models}</dd></div>
    <div><dt>Tasks</dt><dd>{n_tasks}</dd></div>
    <div><dt>Attempts</dt><dd>{t["attempts"]}</dd></div>
    <div><dt>Errors</dt><dd>{t["errors"]}</dd></div>
  </dl>
</header>
<section class="hero">
  <div class="big"><b>{guided_pct}%</b><span>of attempts reach a verified-safe query once FORKPROOF feeds the witness back</span></div>
  <div class="big"><b>{raw_pct}%</b><span>were safe on the model's first try, before any feedback</span></div>
  <div class="big"><b>{t["fixed_by_feedback"]}</b><span>attempts started BLOCKED and were fixed by the proof, not by a smarter model</span></div>
</section>
<p class="note">Every query below was run against the real data in a disposable Relate fork. The gates decide; the model only proposes. Free models from {', '.join(sorted({b['provider'] for b in result.get('budgets', []) if b['requests_used']}))} drove this run under their rate limits.</p>
<table class="board">
  <thead><tr><th>Model</th><th>First try</th><th>With FORKPROOF</th><th>Fixed by proof</th><th>Avg rounds</th><th>Avg latency</th><th>Tokens</th><th>Errors</th></tr></thead>
  <tbody>{"".join(rows)}</tbody>
</table>
<h2 class="fp-h2">Every attempt</h2>
<p class="note">Dot colour is the model's first verdict. A green ring means the witness turned a blocked first try into a safe query.</p>
<table class="grid"><thead><tr><th></th>{grid_head}</tr></thead><tbody>{"".join(grid_rows)}</tbody></table>
<div class="legend">
  <span><i style="background:{STATUS['SAFE']}"></i> safe first try</span>
  <span><i style="background:{STATUS['BLOCK']}"></i> blocked first try</span>
  <span><i style="background:{STATUS['INCOMPLETE']}"></i> incomplete</span>
  <span><i class="ring"></i> fixed by the proof</span>
</div>
{f'<p class="note">Provider budget used this run, all under the free-tier limits: {budgets}.</p>' if budgets else ''}
<p class="note">Generated {_e(result.get("generated_at", ""))}. No numbers are invented; each comes from a real verification in this run.</p>
"""

    css = tokens.replace(".fp-root", ".arena") + """
.arena { max-width: 1100px; margin: 0 auto; padding: 0 0 48px; }
.arena .hero { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 22px; padding: 28px; }
.arena .big b { display: block; font-family: var(--display); font-weight: 800; font-size: clamp(44px, 6vw, 78px); line-height: 0.9; color: var(--safe); }
.arena .big span { color: var(--ink-2); display: block; margin-top: 8px; max-width: 34ch; }
.arena .note { color: var(--ink-3); padding: 0 28px; max-width: 92ch; }
.arena table { width: calc(100% - 56px); margin: 16px 28px; border-collapse: collapse; }
.arena .board th, .arena .board td { text-align: left; padding: 10px 12px; border-bottom: 1px solid var(--rule); vertical-align: middle; }
.arena .board thead th { color: var(--ink-3); font-weight: 500; font-size: 13px; }
.arena .board td.num, .arena .board th:nth-child(n+4) { text-align: right; font-variant-numeric: tabular-nums; }
.arena td.m span { display: block; font-weight: 600; } .arena td.m em { color: var(--ink-3); font-style: normal; font-size: 12.5px; }
.arena .row { display: grid; grid-template-columns: 54px 1fr 40px; gap: 8px; align-items: center; color: var(--ink-2); font-size: 12.5px; }
.arena .row .track { height: 8px; border-radius: 4px; background: var(--panel-2); overflow: hidden; }
.arena .row .track i { display: block; height: 100%; }
.arena .row b { text-align: right; color: var(--ink); font-variant-numeric: tabular-nums; }
.arena .fp-h2 { font-family: var(--display); font-weight: 600; font-size: 24px; padding: 18px 28px 0; }
.arena .grid th, .arena .grid td { padding: 7px 8px; text-align: center; border-bottom: 1px solid var(--rule); }
.arena .grid tbody th { text-align: left; font-weight: 500; }
.arena .grid th.task { color: var(--ink-3); font-weight: 400; font-size: 12px; writing-mode: vertical-rl; transform: rotate(180deg); height: 96px; }
.arena .dot { display: inline-block; width: 13px; height: 13px; border-radius: 50%; }
.arena .legend { display: flex; flex-wrap: wrap; gap: 8px 22px; padding: 8px 28px; color: var(--ink-3); font-size: 12.5px; }
.arena .legend i { display: inline-block; width: 12px; height: 12px; border-radius: 50%; vertical-align: -1px; margin-right: 6px; }
.arena .legend i.ring { background: transparent; box-shadow: 0 0 0 2px var(--safe); }
@media (max-width: 720px) { .arena table { width: calc(100% - 24px); margin: 12px; overflow-x: auto; display: block; } }
"""
    return ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
            "<link rel=\"icon\" href=\"data:,\">"
            f"<title>{_e(title)}</title><style>{css}</style></head>"
            f"<body style=\"margin:0;background:var(--ground, #111816)\"><div class=\"arena fp-root\">{body}</div></body></html>")


def save_arena(result: Dict[str, Any], path: str = "forkproof_arena.html", title: str = "FORKPROOF arena") -> str:
    Path(path).write_text(arena_html(result, title=title))
    return path
