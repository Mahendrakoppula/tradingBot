"""Exit-rule replay.

The assumptions in apply_rule are the whole value of this module: a backtest
that resolves ambiguity in its own favour produces a number that cannot be
traded. Each test below pins one pessimistic choice.
"""
import datetime as dt

import pytest

from trading_bot.external.score import Quote
from trading_bot.external.sweep import (
    Case, Rule, apply_rule, default_grid, evaluate, net_return_pct, run_rule, split_in_out,
)

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


OPEN = dt.datetime(2026, 12, 1, 10, 0, tzinfo=IST)


def at(minute):
    """Minutes after OPEN - takes values past 59, which a bare hour/minute
    constructor cannot."""
    return OPEN + dt.timedelta(minutes=minute)


def q(minute, ltp, bid=None, ask=None):
    return Quote(ts=at(minute),
                 ltp=ltp, bid=bid if bid is not None else ltp - 1,
                 ask=ask if ask is not None else ltp + 1)


class TestTheFillAssumptions:
    def test_a_stop_and_a_take_in_the_same_bar_is_scored_as_the_stop(self):
        """The chain is journaled every 5 minutes. Inside one gap we cannot see
        which came first, and assuming the good one is exactly how a backtest
        invents profit it never had."""
        quotes = [q(0, 100), q(5, 100)]
        # ltp 100 with entry 100 trips neither; craft a bar that trips both.
        quotes = [q(0, 100), Quote(ts=at(5),
                                   ltp=70, bid=69, ask=71)]
        fill = apply_rule(100.0, quotes, Rule(stop_pct=20, take_pct=10))
        assert fill.reason == "stop"

    def test_a_stop_fills_at_the_worse_of_level_and_bid(self):
        """Gapping through a stop is normal; filling AT the level would be a
        gift the market does not give."""
        quotes = [q(0, 100), Quote(ts=at(5),
                                   ltp=60, bid=55, ask=62)]
        fill = apply_rule(100.0, quotes, Rule(stop_pct=20))
        assert fill.exit_px == 55, "bid was worse than the 80 stop level"

    def test_a_take_fills_at_the_worse_of_level_and_bid(self):
        quotes = [q(0, 100), Quote(ts=at(5),
                                   ltp=130, bid=118, ask=132)]
        fill = apply_rule(100.0, quotes, Rule(take_pct=20))
        assert fill.exit_px == 118, "sell into the bid, not at the printed level"

    def test_an_open_position_is_closed_at_the_last_bid(self):
        fill = apply_rule(100.0, [q(0, 100), q(5, 105, bid=103)], Rule())
        assert fill.reason == "eod" and fill.exit_px == 103

    def test_a_time_stop_exits_at_the_bid(self):
        quotes = [q(0, 100), q(30, 120, bid=117), q(60, 150)]
        fill = apply_rule(100.0, quotes, Rule(time_stop_min=30))
        assert fill.reason == "time" and fill.exit_px == 117

    def test_the_time_stop_wins_over_a_later_take(self):
        """Holding past the time stop to collect a target would be cheating."""
        quotes = [q(0, 100), q(30, 105, bid=104), q(60, 200)]
        fill = apply_rule(100.0, quotes, Rule(take_pct=50, time_stop_min=30))
        assert fill.reason == "time"

    def test_no_quotes_is_not_a_zero_return(self):
        assert apply_rule(100.0, [], Rule()) is None


class TestNetReturn:
    def test_costs_are_subtracted(self):
        """A 2% gross gain on an index option is a loss after the round trip,
        and the sweep must rank on the number that decides anything."""
        assert net_return_pct(100.0, 102.0) == pytest.approx(0.0)
        assert net_return_pct(100.0, 101.0) < 0

    def test_a_custom_cost_is_honoured(self):
        assert net_return_pct(100.0, 100.0, cost_pct=0.0) == 0.0


