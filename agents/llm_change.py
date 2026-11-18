"""LLM change agent (2026-11-12; a SHADOW agent: recorded and scored, never voting) — Claude reads a company's newest
earnings call next to the call before it, as the Nodus42 map holds their statements, and judges what CHANGED in the
company's own words. A name is asked only while its newest call is NEW_CALL_DAYS old or less, and once per call: the prompt
carries no price, so agents/llm_reuse.py returns the same answer on the following days.

Why this question (RESEARCH.md 2026-11-12):
- the live record to 2026-11-11: the scored Claude agents read levels ("is the story good"), their 10-day IC is negative,
  and they carried the AI story through October's fall;
- Cohen, Malloy & Nguyen (2020), "Lazy Prices": a change in a company's own wording from one report to the next predicts
  its returns, and the market is slow to read it;
- Yu et al. (arXiv 2606.29734): a call's numbers are priced by the next open, its language peaks the next day.
So the question is the change, the horizon is five trading days, and the price is left out of the prompt.

It starts at config.LLM_CHANGE_FROM. The rule it is read by, and what a vote would take, are pre-registered in RESEARCH.md
2026-11-12 (the change agent).
"""
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import config
from agents import llm, llm_reuse
from agents.base import Signal
from agents.llm_guidance import _label_date
from agents.llm_nodus import FOOTER
from agents.supply_chain import _load

log = logging.getLogger(__name__)
NAME = "llm_change"
NEW_CALL_DAYS = 5          # calendar days after the call's date in which it counts as new (a Thursday call the map gets on Friday
                           # night is first seen on Monday)
PREVIOUS_MAX_DAYS = 200    # the call before it must be the previous quarter's: with a quarter missing on the map the comparison
                           # is another question
_CALL = re.compile(r"^(.+?) (Q[1-4] (?:FY)?\d{4}) \(\d{2}-\d{2}-\d{4}\)$")   # "<company> Q4 FY2026 (09-30-2026)": measured 2026-11-12,
                           # 265 of the 270 names have such a label of their own, 235 have two

SYSTEM = (
    "You compare a company's newest earnings call with the call before it and judge what CHANGED in the company's own "
    "words: guidance raised or cut, demand, backlog, pricing, capacity or margin language that got firmer or softer, a "
    "figure that moved, a caveat that appeared or was dropped. The reported numbers are priced within hours; a change in "
    "what management says is priced more slowly. Decide whether the stock is likely to beat the SOXX semiconductor index "
    "over the next five trading days on that change alone. The statements are extracts, not the full transcripts, so a "
    "topic absent from one call may only be absent from its extract: weigh most what both calls speak about. Name the two "
    "statements that drive the view. Use direction near 0 and low confidence when the two calls say the same thing or the "
    "comparison is thin."
)


def calls(nid, node):
    """The company's own earnings calls on the map, newest first: [(label, period, call date, statements)]."""
    by, seen = {}, set()
    for q in node.get("quarterly_data") or []:
        m = _CALL.match(q.get("quarter") or "")
        key = (q.get("quarter"), (q.get("signal") or "")[:80])
        if m and m.group(1) == nid and key not in seen:      # another company's call on this node is not its own
            seen.add(key)
            by.setdefault(q["quarter"], []).append(q)
    out = [(label, _CALL.match(label).group(2), _label_date(label), rows) for label, rows in by.items()]
    return sorted((c for c in out if c[2]), key=lambda c: c[2], reverse=True)


def _lines(rows):
    out = []
    for q in rows:
        tag = q.get("slot") or ", ".join(q.get("topics") or [])
        fig = q.get("figure")
        out.append((tag, f"- {f'({tag}) ' if tag else ''}{q.get('signal') or ''}"
                    + (f" — figure: {fig}" if fig and str(fig) not in ("no specific figure", "not stated") else "")))
    return "\n".join(line for _, line in sorted(out, key=lambda x: x[0]))   # by topic, so the two calls line up


def prompt(ticker, nid, node, today):
    """(the comparison's tag, the user prompt) for a name whose newest call is new and has the previous quarter's call to stand
    against; None otherwise."""
    cs = calls(nid, node)
    if len(cs) < 2:
        return None
    (new_label, new_period, new_day, new_rows), (old_label, old_period, old_day, old_rows) = cs[0], cs[1]
    if not 0 <= (today - new_day).days <= NEW_CALL_DAYS or (new_day - old_day).days > PREVIOUS_MAX_DAYS:
        return None
    return (f"{new_period} ({new_day.isoformat()}) vs {old_period}",
            f"Ticker: {ticker} ({nid})\n\nThe newest call, {new_label} ({len(new_rows)} statements):\n{_lines(new_rows)}\n\n"
            f"The call before it, {old_label} ({len(old_rows)} statements):\n{_lines(old_rows)}\n\n{FOOTER}")


def _one(ticker, tag, user, reuse=None):
    try:
        o, since = reuse.ask(ticker, SYSTEM, user, "") if reuse else (llm.ask_json(SYSTEM, user), None)
    except llm.StageDeadline:
        return None
    except Exception as exc:
        log.warning("%s %s: %s", NAME, ticker, exc)
        return None
    reason = f"{tag}: " + (f"reused from {since}: " if since else "") + str(o["reason"])   # the tag names the call for the read
    return Signal(NAME, ticker, o["direction"], o["confidence"], int(o["horizon_days"]), reason[:200]).clipped()


def run(universe: dict, ctx: dict) -> list[Signal]:
    today = ctx.get("today") or date.today().isoformat()
    if not config.LLM_CHANGE_FROM or today < config.LLM_CHANGE_FROM:
        return []
    graph, _, _ = _load()
    by_id = {n["id"]: n for n in graph["nodes"]}
    jobs = [(t, *p) for t, c in universe.items() if c in by_id for p in [prompt(t, c, by_id[c], date.fromisoformat(today))] if p]
    if not jobs or not llm.ensure_server():
        return []
    reuse = llm_reuse.Session(NAME, today) if NAME in config.LLM_REUSE_AGENTS else None
    with ThreadPoolExecutor(max_workers=config.LLM_WORKERS) as pool:
        results = list(pool.map(lambda j: _one(*j, reuse), jobs))
    if reuse:
        reuse.save()
        log.info("%s: %d names with a new call, %d answers reused (same input), %d asked", NAME, len(jobs), reuse.reused, len(reuse.updates))
    return [s for s in results if s]
