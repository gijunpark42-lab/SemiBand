"""Trading universe = US-listed companies in the earnings-ai supply-chain graph
that Alpaca can trade fractionally. Cached to state/universe.json (one refresh
per day) so a cycle still starts if OneDrive has not synced earnings-ai.

    python universe.py     force a refresh and print the list
"""
import json
import logging
from datetime import date

import broker
import config

log = logging.getLogger("universe")
CACHE = config.STATE_DIR / "universe.json"
STALE = None      # set by load() when today's refresh failed and an earlier day's cache was used; the cycle puts it on the
                  # dashboard (2026-11-18: the fallback was silent and hid a month of failed refreshes)
# User 2026-10-30: the earnings-ai map grows past the AI supply chain (banks, software), Trading stays on today's names.
# A graph node outside this list never enters; the tradable / market-cap / exclusion filters still apply inside it.
FROZEN = config.ROOT / "universe_frozen.json"


def _from_graph():
    graph = json.loads((config.EARNINGS_AI_DIR / "graph" / "merged_graph.json").read_text(encoding="utf-8"))
    frozen = set(json.loads(FROZEN.read_text(encoding="utf-8")))
    tickers = {}
    for n in graph["nodes"]:
        t = (n.get("ticker") or "").strip().upper()
        if t in frozen and n.get("status") == "public" and n.get("exchange") in config.US_EXCHANGES:
            tickers[t] = n["id"]          # ticker -> graph node id (company name)
    return tickers


def _market_caps(tickers):
    """{ticker: market cap USD or None} from yfinance (one light request per name)."""
    import yfinance as yf
    caps = {}
    for t in tickers:
        try:
            caps[t] = yf.Ticker(t).fast_info.market_cap
        except Exception:  # missing / delisted / network hiccup -> unknown
            caps[t] = None
    return caps


def _allowed(mapping):
    return {t: c for t, c in mapping.items() if t not in config.EXCLUDED_TICKERS}


def refresh():
    config.STATE_DIR.mkdir(exist_ok=True)
    mapping = _allowed(_from_graph())
    ok = set(broker.tradable(list(mapping)))
    not_tradable = sorted(set(mapping) - ok)
    mapping = {t: c for t, c in mapping.items() if t in ok}
    caps = _market_caps(list(mapping))
    too_big = sorted(t for t, cap in caps.items() if config.MAX_MARKET_CAP and cap and cap > config.MAX_MARKET_CAP)
    mapping = {t: c for t, c in mapping.items() if t not in too_big}
    CACHE.write_text(json.dumps({
        "date": date.today().isoformat(),
        "max_market_cap": config.MAX_MARKET_CAP,
        "tickers": mapping,
        "market_caps": caps,
        "too_big": too_big,
        "not_tradable": not_tradable,
        "cap_unknown": sorted(t for t in mapping if caps.get(t) is None),
        "excluded": sorted(config.EXCLUDED_TICKERS),
    }, indent=2), encoding="utf-8")
    return mapping


def load():
    """{ticker: company_name}; refreshed once per calendar day; config.EXCLUDED_TICKERS never in it (a cache written before
    an exclusion is filtered too)."""
    global STALE
    STALE = None
    if CACHE.exists():
        data = json.loads(CACHE.read_text(encoding="utf-8"))
        if data.get("date") == date.today().isoformat():
            return _allowed(data["tickers"])
    try:
        return refresh()
    except (OSError, ValueError) as exc:
        if CACHE.exists():
            data = json.loads(CACHE.read_text(encoding="utf-8"))
            STALE = (f"universe refresh failed ({type(exc).__name__}: {' '.join(str(exc).split())[:120]}): "
                     f"using the cache of {data.get('date')}")
            log.warning(STALE)
            return _allowed(data["tickers"])
        raise RuntimeError(f"cannot build the universe: {exc}") from exc


if __name__ == "__main__":
    m = refresh()
    info = json.loads(CACHE.read_text(encoding="utf-8"))
    print(len(m), "in universe:", " ".join(sorted(m)))
    print("too big (> $%.0fB):" % ((config.MAX_MARKET_CAP or 0) / 1e9), " ".join(info["too_big"]) or "(no cap)")
    print("not tradable:", info["not_tradable"], "| cap unknown:", info["cap_unknown"])
