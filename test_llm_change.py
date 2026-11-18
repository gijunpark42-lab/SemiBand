"""2026-11-12 llm_change (shadow): which calls it compares, when it asks, and that one call is asked once. No network, no Claude.

    set ALPACA_API_KEY=x && set ALPACA_SECRET_KEY=x && python -m unittest -v test_llm_change
"""
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import config
from agents import llm, llm_change


def row(label, signal, **more):
    return {"quarter": label, "signal": signal, "figure": "no specific figure", "chain": "x", **more}


NODE = {"id": "Acme", "quarterly_data": [
    row("Acme Q3 FY2026 (11-16-2026)", "Guidance for next quarter raised to $2.1B.", topics=["guidance"], figure="$2.1B"),
    row("Acme Q3 FY2026 (11-16-2026)", "Lead times are stretching.", slot="capacity"),
    row("Acme Q3 FY2026 (11-16-2026)", "Lead times are stretching.", slot="capacity"),                # the map repeats a statement
    row("Acme Q2 FY2026 (08-14-2026)", "Guidance for next quarter is $1.8B.", topics=["guidance"], figure="$1.8B"),
    row("Acme Q1 FY2026 (05-15-2026)", "Guidance for next quarter is $1.6B.", topics=["guidance"]),
    row("Globex Q3 FY2026 (11-17-2026)", "Acme is our second source.", topics=["supply"]),            # another company's call
    row("Acme 10-Q (11-17-2026)", "Inventory rose.", topics=["inventory"]),                           # not a call
]}
ANSWER = {"direction": 0.4, "confidence": 0.6, "horizon_days": 5, "reason": "guidance raised from $1.8B to $2.1B"}


class Calls(unittest.TestCase):
    def test_only_the_company_s_own_calls_newest_first_without_repeats(self):
        got = llm_change.calls("Acme", NODE)
        self.assertEqual([(c[1], c[2], len(c[3])) for c in got],
                         [("Q3 FY2026", date(2026, 11, 16), 2), ("Q2 FY2026", date(2026, 8, 14), 1), ("Q1 FY2026", date(2026, 5, 15), 1)])

    def test_the_prompt_sets_the_new_call_against_the_previous_quarter_and_carries_no_price(self):
        tag, user = llm_change.prompt("ACME", "Acme", NODE, date(2026, 11, 18))
        self.assertEqual(tag, "Q3 FY2026 (2026-11-16) vs Q2 FY2026")
        self.assertIn("The newest call, Acme Q3 FY2026 (11-16-2026) (2 statements):\n- (capacity) Lead times are stretching.\n"
                      "- (guidance) Guidance for next quarter raised to $2.1B. — figure: $2.1B", user)
        self.assertIn("The call before it, Acme Q2 FY2026 (08-14-2026) (1 statements):\n- (guidance) Guidance for next quarter is $1.8B.", user)
        for absent in ("Q1 FY2026", "Globex", "10-Q", "SOXX", "20d"):
            self.assertNotIn(absent, user)

    def test_no_prompt_for_an_old_call_a_single_call_or_a_missing_quarter(self):
        self.assertIsNone(llm_change.prompt("ACME", "Acme", NODE, date(2026, 11, 22)))                 # six days after the call
        self.assertIsNone(llm_change.prompt("ACME", "Acme", NODE, date(2026, 11, 15)))                 # the label is dated ahead
        one = {"quarterly_data": NODE["quarterly_data"][:3]}
        self.assertIsNone(llm_change.prompt("ACME", "Acme", one, date(2026, 11, 18)))
        gap = {"quarterly_data": NODE["quarterly_data"][:3] + [NODE["quarterly_data"][4]]}             # Q3 against Q1: 185 days
        with patch.object(llm_change, "PREVIOUS_MAX_DAYS", 120):
            self.assertIsNone(llm_change.prompt("ACME", "Acme", gap, date(2026, 11, 18)))


class Run(unittest.TestCase):
    def run_on(self, today, asked):
        def ask(system, user, *a, **k):
            asked.append(user)
            return dict(ANSWER)
        with patch.object(llm_change, "_load", lambda: ({"nodes": [NODE, {"id": "Quiet", "quarterly_data": []}]}, {}, {})), \
                patch.object(llm, "ensure_server", lambda *a, **k: True), patch.object(llm, "ask_json", ask):
            return llm_change.run({"ACME": "Acme", "QUIET": "Quiet", "GONE": "Not on the map"}, {"today": today})

    def test_off_before_its_start_then_one_call_asked_once_and_reused(self):
        asked = []
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "STATE_DIR", Path(tmp)), \
                patch.object(config, "LLM_CHANGE_FROM", "2026-11-18"), patch.object(config, "LLM_REUSE_AGENTS", ("llm_change",)):
            self.assertEqual(self.run_on("2026-11-17", asked), [])                                       # before the start: no call
            self.assertEqual(asked, [])
            first = self.run_on("2026-11-18", asked)
            self.assertEqual(len(asked), 1)
            self.assertEqual([(s.agent, s.ticker, s.direction, s.horizon) for s in first], [("llm_change", "ACME", 0.4, 5)])
            self.assertEqual(first[0].reason, "Q3 FY2026 (2026-11-16) vs Q2 FY2026: guidance raised from $1.8B to $2.1B")
            second = self.run_on("2026-11-19", asked)
            self.assertEqual(len(asked), 1)                                                              # the same two calls: not asked again
            self.assertEqual(second[0].reason, "Q3 FY2026 (2026-11-16) vs Q2 FY2026: reused from 2026-11-18: guidance raised from $1.8B to $2.1B")
            self.assertEqual(self.run_on("2026-11-23", asked), [])                                       # the call is no longer new
            with patch.object(config, "LLM_CHANGE_FROM", None):
                self.assertEqual(self.run_on("2026-11-19", asked), [])                                   # None = off

    def test_a_failed_call_gives_no_signal(self):
        def boom(*a, **k):
            raise RuntimeError("limit")
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "STATE_DIR", Path(tmp)), patch.object(config, "LLM_CHANGE_FROM", "2026-11-18"), \
                patch.object(llm_change, "_load", lambda: ({"nodes": [NODE]}, {}, {})), patch.object(llm, "ensure_server", lambda *a, **k: True), \
                patch.object(llm, "ask_json", boom), self.assertLogs("agents.llm_change", level="WARNING"):
            self.assertEqual(llm_change.run({"ACME": "Acme"}, {"today": "2026-11-18"}), [])

    def test_the_live_config_keeps_it_a_shadow(self):
        self.assertIn("llm_change", config.SHADOW_AGENTS)
        self.assertNotIn("llm_change", config.AGENTS)                     # never a vote
        self.assertNotIn("llm_change", config.CARRY_FORWARD_AGENTS)       # a view of a new call is not carried past its days
        self.assertIn("llm_change", config.LLM_REUSE_AGENTS)


if __name__ == "__main__":
    unittest.main()
