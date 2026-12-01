"""Vertical spread replay.

The dangerous mistakes here are all arithmetic: picking the far strike on the
wrong side, dividing a credit spread's result by the credit instead of the
capital at risk, or letting a stale leg produce an impossible spread price.
Each of those produces a plausible table with a wrong conclusion.
"""
import datetime as dt

import pytest

from trading_bot.engine.research import spreads as sp
from trading_bot.external.score import Quote
from trading_bot.external.sweep import Rule

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
T0 = dt.datetime(2026, 11, 20, 10, 0, tzinfo=IST)


def q(minute, ltp, bid, ask):
    return Quote(ts=T0 + dt.timedelta(minutes=minute), ltp=ltp, bid=bid, ask=ask)


class TestSynthesise:
    def test_it_builds_the_two_sided_spread_price(self):
        near = {T0: Quote(ts=T0, ltp=100.0, bid=99.0, ask=101.0)}
        far = {T0: Quote(ts=T0, ltp=40.0, bid=39.0, ask=41.0)}
        got = sp.synthesise(near, far, width=200.0)
        assert len(got) == 1
        # pay ask(near) - bid(far) to open, receive bid(near) - ask(far)
        assert got[0].ask == pytest.approx(62.0)
        assert got[0].bid == pytest.approx(58.0)
        assert got[0].ltp == pytest.approx(60.0)

    def test_a_timestamp_present_in_only_one_leg_is_dropped(self):
        """A spread cannot be priced from one leg, and carrying the last known
        value of the other would fabricate a mark."""
        t1 = T0 + dt.timedelta(minutes=5)
        near = {T0: Quote(T0, 100.0, 99.0, 101.0), t1: Quote(t1, 90.0, 89.0, 91.0)}
        far = {T0: Quote(T0, 40.0, 39.0, 41.0)}
        assert [x.ts for x in sp.synthesise(near, far, 200.0)] == [T0]

    @pytest.mark.parametrize("n_bid,n_ask,f_bid,f_ask,why", [
        (99.0, 101.0, 102.0, 104.0, "negative spread from a stale near leg"),
        (99.0, 101.0, 1.0, 2.0, "spread wider than the strike gap"),
    ])
    def test_impossible_spreads_are_dropped(self, n_bid, n_ask, f_bid, f_ask, why):
        """Keeping these would invent free money or an untakeable loss."""
        near = {T0: Quote(T0, (n_bid + n_ask) / 2, n_bid, n_ask)}
        far = {T0: Quote(T0, (f_bid + f_ask) / 2, f_bid, f_ask)}
        assert sp.synthesise(near, far, width=50.0) == [], why


class FakeConn:
    def __init__(self, legs, spot=25000.0, expiry=dt.date(2026, 11, 27),
                 near=25000.0, strikes=None):
        self.legs, self.spot, self.expiry, self.near = legs, spot, expiry, near
        self.strikes = strikes if strikes is not None else [24900.0, 24950.0, 25000.0,
                                                            25050.0, 25100.0, 25150.0]
        self.asked = []

    def execute(self, sql, params=()):
        if "MIN(expiry)" in sql:
            return FakeResult([{"ts": T0, "spot": self.spot, "expiry": self.expiry}])
        if "abs(strike -" in sql:
            return FakeResult([{"strike": self.near}])
        if "SELECT DISTINCT strike" in sql:
            return FakeResult([{"strike": s} for s in self.strikes])
        if "SELECT ts, ltp, bid, ask" in sql:
            strike = params[1]
            self.asked.append(strike)
            series = self.legs.get(strike, [])
            return FakeResult([{"ts": x.ts, "ltp": x.ltp, "bid": x.bid, "ask": x.ask}
                               for x in series])
        return FakeResult([])


class FakeResult:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class FakeDB:
    def __init__(self, **kw):
        self.conn = FakeConn(**kw)


def row(direction="up"):
    return {"signal_id": "s1", "ts": T0, "stage": "RANKING", "status": "rejected",
            "underlying": "NIFTY", "direction": direction}


FLAT_LEGS = {
    25000.0: [q(0, 100.0, 99.0, 101.0), q(30, 100.0, 99.0, 101.0)],
    25100.0: [q(0, 40.0, 39.0, 41.0), q(30, 40.0, 39.0, 41.0)],
    24900.0: [q(0, 40.0, 39.0, 41.0), q(30, 40.0, 39.0, 41.0)],
}


