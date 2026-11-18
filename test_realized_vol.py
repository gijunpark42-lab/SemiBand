"""2026-11-12: the vol target's input with a stranded holding (an asset that stopped trading and that Alpaca's daily history
values at zero) added back.

    set ALPACA_API_KEY=x && set ALPACA_SECRET_KEY=x && python -m unittest -v test_realized_vol
"""
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import broker

NY = ZoneInfo("America/New_York")
DAYS = [datetime(2026, 9, 28, 21, tzinfo=NY) + timedelta(days=i) for i in range(30)]   # the history stamps a session in its evening
TRUE = [1_000_000.0 * (1 + 0.01 * (-1) ** i) ** (i % 3 + 1) for i in range(30)]          # the account with the holding counted


def vol(eq, days=20):
    r = [b / a - 1 for a, b in zip(eq[:-1], eq[1:])][-days:]
    m = sum(r) / len(r)
    return (sum((x - m) ** 2 for x in r) / len(r)) ** 0.5 * 252 ** 0.5


class Client:
    def __init__(self, equity, held=(), broken=False):
        self.equity, self.held, self.broken = equity, held, broken

    def get_portfolio_history(self, request):
        return SimpleNamespace(timestamp=[int(d.timestamp()) for d in DAYS], equity=self.equity)

    def get_all_positions(self):
        if self.broken:
            raise RuntimeError("no positions")
        return list(self.held)


class RealizedVol(unittest.TestCase):
    def setUp(self):
        self.since = DAYS[12].date().isoformat()
        self.reported = [v - (74_000.0 if i >= 12 else 0.0) for i, v in enumerate(TRUE)]   # the history drops $74k from day 12 on
        self.slp = SimpleNamespace(symbol="SLP", qty="4000", lastday_price="18.5")

    def test_a_stranded_holding_is_added_back_from_its_session(self):
        with patch.object(broker, "_client", Client(self.reported, [self.slp, SimpleNamespace(symbol="NVDA", qty="10", lastday_price="200")])), \
                patch.object(broker, "STRANDED", {"SLP": self.since}):
            got = broker.realized_vol(20)
        self.assertAlmostEqual(got, vol(TRUE), places=9)
        self.assertGreater(vol(self.reported), got * 1.05)                    # the number before: the drop day and the smaller base

    def test_nothing_stranded_leaves_the_history_alone(self):
        with patch.object(broker, "_client", Client(TRUE, [SimpleNamespace(symbol="NVDA", qty="10", lastday_price="200")])), \
                patch.object(broker, "STRANDED", {"SLP": self.since}):
            self.assertAlmostEqual(broker.realized_vol(20), vol(TRUE), places=12)

    def test_unreadable_positions_fall_back_to_the_history_as_reported(self):
        with patch.object(broker, "_client", Client(self.reported, broken=True)), patch.object(broker, "STRANDED", {"SLP": self.since}):
            self.assertAlmostEqual(broker.realized_vol(20), vol(self.reported), places=12)

    def test_too_few_days_is_none(self):
        with patch.object(broker, "_client", Client(TRUE)):
            self.assertIsNone(broker.realized_vol(40))


if __name__ == "__main__":
    unittest.main()
