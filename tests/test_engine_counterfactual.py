"""Counterfactual replay of rejected signals.

The module's only job is to answer whether a gate's rejections did worse than
its approvals. These tests pin the parts that would make that answer wrong:
the direction-to-option mapping, the refusal to score what it cannot see, and
that a missing outcome is never silently counted as a flat one.
"""
import datetime as dt

import pytest

from trading_bot.engine.research import counterfactual as cf
from trading_bot.external.sweep import Rule

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
T0 = dt.datetime(2026, 11, 20, 10, 0, tzinfo=IST)


class FakeConn:
    """Returns canned rows per query shape, like the real journal would."""

    def __init__(self, spot=25000.0, expiry=dt.date(2026, 11, 27),
                 strike=25000.0, series=None):
        self.spot, self.expiry, self.strike = spot, expiry, strike
        self.series = series if series is not None else [
            (0, 100.0, 99.0, 101.0), (30, 80.0, 79.0, 81.0), (60, 60.0, 59.0, 61.0)]

    def execute(self, sql, params=()):
        self.last = sql
        if "MIN(expiry)" in sql:
            rows = [] if self.spot is None else [
                {"ts": T0, "spot": self.spot, "expiry": self.expiry}]
        elif "abs(strike -" in sql:
            rows = [] if self.strike is None else [{"strike": self.strike}]
        elif "SELECT ts, ltp, bid, ask" in sql:
            rows = [{"ts": T0 + dt.timedelta(minutes=m), "ltp": l, "bid": b, "ask": a}
                    for m, l, b, a in self.series]
        else:
            rows = []
        return FakeResult(rows)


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


def row(direction="up", stage="STRATEGY_ROUTING", status="rejected"):
    return {"signal_id": "s1", "ts": T0, "stage": stage, "status": status,
            "underlying": "NIFTY", "direction": direction}


class TestDirectionMapping:
    def test_up_buys_a_call_and_down_buys_a_put(self):
        """Getting this backwards would invert every single measurement and
        still produce a plausible-looking table."""
        assert cf.replay_signal(FakeDB(), row("up")).option_type == "CE"
        assert cf.replay_signal(FakeDB(), row("down")).option_type == "PE"

    def test_a_non_directional_signal_is_not_scored(self):
        out = cf.replay_signal(FakeDB(), row("sideways"))
        assert out.net_pct is None and out.note == "direction_not_directional"


class TestItRefusesToGuess:
    def test_no_chain_at_the_signal_is_recorded_not_scored(self):
        out = cf.replay_signal(FakeDB(spot=None), row())
        assert out.net_pct is None and out.note == "no_chain_at_signal"

    def test_no_strike_is_recorded_not_scored(self):
        out = cf.replay_signal(FakeDB(strike=None), row())
        assert out.net_pct is None and out.note == "no_strike"

    def test_no_quotes_is_recorded_not_scored(self):
        out = cf.replay_signal(FakeDB(series=[]), row())
        assert out.net_pct is None and out.note == "no_quotes"
        assert out.samples == 0


class TestTheReplay:
    def test_it_enters_at_the_ask_and_exits_at_the_bid(self):
        """Entering at the mid or the ltp would hand the engine a better fill
        than anyone could get, which is the whole thing being tested."""
        out = cf.replay_signal(FakeDB(), row(), rule=Rule())
        assert out.entry == 101.0
        assert out.exit_px == 59.0
        assert out.net_pct < 0

    def test_a_stop_is_honoured(self):
        out = cf.replay_signal(FakeDB(), row(), rule=Rule(stop_pct=10))
        assert out.exit_reason == "stop"

    def test_costs_are_included(self):
        """A flat round trip must come out negative, not zero."""
        flat = FakeDB(series=[(0, 100.0, 100.0, 100.0), (30, 100.0, 100.0, 100.0)])
        out = cf.replay_signal(flat, row(), rule=Rule())
        assert out.net_pct == pytest.approx(-2.0)


class TestByStage:
    def _out(self, stage, net):
        return cf.SignalOutcome(signal_id="s", ts=T0, stage=stage, status="rejected",
                                underlying="NIFTY", direction="up", net_pct=net)

    def test_it_groups_and_ranks_by_volume(self):
        got = cf.by_stage([self._out("A", -10.0), self._out("A", 5.0), self._out("B", 1.0)])
        assert list(got["by_stage"]) == ["A", "B"]
        assert got["by_stage"]["A"]["n"] == 2
        assert got["scored"] == 3

    def test_an_unscored_signal_is_counted_separately_not_as_zero(self):
        """Counting a signal with no chain data as a 0% trade would drag every
        mean towards zero and make a bad gate look harmless."""
        unscored = cf.SignalOutcome(signal_id="x", ts=T0, stage="A", status="rejected",
                                    underlying="NIFTY", direction="up", note="no_quotes")
        got = cf.by_stage([self._out("A", -50.0), unscored])
        assert got["scored"] == 1
        assert got["unscored"] == {"no_quotes": 1}
        assert got["by_stage"]["A"]["mean_net_pct"] == -50.0

    def test_no_scored_signals_is_not_a_crash(self):
        got = cf.by_stage([])
        assert got["scored"] == 0 and got["all_signals"] is None


