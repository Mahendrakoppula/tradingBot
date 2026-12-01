"""Scoring a tip against the chain the engine recorded.

Every fixture is a REAL call and the REAL journaled quotes for its contract,
read out of option_chain_snapshots on 2026-12-01. These are regression tests on
findings, not invented arithmetic:

  * 01/12 SENSEX 84300 PE - channel printed a ladder to "500 / ALL DONE";
    the contract's recorded session max was 467.55.
  * 01/12 BANKNIFTY 64400 CE - quoted "above 1240" while the ask was already
    1319.95, putting its own target 1 (1300) below any achievable entry.
  * 30/11 SENSEX 84700 CE - reached target 1 at 09:40 and then stopped out at
    10:20. Max alone would have called this a winner.
"""
import datetime as dt

import pytest

from trading_bot.external.score import Quote, score_call, summarise

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def _t(h, m):
    return dt.datetime(2026, 12, 1, h, m, tzinfo=IST)


# SENSEX 84300 PE, 3 Dec expiry. Posted 09:56; first journaled sample 10:00.
SENSEX_PE = [
    Quote(_t(10, 0), 365.35, 365.65, 366.70),
    Quote(_t(10, 5), 394.00, 394.10, 395.00),
    Quote(_t(10, 10), 418.10, 418.80, 419.70),
    Quote(_t(10, 15), 383.15, 382.65, 383.60),
    Quote(_t(10, 20), 390.70, 389.05, 390.25),
    Quote(_t(10, 25), 444.15, 443.50, 444.15),
    Quote(_t(10, 30), 456.50, 456.45, 457.70),
    Quote(_t(10, 35), 444.75, 442.85, 444.15),
    Quote(_t(10, 40), 440.55, 439.25, 440.30),
    Quote(_t(10, 45), 467.55, 466.10, 467.55),
]


class TestTheSensexPutThatClaimedFiveHundred:
    def _score(self):
        return score_call(trigger=380.0, stop_loss=330.0, targets=[410.0, 450.0, 500.0],
                          quotes=SENSEX_PE,
                          claimed_prices=[408, 411, 422, 426, 428, 440, 445, 450, 456,
                                          463, 477, 483, 485, 488, 490, 493, 496, 500])

    def test_the_claimed_ladder_exceeds_anything_that_traded(self):
        s = self._score()
        assert s.max_claimed == 500.0
        assert s.actual_max == 467.55
        assert s.claim_exceeds_max is True

    def test_two_targets_were_genuinely_reached_not_three(self):
        s = self._score()
        assert s.targets_hit == 2, "410 and 450 are real; 500 is not"
        assert s.first_target_at == _t(10, 10)
        assert s.sl_hit_at is None

    def test_this_entry_was_actually_reachable(self):
        """Not every call is stale - the ask was 366.70 against a quoted 380."""
        s = self._score()
        assert s.entry_reachable is True
        assert s.entry_gap_pct == pytest.approx(-3.5, abs=0.1)

    def test_the_realistic_return_books_at_target_one(self):
        s = self._score()
        assert s.realistic_return_pct == pytest.approx(7.89, abs=0.05)


class TestTheBankniftyCallWhoseEntryWasAlreadyGone:
    """Quoted "ABOVE 1240" at 09:28 while the ask was 1319.95 - 6.4% higher."""

    QUOTES = [
        Quote(_t(9, 30), 1318.90, 1316.25, 1319.95),
        Quote(_t(9, 35), 1340.00, 1338.00, 1341.50),
        Quote(_t(9, 40), 1352.30, 1350.10, 1353.00),
        Quote(_t(9, 45), 1300.50, 1299.00, 1301.80),
    ]

    def _score(self):
        return score_call(trigger=1240.0, stop_loss=1100.0, targets=[1300.0, 1400.0, 1650.0],
                          quotes=self.QUOTES, claimed_prices=[1410.0])

    def test_the_quoted_entry_was_unreachable(self):
        s = self._score()
        assert s.entry_reachable is False
        assert s.entry_gap_pct == pytest.approx(6.45, abs=0.05)

    def test_target_one_sat_below_any_achievable_entry(self):
        """Booking at 1300 from a 1319.95 fill is a loss, so "target 1 hit" must
        not be scored as a win. The next target up (1400) was never reached, so
        it cannot be used as an exit either - that would invent profit. What is
        left is the last observed bid: a small loss."""
        s = self._score()
        assert s.targets_hit == 1, "1300 was touched, on paper"
        assert s.notes.get("target_1_below_entry") is True
        assert s.realistic_return_pct == pytest.approx(-1.59, abs=0.05)

    def test_the_claimed_print_exceeds_the_recorded_max(self):
        s = self._score()
        assert s.actual_max == 1352.30 and s.max_claimed == 1410.0
        assert s.claim_exceeds_max is True