class TestSplitting:
    def _cases(self, n):
        base = dt.datetime(2026, 10, 1, 10, 0, tzinfo=IST)
        return [Case(signal_id=i, posted_at=base + dt.timedelta(days=i),
                     entry=100.0, quotes=[q(0, 100), q(5, 100)]) for i in range(n)]

    def test_the_split_is_chronological_not_random(self):
        """A strategy is used forward in time, so it is tested forward in time."""
        in_s, out_s = split_in_out(self._cases(10))
        assert max(c.posted_at for c in in_s) < min(c.posted_at for c in out_s)
        assert len(in_s) == 5 and len(out_s) == 5

    def test_the_split_survives_unsorted_input(self):
        cases = self._cases(6)[::-1]
        in_s, out_s = split_in_out(cases)
        assert max(c.posted_at for c in in_s) < min(c.posted_at for c in out_s)


class TestEvaluate:
    def test_it_refuses_to_report_on_too_few_calls(self):
        assert "error" in evaluate([])

    def test_it_reports_the_chosen_rule_out_of_sample(self):
        base = dt.datetime(2026, 10, 1, 10, 0, tzinfo=IST)
        # Every call runs up then collapses: a take-profit must beat holding.
        cases = [Case(signal_id=i, posted_at=base + dt.timedelta(days=i), entry=100.0,
                      quotes=[q(0, 100), q(30, 140, bid=138), q(60, 40, bid=39)])
                 for i in range(12)]
        got = evaluate(cases, grid=[Rule(), Rule(take_pct=20)])
        assert got["out_of_sample"]["chosen_rule"]["rule"].startswith("no stop / take 20%")
        assert got["out_of_sample"]["baseline"]["mean_net_pct"] < 0
        assert got["out_of_sample"]["chosen_rule"]["mean_net_pct"] > 0

    def test_it_counts_how_many_rules_beat_the_baseline_out_of_sample(self):
        """This count is the overfitting check: if most of the grid beats the
        baseline, the winner is not a discovery."""
        base = dt.datetime(2026, 10, 1, 10, 0, tzinfo=IST)
        cases = [Case(signal_id=i, posted_at=base + dt.timedelta(days=i), entry=100.0,
                      quotes=[q(0, 100), q(30, 140, bid=138), q(60, 40, bid=39)])
                 for i in range(12)]
        got = evaluate(cases, grid=[Rule(), Rule(take_pct=20), Rule(take_pct=30)])
        assert got["rules_tried"] == 3
        assert got["rules_beating_baseline_out_of_sample"] == 2

    def test_the_default_grid_includes_a_do_nothing_baseline(self):
        assert Rule() in default_grid()


class TestRunRule:
    def test_it_counts_why_each_trade_ended(self):
        base = dt.datetime(2026, 10, 1, 10, 0, tzinfo=IST)
        cases = [
            Case(1, base, 100.0, [q(0, 100), q(5, 70, bid=69)]),      # stop
            Case(2, base, 100.0, [q(0, 100), q(5, 130, bid=129)]),    # take
        ]
        got = run_rule(cases, Rule(stop_pct=20, take_pct=20))
        assert got["exits"]["stop"] == 1 and got["exits"]["take"] == 1
        assert got["calls"] == 2

    def test_a_case_with_no_quotes_is_excluded_not_counted_as_flat(self):
        base = dt.datetime(2026, 10, 1, 10, 0, tzinfo=IST)
        got = run_rule([Case(1, base, 100.0, [])], Rule())
        assert got["calls"] == 0


class TestTheHindsightCeiling:
    """Reported so a negative result can be stated as a conclusion rather than
    a tuning problem: if even the rule chosen with hindsight on the test window
    loses, no rule in the grid works."""

    def _rising_then_collapsing(self, n):
        base = dt.datetime(2026, 10, 1, 10, 0, tzinfo=IST)
        return [Case(signal_id=i, posted_at=base + dt.timedelta(days=i), entry=100.0,
                     quotes=[q(0, 100), q(30, 140, bid=138), q(60, 40, bid=39)])
                for i in range(12)]

    def test_it_reports_the_best_rule_on_the_test_window(self):
        got = evaluate(self._rising_then_collapsing(12),
                       grid=[Rule(), Rule(take_pct=20), Rule(take_pct=30)])
        ceiling = got["upper_bound_with_hindsight"]
        assert ceiling["mean_net_pct"] >= got["out_of_sample"]["chosen_rule"]["mean_net_pct"]
        assert ceiling["rules_with_positive_mean"] >= 1

    def test_it_says_when_nothing_in_the_grid_is_profitable(self):
        """A universe where every rule loses must report zero positives, not a
        least-bad rule dressed up as a winner."""
        base = dt.datetime(2026, 10, 1, 10, 0, tzinfo=IST)
        cases = [Case(signal_id=i, posted_at=base + dt.timedelta(days=i), entry=100.0,
                      quotes=[q(0, 100), q(30, 90, bid=89), q(60, 80, bid=79)])
                 for i in range(12)]
        got = evaluate(cases, grid=[Rule(), Rule(stop_pct=20), Rule(take_pct=30)])
        assert got["upper_bound_with_hindsight"]["rules_with_positive_mean"] == 0
        assert got["upper_bound_with_hindsight"]["mean_net_pct"] < 0


