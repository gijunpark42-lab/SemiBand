"""2026-11-18 fixes: the universe refresh survives an exchange code the SDK does not know, and a failed refresh is no longer
silent; a Claude stage whose calls cannot succeed (an expired login, a spent limit) stops calling and says why; a spent limit
that resets before the stage deadline is waited for; a day without a session ends the cycle before the agents; a guardian call
that failed leaves its headlines unseen; the graph snapshot keeps every file the agents read; llm_guidance reads the map's
current metrics file. No network.

    set ALPACA_API_KEY=x && set ALPACA_SECRET_KEY=x && python -m unittest -v test_outage_guards
"""
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import broker
import config
import cycle
import guardian
import snapshots
import universe
from agents import llm, supply_chain
from agents.base import Signal


class _Reply(io.BytesIO):
    """What urlopen returns: a context manager over one chat completion."""
    def __init__(self, obj):
        super().__init__(json.dumps({"choices": [{"message": {"content": json.dumps(obj)}}]}).encode())

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class UniverseRefresh(unittest.TestCase):
    def test_an_exchange_the_sdk_does_not_know_does_not_fail_the_list(self):
        rows = [{"symbol": "NVDA", "exchange": "NASDAQ", "tradable": True, "fractionable": True},
                {"symbol": "TXN", "exchange": "TXSE", "tradable": True, "fractionable": True},     # not in the SDK's AssetExchange
                {"symbol": "HQ", "exchange": "NYSE", "tradable": True, "fractionable": False}]
        asked = []
        client = SimpleNamespace(get=lambda path, params: (asked.append((path, params)) or rows))
        with patch.object(broker, "_client", client):
            self.assertEqual(broker.tradable(["NVDA", "TXN", "HQ", "ZZZ"]), ["NVDA", "TXN"])
        self.assertEqual(asked[0][0], "/assets")
        self.assertEqual({k: str(getattr(v, "value", v)) for k, v in asked[0][1].items()}, {"status": "active", "asset_class": "us_equity"})

    def test_a_failed_refresh_uses_the_old_cache_and_says_so(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            cache = Path(tmp) / "universe.json"
            cache.write_text(json.dumps({"date": "2026-10-19", "tickers": {"NVDA": "NVIDIA"}}), encoding="utf-8")
            with patch.object(universe, "CACHE", cache), self.assertLogs(universe.log, level="WARNING"), \
                    patch.object(universe, "refresh", side_effect=ValueError("23 validation errors for\n list[Asset]")):
                self.assertEqual(universe.load(), {"NVDA": "NVIDIA"})
            self.assertIn("23 validation errors for list[Asset]", universe.STALE)
            self.assertIn("using the cache of 2026-10-19", universe.STALE)
            cache.write_text(json.dumps({"date": date.today().isoformat(), "tickers": {"NVDA": "NVIDIA"}}), encoding="utf-8")
            with patch.object(universe, "CACHE", cache):
                universe.load()
            self.assertIsNone(universe.STALE)                                       # today's cache: nothing to report


class _CleanStage(unittest.TestCase):
    def setUp(self):
        self._saved = (llm.DEADLINE, llm.STAGE_DOWN, llm.STAGE_REFUSED, llm.FAST_FAILS, llm.NET_RETRY_AT)
        llm.DEADLINE, llm.STAGE_DOWN, llm.STAGE_REFUSED, llm.FAST_FAILS, llm.NET_RETRY_AT = None, None, 0, 0, None

    def tearDown(self):
        llm.DEADLINE, llm.STAGE_DOWN, llm.STAGE_REFUSED, llm.FAST_FAILS, llm.NET_RETRY_AT = self._saved


class StageDown(_CleanStage):
    def test_a_dozen_fast_failures_in_a_row_stop_the_stage(self):
        calls = []

        def dead(req, timeout=None):                                               # what the local server sends for a dead login
            calls.append(req)
            body = io.BytesIO(json.dumps({"error": {"message": "claude exited 1: Invalid API key · Please run /login"}}).encode())
            raise urllib.error.HTTPError("http://x", 500, "Internal Server Error", {}, body)

        with patch.object(llm.urllib.request, "urlopen", dead), self.assertLogs(llm.log, level="ERROR"):
            for _ in range(llm.DOWN_AFTER):
                with self.assertRaises(urllib.error.HTTPError):
                    llm.ask_json("s", "u")
            self.assertIn("Please run /login", llm.STAGE_DOWN)
            with self.assertRaises(llm.StageDown):
                llm.ask_json("s", "u")
        self.assertEqual((len(calls), llm.STAGE_REFUSED), (llm.DOWN_AFTER, 1))    # the thirteenth call never left
        self.assertTrue(issubclass(llm.StageDown, llm.StageDeadline))             # so the agents treat it as a deadline skip

    def test_a_slow_failure_or_a_success_starts_the_count_again(self):
        exc = TimeoutError("timed out")
        for _ in range(llm.DOWN_AFTER - 1):
            llm._failed(4.0, exc)
        llm._failed(480.0, exc)                                                    # a timeout: Claude was reached
        for _ in range(llm.DOWN_AFTER - 1):
            llm._failed(4.0, exc)
        self.assertIsNone(llm.STAGE_DOWN)
        with patch.object(llm.urllib.request, "urlopen", lambda req, timeout=None: _Reply({"direction": 1})):
            self.assertEqual(llm.ask_json("s", "u"), {"direction": 1})
        self.assertEqual(llm.FAST_FAILS, 0)

    def test_slow_network_failures_stop_the_stage_and_it_retries_once_later(self):
        def unreachable():                                                         # 12-18: the CLI retried ENOTFOUND ~150 s
            body = io.BytesIO(json.dumps({"error": {"message": "claude error: API Error: Can't reach the API server — "
                                                                "check your internet or DNS (ENOTFOUND)"}}).encode())
            return urllib.error.HTTPError("http://x", 500, "Internal Server Error", {}, body)

        with self.assertLogs(llm.log, level="ERROR"):
            for _ in range(llm.DOWN_AFTER):
                llm._failed(150.0, unreachable())
        self.assertIn("could not reach Claude (network)", llm.STAGE_DOWN)
        with self.assertRaises(llm.StageDown):
            llm.ask_json("s", "u")                                                 # refused while the retry wait runs
        llm.NET_RETRY_AT = 0                                                       # the wait is over
        with patch.object(llm.urllib.request, "urlopen", lambda req, timeout=None: _Reply({"direction": 1})):
            self.assertEqual(llm.ask_json("s", "u"), {"direction": 1})             # the network is back: calls flow again
        self.assertIsNone(llm.STAGE_DOWN)
        llm.STAGE_DOWN, llm.NET_RETRY_AT, llm.FAST_FAILS = "x", 0, 0
        llm._net_retry()
        with self.assertLogs(llm.log, level="ERROR"):
            llm._failed(150.0, unreachable())                                      # still down: one failure stops it again
        self.assertIn("could not reach Claude (network)", llm.STAGE_DOWN)

    def test_an_agent_goes_quiet_when_the_stage_is_down(self):
        from agents import llm_news
        llm.STAGE_DOWN = "the subscription's weekly limit is spent"
        item = [{"when": "2026-11-18", "title": "x", "publisher": "y"}]
        with patch.object(llm_news.market, "headlines", return_value=item), self.assertNoLogs(llm_news.log, level="WARNING"):
            self.assertIsNone(llm_news._one("NVDA", "NVIDIA"))


class Quota(unittest.TestCase):
    def _log(self, tmp, **row):
        path = Path(tmp) / "usage_log.jsonl"
        path.write_text('{"at": "2026-01-01 00:00:00", "week": 1.0}\n' + json.dumps(row) + "\n", encoding="utf-8")
        return path

    def test_the_last_row_is_read_and_an_old_or_missing_log_is_no_reading(self):
        now = datetime.now()
        with tempfile.TemporaryDirectory() as tmp:
            fresh = self._log(tmp, at=f"{now:%Y-%m-%d %H:%M:%S}", five_hour=None, five_hour_resets=None, week=100.0,
                              week_resets="2026-11-24 11:00")
            with patch.object(config, "USAGE_LOG", fresh):
                self.assertEqual(llm.quota(), {"week": 100.0, "week_resets": datetime(2026, 11, 24, 11, 0),
                                               "five_hour": None, "five_hour_resets": None})
            old = self._log(tmp, at=f"{now - timedelta(hours=2):%Y-%m-%d %H:%M:%S}", week=100.0, week_resets="2026-11-24 11:00")
            with patch.object(config, "USAGE_LOG", old):
                self.assertIsNone(llm.quota())                                      # the widget stopped: never blocks a stage
            with patch.object(config, "USAGE_LOG", Path(tmp) / "none.jsonl"):
                self.assertIsNone(llm.quota())


class QuotaGate(unittest.TestCase):
    def _gate(self, week=None, resets_in_min=None, minutes_to_deadline=150):
        reading = None if week is None else {"week": week, "week_resets": datetime.now() + timedelta(minutes=resets_in_min),
                                             "five_hour": None, "five_hour_resets": None}
        with patch.object(cycle.llm, "quota", return_value=reading), patch.object(cycle.time, "sleep") as sleep, \
                patch.object(config, "LLM_STAGE_MIN_MINUTES", 45), self.assertLogs(cycle.log, level="WARNING") as logs:
            cycle.log.warning("-")                                                 # assertLogs needs one record
            out = cycle.quota_gate(datetime.now(timezone.utc) + timedelta(minutes=minutes_to_deadline))
        return out, [c.args[0] for c in sleep.call_args_list], len(logs.records) - 1

    def test_no_reading_or_room_left_goes_ahead(self):
        self.assertEqual(self._gate(), (None, [], 0))
        self.assertEqual(self._gate(week=76.0, resets_in_min=60), (None, [], 0))

    def test_a_spent_week_that_resets_an_hour_into_the_stage_is_waited_for(self):
        out, slept, warned = self._gate(week=100.0, resets_in_min=60)             # Tuesday: reset 11:00 PT, cycle 10:00 PT
        self.assertIsNone(out)
        self.assertEqual((len(slept), warned), (1, 1))
        self.assertAlmostEqual(slept[0], 62 * 60, delta=5)                         # the reset plus two minutes

    def test_a_spent_week_that_resets_too_late_stops_the_stage_before_its_first_call(self):
        out, slept, _ = self._gate(week=100.0, resets_in_min=3 * 24 * 60)
        self.assertIn("weekly limit is spent (100%)", out)
        self.assertEqual(slept, [])
        out, slept, _ = self._gate(week=100.0, resets_in_min=120)                  # under 45 minutes of stage would be left
        self.assertIsNotNone(out)
        self.assertEqual(slept, [])

    def test_a_reading_from_before_the_reset_goes_ahead(self):
        self.assertEqual(self._gate(week=100.0, resets_in_min=-3), (None, [], 0))


class StageDownInTheCycle(_CleanStage):
    def test_news_is_left_out_and_the_reuse_agents_still_run_and_are_carried(self):
        ran, carried_for = [], {}

        def run_agent(name, universe, ctx):
            ran.append(name)
            if name.startswith("llm_"):                                            # only the name whose prompt did not change answers
                return [Signal(name, "AAA", 1.0, 0.5, 10, "reused from 2026-11-17 (same input): x")]
            return [Signal(name, t, 1.0, 0.5, 10, "fresh") for t in universe]

        def carried(agent, tickers, day, sessions):
            carried_for[agent] = list(tickers)
            return [Signal(agent, t, -1.0, 0.4, 20, "carried from 2026-11-17: x") for t in tickers]

        with patch.object(config, "AGENTS", ["technical", "llm_supply", "llm_news"]), patch.object(config, "SHADOW_AGENTS", ()), \
                patch.object(config, "EXEC_MODE", "close"), patch.object(config, "LLM_STAGE_DEADLINE_CLOSE", None), \
                patch.object(cycle, "_run_agent", run_agent), patch.object(cycle.ledger, "carried_signals", carried), \
                patch.object(cycle.learner, "predict", return_value=({"AAA": 0.1, "BBB": -0.1}, {})), \
                patch.object(cycle.llm, "ensure_server", return_value=True), \
                patch.object(cycle, "quota_gate", return_value="the subscription's weekly limit is spent"), \
                self.assertLogs(cycle.log, level="WARNING"):
            signals = cycle.run_agents({"AAA": "A", "BBB": "B"}, {"today": "2026-11-18"}, {}, {}, use_llm=True)
        self.assertEqual(ran, ["technical", "llm_supply"])                         # llm_news has nothing to reuse: not run
        self.assertEqual(carried_for, {"llm_supply": ["BBB"]})
        self.assertEqual(sorted((s.agent, s.ticker) for s in signals if s.agent == "llm_supply"), [("llm_supply", "AAA"), ("llm_supply", "BBB")])
        self.assertEqual(llm.STAGE_DOWN, "the subscription's weekly limit is spent")   # main() notes it on the dashboard, then clears it


class Holiday(unittest.TestCase):
    def test_a_day_without_a_session_ends_before_the_universe_and_the_agents(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, \
                patch.object(sys, "argv", ["cycle.py"]), patch.object(config, "DRY_RUN", False), patch.object(config, "EXEC_MODE", "close"), \
                patch.object(config, "STATE_DIR", Path(tmp)), patch.object(cycle, "LIQUIDATE_MARKER", Path(tmp) / "liquidate_pending"), \
                patch.object(cycle.logging, "basicConfig"), patch.object(cycle.logging, "FileHandler"), patch.object(cycle, "keep_running"), \
                patch.object(cycle.broker, "foreign_orders", return_value=[]), patch.object(cycle.snapshots, "take") as snap, \
                patch.object(cycle.broker, "session_close", return_value=None) as asked, \
                patch.object(cycle.universe_mod, "load", side_effect=AssertionError("the cycle went on")), \
                patch.object(cycle, "run_agents", side_effect=AssertionError("the agents ran")):
            self.assertEqual(cycle.main(), 0)
        snap.assert_called_once()                                                   # the day's graph copy is still taken
        asked.assert_called_once()


class GuardianFailedCall(unittest.TestCase):
    def test_headlines_claude_could_not_judge_stay_unseen_and_are_counted(self):
        published = []
        pos = SimpleNamespace(market_value="1000", unrealized_plpc="0.01", current_price="10")

        def ask(system, user, schema=None, effort=None):
            if "Holding: AAA" in user:
                raise urllib.error.HTTPError("http://x", 500, "Internal Server Error", {}, io.BytesIO(b"{}"))
            return {"material": False, "severity": 0.1, "action": "hold", "reason": "routine"}

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, patch.object(sys, "argv", ["guardian.py", "--dry-run"]), \
                patch.object(config, "STATE_DIR", Path(tmp)), patch.object(guardian, "SEEN", Path(tmp) / "seen.json"), \
                patch.object(guardian, "EXITS", Path(tmp) / "exits.json"), patch.object(guardian.logging, "basicConfig"), \
                patch.object(guardian.logging, "FileHandler"), patch.object(guardian.journal, "DASHBOARD_FILE", Path(tmp) / "dashboard.json"), \
                patch.object(guardian.journal, "publish_dashboard", published.append), \
                patch.object(guardian.universe_mod, "load", return_value={"AAA": "A Corp", "BBB": "B Corp"}), \
                patch.object(guardian.broker, "positions", return_value={"AAA": pos, "BBB": pos}), \
                patch.object(guardian.llm, "ensure_server", return_value=True), patch.object(guardian.llm, "ask_json", ask), \
                patch.object(guardian.market, "finnhub_news", side_effect=lambda t, days, limit: [{"title": f"{t} headline"}]), \
                patch.object(guardian.market, "web_news", return_value=[]), self.assertLogs(guardian.log, level="ERROR"):
            self.assertEqual(guardian.main(), 0)
            seen = json.loads((Path(tmp) / "seen.json").read_text(encoding="utf-8"))
        self.assertEqual(list(seen.values()), [["bbb headline"]])                 # AAA's comes back at the next check
        entry = published[0]["guardian"][-1]
        self.assertEqual((entry["holdings"], entry["checked"], entry["failed"]), (2, 1, 1))


class SnapshotFiles(unittest.TestCase):
    def test_the_two_metrics_files_and_the_capacity_flags_are_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, root = Path(tmp) / "earnings-ai", Path(tmp) / "snapshots"
            (src / "graph").mkdir(parents=True)
            (src / "quant").mkdir()
            (src / "graph" / "merged_graph.json").write_text("{}", encoding="utf-8")
            (src / "company_metrics.json").write_text('{"root": 1}', encoding="utf-8")
            (src / "graph" / "company_metrics.json").write_text('{"graph": 1}', encoding="utf-8")
            (src / "quant" / "signal_full_capacity.csv").write_text("company,flag\n", encoding="utf-8")
            with patch.object(config, "EARNINGS_AI_DIR", src), patch.object(snapshots, "ROOT", root):
                name = snapshots.take(date(2026, 11, 18))
                self.assertEqual(json.loads((root / name / "company_metrics.json").read_text()), {"root": 1})
                self.assertEqual(json.loads((root / name / "graph" / "company_metrics.json").read_text()), {"graph": 1})
                self.assertTrue((root / name / "quant" / "signal_full_capacity.csv").exists())
                self.assertEqual(set(snapshots.latest()[1]["hashes"]), {"merged_graph.json", "company_metrics.json",
                                                                        "graph/company_metrics.json", "signal_full_capacity.csv"})
                (src / "graph" / "company_metrics.json").write_text('{"graph": 2}', encoding="utf-8")
                self.assertEqual(snapshots.take(date(2026, 11, 19)), "2026-11-19")   # a change in the graph's own file is seen


class CuratedMetrics(unittest.TestCase):
    def test_the_graph_file_wins_and_the_root_file_fills_the_rest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "graph").mkdir()
            (root / "company_metrics.json").write_text(json.dumps(
                {"_schema": "x", "Micron": {"asof": "2026-06-24"}, "Old Co": {"asof": "2026-05-01"}}), encoding="utf-8")
            (root / "graph" / "company_metrics.json").write_text(json.dumps({"Micron": {"asof": "2026-10-21"}}), encoding="utf-8")
            supply_chain.curated_metrics.cache_clear()
            try:
                with patch.object(config, "EARNINGS_AI_DIR", root):
                    got = supply_chain.curated_metrics()
            finally:
                supply_chain.curated_metrics.cache_clear()                          # never leave the test's rows for another test
        self.assertEqual(got, {"Micron": {"asof": "2026-10-21"}, "Old Co": {"asof": "2026-05-01"}})


if __name__ == "__main__":
    unittest.main()