class TestSessionPhase:
    """Bucketing by raw hour would split 09:15-10:00, which trades nothing like
    the rest of the day."""

    @pytest.mark.parametrize("hh,mm,want", [
        (9, 0, "PRE"), (9, 15, "OPEN"), (9, 59, "OPEN"), (10, 0, "MORNING"),
        (11, 29, "MORNING"), (11, 30, "MIDDAY"), (12, 59, "MIDDAY"),
        (13, 0, "EARLY_AFTERNOON"), (14, 0, "AFTERNOON"), (15, 0, "CLOSE"),
        (15, 29, "CLOSE"), (15, 30, "POST"),
    ])
    def test_phases(self, hh, mm, want):
        assert cf.session_phase(dt.datetime(2026, 11, 20, hh, mm, tzinfo=IST)) == want

    def test_a_utc_timestamp_is_converted_not_bucketed_raw(self):
        """The journal stores timestamptz; reading one as UTC would move every
        signal into the wrong phase."""
        utc = dt.datetime(2026, 11, 20, 4, 30, tzinfo=dt.timezone.utc)  # 10:00 IST
        assert cf.session_phase(utc) == "MORNING"


class TestByDimension:
    def _out(self, net, regime="TREND", underlying="NIFTY", hh=10, direction="up"):
        return cf.SignalOutcome(signal_id="s", ts=dt.datetime(2026, 11, 20, hh, 0, tzinfo=IST),
                                stage="RANKING", status="rejected", underlying=underlying,
                                direction=direction, regime=regime, net_pct=net)

    def test_small_buckets_are_held_out_of_the_headline(self):
        """A 3-sample bucket with a 100% win rate is not a finding, and letting
        it set the spread would manufacture one."""
        outs = [self._out(5.0, regime="TREND") for _ in range(30)]
        outs += [self._out(99.0, regime="RARE") for _ in range(3)]
        got = cf.by_dimension(outs)
        regime = got["dimensions"]["regime"]
        assert "TREND" in regime["buckets"] and "RARE" not in regime["buckets"]
        assert regime["too_small_to_read"] == {"RARE": 3}

    def test_the_spread_is_none_when_only_one_bucket_is_readable(self):
        outs = [self._out(5.0) for _ in range(30)]
        assert got_spread(outs, "regime") is None

    def test_it_reports_the_win_rate_spread(self):
        outs = [self._out(5.0, regime="TREND") for _ in range(30)]
        outs += [self._out(-5.0, regime="RANGE") for _ in range(30)]
        assert got_spread(outs, "regime") == 100.0

    def test_nothing_scored_is_not_a_crash(self):
        assert "error" in cf.by_dimension([])


def got_spread(outs, dim):
    return cf.by_dimension(outs)["dimensions"][dim]["win_rate_spread_pp"]


class TestSplitCheck:
    def _series(self, nets, regime="TREND"):
        base = dt.datetime(2026, 10, 1, 10, 0, tzinfo=IST)
        return [cf.SignalOutcome(signal_id=str(i), ts=base + dt.timedelta(days=i),
                                 stage="RANKING", status="rejected", underlying="NIFTY",
                                 direction="up", regime=regime, net_pct=n)
                for i, n in enumerate(nets)]

    def test_a_bucket_that_is_one_good_period_is_called_out(self):
        """The whole point: a bucket chosen because it looks best is exactly
        the one that needs this test."""
        outs = self._series([20.0] * 25 + [-20.0] * 25)
        got = cf.split_check(outs, "regime", "TREND")
        assert "DOES NOT HOLD" in got["verdict"]

    def test_a_consistent_bucket_passes(self):
        outs = self._series([8.0, -3.0] * 25)
        got = cf.split_check(outs, "regime", "TREND")
        assert got["verdict"] == "consistent across both halves"

    def test_too_few_to_split_says_so_rather_than_guessing(self):
        got = cf.split_check(self._series([5.0] * 10), "regime", "TREND")
        assert got["verdict"] == "too few to split"