class TestSequencingMattersMoreThanTheMaximum:
    """30/11 SENSEX 84700 CE: target 1 at 09:40, then the stop at 10:20, then a
    rally to 660 much later. Scoring on max alone calls this +65%."""

    QUOTES = [
        Quote(_t(9, 35), 421.60, 421.60, 422.80),
        Quote(_t(9, 40), 429.00, 428.00, 429.50),   # target 1 (425)
        Quote(_t(10, 0), 380.00, 379.00, 381.00),
        Quote(_t(10, 20), 335.85, 335.00, 336.50),  # stop (340) gone
        Quote(_t(12, 15), 455.00, 454.00, 456.00),  # would have been target 2
        Quote(_t(15, 25), 660.00, 659.00, 661.00),
    ]

    def test_the_stop_ends_the_trade_even_though_the_max_is_far_higher(self):
        s = score_call(trigger=400.0, stop_loss=340.0, targets=[425.0, 450.0, 500.0],
                       quotes=self.QUOTES, claimed_prices=[431.0])
        assert s.actual_max == 660.00, "the contract really did go there"
        assert s.sl_hit_at == _t(10, 20)
        assert s.targets_hit == 1, "only the target reached BEFORE the stop counts"

    def test_a_clean_runner_is_not_penalised(self):
        """The 11:21 re-entry on the same contract never touched its stop."""
        clean = [q for q in self.QUOTES if q.ts >= _t(12, 15)]
        s = score_call(trigger=400.0, stop_loss=350.0, targets=[420.0, 450.0, 490.0],
                       quotes=clean, claimed_prices=[480.0])
        assert s.sl_hit_at is None and s.targets_hit == 3
        assert s.claim_exceeds_max is False, "480 claimed, 660 traded - an honest print"


class TestHonestDegradation:
    def test_no_chain_data_is_recorded_as_such_not_as_a_zero(self):
        s = score_call(trigger=380.0, stop_loss=330.0, targets=[410.0], quotes=[])
        assert s.samples == 0 and s.notes.get("no_chain_data") is True
        assert s.realistic_return_pct is None and s.actual_max is None

    def test_a_call_still_open_at_the_last_sample_is_flagged(self):
        quotes = [Quote(_t(10, 0), 100.0, 99.5, 100.5), Quote(_t(10, 5), 102.0, 101.5, 102.5)]
        s = score_call(trigger=100.0, stop_loss=90.0, targets=[150.0], quotes=quotes)
        assert s.targets_hit == 0 and s.notes.get("open_at_last_sample") is True

    def test_a_call_with_no_claims_has_no_integrity_verdict(self):
        """Absence of a printed price is not evidence of an honest one."""
        s = score_call(trigger=380.0, stop_loss=330.0, targets=[410.0], quotes=SENSEX_PE)
        assert s.max_claimed is None and s.claim_exceeds_max is None


class TestTheAggregate:
    def test_counts_are_reported_even_when_returns_are_meaningless(self):
        """With a handful of calls a mean return says nothing, but 'how often is
        a printed price above anything that traded' is a channel property."""
        a = score_call(trigger=380.0, stop_loss=330.0, targets=[410.0, 450.0, 500.0],
                       quotes=SENSEX_PE, claimed_prices=[500.0])
        b = score_call(trigger=1240.0, stop_loss=1100.0, targets=[1300.0, 1400.0],
                       quotes=TestTheBankniftyCallWhoseEntryWasAlreadyGone.QUOTES,
                       claimed_prices=[1410.0])
        out = summarise([a, b])
        assert out["calls"] == 2 and out["scoreable"] == 2
        assert out["claimed_above_actual_max"] == 2
        assert out["entry_already_gone"] == 1
        assert "GROSS" in out["costs_note"], "a gross figure must never be read as profit"