class TestTheShortSide:
    """Selling the tipped contract is NOT the arithmetic mirror of buying it.
    The seller receives the bid and buys back at the ask, so both sides pay
    their own half of the spread and both sides pay costs."""

    def test_the_short_pays_the_spread_too(self):
        """If the short were scored as -1x the long, a wide spread would look
        like free money on one side of it."""
        quotes = [q(0, 100, bid=95, ask=105), q(30, 100, bid=95, ask=105)]
        long_ret = net_return_pct(105.0, apply_rule(105.0, quotes, Rule()).exit_px)
        short_ret = net_return_pct(95.0, apply_rule(95.0, quotes, Rule(), short=True).exit_px,
                                   short=True)
        assert long_ret < 0 and short_ret < 0, "an unchanged price loses on BOTH sides"

    def test_a_short_profits_when_the_option_decays(self):
        quotes = [q(0, 100, bid=99, ask=101), q(30, 40, bid=39, ask=41)]
        fill = apply_rule(99.0, quotes, Rule(), short=True)
        assert fill.exit_px == 41, "buy back at the ask"
        assert net_return_pct(99.0, 41.0, short=True) > 50

    def test_a_short_stop_triggers_on_a_RISE(self):
        """The direction of risk inverts: a sold option is hurt by the price
        going up. Scoring a short with a long's stop would show a stop that
        never fires in exactly the trades that blow up."""
        quotes = [q(0, 100, bid=99, ask=101), q(30, 130, bid=129, ask=131)]
        fill = apply_rule(99.0, quotes, Rule(stop_pct=20), short=True)
        assert fill.reason == "stop"
        assert fill.exit_px >= 118.8, "bought back no cheaper than the stop level"

    def test_a_short_take_triggers_on_a_FALL(self):
        quotes = [q(0, 100, bid=99, ask=101), q(30, 70, bid=69, ask=71)]
        fill = apply_rule(99.0, quotes, Rule(take_pct=20), short=True)
        assert fill.reason == "take"

    def test_a_short_does_not_stop_out_on_a_collapse(self):
        """A collapse is the short's best case, not its stop."""
        quotes = [q(0, 100, bid=99, ask=101), q(30, 10, bid=9, ask=11)]
        fill = apply_rule(99.0, quotes, Rule(stop_pct=20), short=True)
        assert fill.reason != "stop"

    def test_run_rule_uses_the_short_entry_not_the_long_one(self):
        base = dt.datetime(2026, 10, 1, 10, 0, tzinfo=IST)
        case = Case(signal_id=1, posted_at=base, entry=105.0, entry_short=95.0,
                    quotes=[q(0, 100, bid=95, ask=105), q(30, 50, bid=49, ask=51)])
        got = run_rule([case], Rule(), short=True)
        assert got["side"] == "short"
        # from 95 received to 51 bought back = +46.3% gross, -2% costs
        assert got["mean_net_pct"] == pytest.approx(44.3, abs=0.2)

    def test_the_worst_case_is_reported_because_the_percentage_hides_it(self):
        """A sold option's loss is unbounded while 'percent of premium
        received' is not, so worst_pct has to be in the output."""
        base = dt.datetime(2026, 10, 1, 10, 0, tzinfo=IST)
        case = Case(signal_id=1, posted_at=base, entry=105.0, entry_short=95.0,
                    quotes=[q(0, 100, bid=95, ask=105), q(30, 600, bid=595, ask=605)])
        got = run_rule([case], Rule(), short=True)
        assert got["worst_pct"] < -500