class TestStrikeStep:
    def test_it_reads_the_step_from_the_chain(self):
        """Hardcoding 50 for NIFTY and 100 for SENSEX would quietly build a
        one-step spread on one index and a two-step on another."""
        assert sp.strike_step(FakeDB(legs={}), "NIFTY", dt.date(2026, 11, 27), T0) == 50.0

    def test_too_few_strikes_is_unknown_not_a_guess(self):
        db = FakeDB(legs={}, strikes=[25000.0, 25050.0])
        assert sp.strike_step(db, "NIFTY", dt.date(2026, 11, 27), T0) is None


class TestFarStrikeSide:
    def test_a_call_spread_sells_a_HIGHER_strike(self):
        """Selling the lower strike would build the opposite position and
        invert the whole measurement."""
        db = FakeDB(legs=FLAT_LEGS)
        out = sp.replay_spread(db, row("up"), "debit", width_steps=2)
        assert out.near == 25000.0 and out.far == 25100.0

    def test_a_put_spread_sells_a_LOWER_strike(self):
        db = FakeDB(legs=FLAT_LEGS)
        out = sp.replay_spread(db, row("down"), "debit", width_steps=2)
        assert out.near == 25000.0 and out.far == 24900.0


class TestCapitalAtRisk:
    def test_a_debit_spread_risks_what_it_paid(self):
        out = sp.replay_spread(FakeDB(legs=FLAT_LEGS), row(), "debit", 2)
        assert out.entry == pytest.approx(62.0)      # 101 - 39
        assert out.capital_at_risk == pytest.approx(62.0)

    def test_a_credit_spread_risks_the_width_minus_the_credit(self):
        """Dividing by the credit received is what flattered the naked short
        earlier. The loss is bounded by the width, and that is the capital."""
        out = sp.replay_spread(FakeDB(legs=FLAT_LEGS), row(), "credit", 2)
        assert out.entry == pytest.approx(58.0)      # 99 - 41
        assert out.capital_at_risk == pytest.approx(100.0 - 58.0)

    def test_a_credit_wider_than_the_spread_width_is_refused(self):
        """Nothing can risk a negative amount; such a quote is bad data."""
        legs = {
            25000.0: [q(0, 100.0, 99.0, 101.0), q(30, 100.0, 99.0, 101.0)],
            25100.0: [q(0, 2.0, 1.0, 3.0), q(30, 2.0, 1.0, 3.0)],
        }
        out = sp.replay_spread(FakeDB(legs=legs), row(), "credit", 2)
        assert out.net_pct is None


class TestCostsAndDirection:
    def test_a_flat_debit_spread_loses_the_doubled_round_trip(self):
        """Two legs cross the book, so the cost is twice the single-option
        round trip. A spread that does nothing must show that."""
        out = sp.replay_spread(FakeDB(legs=FLAT_LEGS), row(), "debit", 2, rule=Rule())
        # open at 62 (ask), close at 58 (bid): -6.45% gross, less 4% costs
        assert out.net_pct == pytest.approx(-10.45, abs=0.1)

    def test_a_credit_spread_gains_when_the_spread_narrows(self):
        legs = {
            25000.0: [q(0, 100.0, 99.0, 101.0), q(30, 20.0, 19.0, 21.0)],
            25100.0: [q(0, 40.0, 39.0, 41.0), q(30, 5.0, 4.0, 6.0)],
        }
        out = sp.replay_spread(FakeDB(legs=legs), row(), "credit", 2, rule=Rule())
        assert out.net_pct > 0
        assert out.exit_reason == "eod"

    def test_no_usable_quotes_is_recorded_not_scored(self):
        out = sp.replay_spread(FakeDB(legs={}), row(), "debit", 2)
        assert out.net_pct is None and out.note == "no_usable_spread_quotes"


class TestSummaryAndSplit:
    def _o(self, net, minute=0):
        return sp.SpreadOutcome(signal_id="s", ts=T0 + dt.timedelta(minutes=minute),
                                stage="RANKING", underlying="NIFTY", direction="up",
                                structure="debit", width_steps=2, net_pct=net,
                                capital_at_risk=60.0)

    def test_unscored_outcomes_are_counted_separately(self):
        bad = sp.SpreadOutcome(signal_id="x", ts=T0, stage="RANKING", underlying="NIFTY",
                               direction="up", structure="debit", width_steps=2,
                               note="no_usable_spread_quotes")
        got = sp.summarise([self._o(10.0), bad])
        assert got["n"] == 1 and got["unscored"] == {"no_usable_spread_quotes": 1}

    def test_a_sign_flip_between_halves_is_called_out(self):
        outs = [self._o(20.0, i) for i in range(30)] + [self._o(-20.0, 30 + i) for i in range(30)]
        assert "DOES NOT HOLD" in sp.split_halves(outs)["verdict"]

    def test_too_few_to_split_says_so(self):
        assert sp.split_halves([self._o(1.0, i) for i in range(10)])["verdict"] == "too few to split"
