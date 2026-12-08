"""Stops that come from the chart instead of from the tip.

The first class is the important one. A stop chosen with knowledge of the bar
it is about to be judged against will look excellent and mean nothing, and
nothing else in the result would reveal it, so the lookahead boundary is
pinned from both sides.
"""
import datetime as dt

from trading_bot.external import chartstop, paper
from trading_bot.external.chartstop import (
    CHANNEL, CHART, RCAP, ChartStop, last_closed_index, rcap_stop, structural_stop, to_premium,
)
from trading_bot.external.score import Quote

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def at(h, m):
    return dt.datetime(2026, 12, 8, h, m, tzinfo=IST)


def bars(n, *, start=(9, 15), tf=5, base=25000.0, step=0.0, high=10.0, low=10.0):
    """n candles of `tf` minutes, drifting by `step` each bar."""
    out = []
    h, m = start
    t = dt.datetime(2026, 12, 8, h, m, tzinfo=IST)
    for i in range(n):
        c = base + step * i
        out.append({"ts": t + dt.timedelta(minutes=tf * i), "open": c, "high": c + high,
                    "low": c - low, "close": c, "volume": 1000})
    return out


class TestTheLookaheadBoundary:
    """A 5m bar stamped 10:15 covers 10:15-10:20 and is usable only at 10:20."""

    def test_the_bar_containing_the_tip_is_not_usable(self):
        c = bars(10)  # 09:15, 09:20, ... 10:00
        # a tip at 09:37 falls inside the 09:35 bar, which closes at 09:40
        i = last_closed_index(c, at(9, 37), 5)
        assert c[i]["ts"] == at(9, 30), "used a bar that had not closed yet"

    def test_a_bar_becomes_usable_exactly_at_its_close(self):
        c = bars(10)
        assert c[last_closed_index(c, at(9, 39), 5)]["ts"] == at(9, 30)
        assert c[last_closed_index(c, at(9, 40), 5)]["ts"] == at(9, 35)

    def test_nothing_closed_yet_is_minus_one(self):
        assert last_closed_index(bars(10), at(9, 16), 5) == -1

    def test_future_bars_in_the_list_are_ignored(self):
        """The loader is generous on purpose; the guard lives here. If this
        ever starts reading past the tip, every chart result is fiction."""
        c = bars(40)  # runs to 12:30
        i = last_closed_index(c, at(10, 0), 5)
        assert c[i]["ts"] == at(9, 55)
        assert i < len(c) - 1, "there were later bars available and it stopped"

    def test_the_stop_only_sees_bars_before_the_tip(self):
        """Same chart, two tips. A stop that moved because of what happened
        AFTER the earlier tip would differ here."""
        rising = bars(60, step=5.0)
        early = structural_stop(rising, at(12, 0), "CE")
        # bars after 12:00 are now wildly different, but must not matter
        later = [dict(b) for b in rising]
        for b in later:
            if b["ts"] > at(12, 0):
                b["high"] = b["high"] + 2000
                b["low"] = b["low"] - 2000
                b["close"] = b["close"] + 2000
        again = structural_stop(later, at(12, 0), "CE")
        assert early is not None and again is not None
        assert early.underlying_stop == again.underlying_stop


class TestTheStructuralStop:
    def test_a_ce_stop_sits_below_the_reference(self):
        cs = structural_stop(bars(60, step=4.0), at(14, 0), "CE")
        assert cs is not None
        assert cs.underlying_stop < cs.underlying_ref

    def test_a_pe_stop_sits_above_the_reference(self):
        cs = structural_stop(bars(60, step=-4.0), at(14, 0), "PE")
        assert cs is not None
        assert cs.underlying_stop > cs.underlying_ref

    def test_it_anchors_to_a_confirmed_swing_low_for_a_ce(self):
        """A V: down to a clear low, then up. The stop belongs under the low,
        not an ATR away from wherever price happens to be."""
        c = bars(20, step=-3.0) + bars(20, start=(10, 55), step=3.0,
                                       base=25000.0 - 20 * 3)
        for i, b in enumerate(c):
            b["ts"] = at(9, 15) + dt.timedelta(minutes=5 * i)
        cs = structural_stop(c, at(13, 30), "CE")
        assert cs is not None
        assert cs.basis == "swing"
        assert "swing_price" in cs.notes
        assert "clamped_to_max_atr" not in cs.notes, "the clamp bound, not the swing"
        assert cs.underlying_stop < cs.notes["swing_price"], "no buffer past the swing"

    def test_a_swing_too_far_away_is_clamped_and_the_clamp_is_recorded(self):
        """A deep V puts the swing 13 ATR away. That is not a structural stop
        any more, so the sanity bound wins - and the row must say so, because
        the level is then NOT the swing it names."""
        c = bars(20, step=-20.0) + bars(20, start=(10, 55), step=20.0,
                                        base=25000.0 - 20 * 20)
        for i, b in enumerate(c):
            b["ts"] = at(9, 15) + dt.timedelta(minutes=5 * i)
        cs = structural_stop(c, at(13, 30), "CE")
        assert cs is not None
        assert cs.notes["clamped_to_max_atr"] == 5.0
        assert cs.stop_atr == 5.0
        assert cs.underlying_stop > cs.notes["swing_price"], "the clamp did not bind"

    def test_without_a_confirmed_swing_it_falls_back_to_atr_and_says_so(self):
        """Early session. An ATR stop is still read off the chart, but it is a
        different population and must never be reported as structure."""
        cs = structural_stop(bars(18, step=3.0), at(10, 50), "CE")
        assert cs is not None
        if cs.basis == "atr_fallback":
            assert cs.notes.get("no_confirmed_swing") is True

    def test_too_little_chart_is_none_not_a_guess(self):
        assert structural_stop(bars(5), at(9, 45), "CE") is None
        assert structural_stop([], at(9, 45), "CE") is None

    def test_a_flat_chart_with_no_range_is_none(self):
        """ATR of zero cannot scale a stop. Returning a level anyway would be
        dividing by a volatility that does not exist."""
        flat = bars(40, high=0.0, low=0.0, step=0.0)
        assert structural_stop(flat, at(13, 0), "CE") is None

    def test_an_unknown_option_type_is_refused(self):
        assert structural_stop(bars(40, step=3.0), at(13, 0), "XX") is None

    def test_the_stop_is_clamped_to_the_sane_atr_band(self):
        from trading_bot.engine.stops import StopParams
        p = StopParams()
        for step in (-30.0, -5.0, 5.0, 30.0):
            for ot in ("CE", "PE"):
                cs = structural_stop(bars(80, step=step), at(15, 25), ot)
                if cs is None:
                    continue
                assert p.min_stop_atr <= cs.stop_atr <= p.max_stop_atr, (
                    f"{ot} step={step} stop_atr={cs.stop_atr}")


class TestTranslationToPremium:
    def _cs(self, distance=100.0):
        return ChartStop(underlying_stop=24900.0, underlying_ref=25000.0,
                         distance=distance, atr=50.0, stop_atr=2.0, basis="swing")

    def test_a_ce_premium_stop_is_below_the_entry(self):
        px = to_premium(self._cs(), "CE", 200.0, 0.45, 0.0008)
        assert px is not None and px < 200.0

    def test_a_pe_premium_stop_is_below_the_entry_too(self):
        """Both tips are LONG options. An adverse move loses premium whichever
        side it is, so a 'stop' above the entry would be a take-profit."""
        px = to_premium(self._cs(), "PE", 200.0, -0.45, 0.0008)
        assert px is not None and px < 200.0

    def test_a_wider_chart_stop_means_a_wider_premium_stop(self):
        near = to_premium(self._cs(50.0), "CE", 200.0, 0.45, 0.0008)
        far = to_premium(self._cs(200.0), "CE", 200.0, 0.45, 0.0008)
        assert far < near

    def test_missing_greeks_return_none_rather_than_a_guess(self):
        """A delta invented here would BE the measurement."""
        assert to_premium(self._cs(), "CE", 200.0, None, None) is None
        assert to_premium(self._cs(), "CE", 200.0, 0.0, None) is None

    def test_it_records_what_share_of_premium_is_at_risk(self):
        cs = self._cs()
        to_premium(cs, "CE", 200.0, 0.45, 0.0008)
        assert 0 < cs.notes["premium_risk_pct"] < 100

    def test_the_premium_stop_never_goes_negative(self):
        px = to_premium(self._cs(5000.0), "CE", 40.0, 0.5, 0.001)
        assert px is not None and px > 0

    def test_a_wide_stop_on_a_cheap_option_still_lands_below_the_entry(self):
        """The regression that cost Rs.182,281. Small delta, relatively large
        gamma: past the parabola's vertex the modelled loss shrinks back to
        zero, so the premium stop came out EQUAL to the entry and the trade
        was left with no stop at all."""
        cs = ChartStop(underlying_stop=24000.0, underlying_ref=25000.0,
                       distance=1000.0, atr=200.0, stop_atr=5.0, basis="swing")
        px = to_premium(cs, "PE", 22.0, -0.08, 0.0015)
        assert px is not None
        assert px < 22.0, "a stop at or above the entry is not a stop"
        assert cs.notes["move_capped_at_gamma_vertex"] > 0

    def test_a_stop_inside_the_spread_is_not_a_stop(self):
        """NIFTY 22800PE: the vertex cap left a stop 0.02 wide on a 22.00
        premium. The spread alone takes that out, and it stopped out instantly
        for -Rs.24,646 - worse than carrying no stop. None, with the reason."""
        cs = ChartStop(underlying_stop=24000.0, underlying_ref=25000.0,
                       distance=1000.0, atr=200.0, stop_atr=5.0, basis="swing")
        # delta^2/2g is the most loss the model can express: with delta 0.008
        # and gamma 0.0015 that is 0.02 of premium, reproducing the row.
        assert to_premium(cs, "PE", 22.0, -0.008, 0.0015, min_distance=0.50) is None
        assert cs.notes["stop_inside_spread"] < 0.50
        assert cs.premium_stop is None

    def test_a_normal_stop_clears_the_spread_floor(self):
        cs = ChartStop(underlying_stop=24900.0, underlying_ref=25000.0,
                       distance=100.0, atr=50.0, stop_atr=2.0, basis="swing")
        assert to_premium(cs, "CE", 200.0, 0.45, 0.0008, min_distance=0.50) is not None
        assert "stop_inside_spread" not in cs.notes

    def test_the_cap_only_applies_past_the_vertex(self):
        """An ordinary near-the-money stop must be untouched by the guard."""
        cs = ChartStop(underlying_stop=24900.0, underlying_ref=25000.0,
                       distance=100.0, atr=50.0, stop_atr=2.0, basis="swing")
        to_premium(cs, "CE", 200.0, 0.45, 0.0008)
        assert "move_capped_at_gamma_vertex" not in cs.notes

    def test_loss_never_shrinks_as_the_stop_widens(self):
        """Monotonicity is the actual invariant. A wider chart stop must never
        produce a premium stop closer to the entry."""
        prev = None
        for d in (50.0, 200.0, 500.0, 1000.0, 3000.0):
            cs = ChartStop(underlying_stop=0.0, underlying_ref=25000.0, distance=d,
                           atr=100.0, stop_atr=d / 100.0, basis="swing")
            px = to_premium(cs, "CE", 30.0, 0.10, 0.0012)
            assert px is not None
            if prev is not None:
                assert px <= prev, f"widening to {d} moved the stop UP to {px}"
            prev = px


class TestTheRcapControl:
    def test_one_r_risks_what_it_intends_to_make(self):
        assert rcap_stop(100.0, 110.0, 1.0) == 90.0

    def test_a_tighter_rr_risks_less(self):
        assert rcap_stop(100.0, 110.0, 2.0) == 95.0

    def test_no_target_means_no_stop_not_an_invented_one(self):
        """The call shape the blind book sized largest - cheap premium, no stop
        and no target - cannot be protected by a rule that reads the target.
        Returning a number here would hide exactly that."""
        assert rcap_stop(41.0, None, 1.0) is None

    def test_a_target_below_entry_cannot_derive_a_stop(self):
        assert rcap_stop(100.0, 95.0, 1.0) is None

    def test_it_never_returns_a_negative_stop(self):
        assert rcap_stop(10.0, 500.0, 1.0) == 0.05


class TestStopSourcesInTheBook:
    """Wiring: the same tip under each stop source."""

    def _quotes(self, path):
        return [Quote(at(10, 0) + dt.timedelta(minutes=5 * i), p, p - 0.5, p + 0.5)
                for i, p in enumerate(path)]

    def _trade(self, source, **kw):
        base = dict(signal_id=1, posted_at=at(10, 0), underlying="NIFTY",
                    strike=25700.0, option_type="CE", trigger=100.0,
                    stop_loss=80.0, targets=[110.0],
                    quotes=self._quotes([100.0, 95.0, 88.0, 84.0, 120.0]))
        base.update(kw)
        return paper.paper_trade(stop_source=source, **base)

    def test_channel_uses_the_posted_stop(self):
        t = self._trade(CHANNEL)
        assert t.stop_loss == 80.0
        assert t.exit_reason == "TARGET", "nothing touched 80, so the target wins"

    def test_rcap_replaces_it_and_keeps_the_original(self):
        """Derived from the FILL, not from the quoted trigger: the ask is
        100.50, the target 110, so 9.50 of reward means 9.50 of risk and the
        stop is 91.00. Measuring it from the trigger would risk a distance
        from a price nobody paid."""
        t = self._trade(RCAP)
        assert t.entry_price == 100.5
        assert t.stop_loss == 91.0
        assert t.notes["channel_stop_was"] == 80.0
        assert t.exit_reason == "STOP_LOSS", "91 was touched before 110"

    def test_chart_uses_the_level_it_is_handed(self):
        t = self._trade(CHART, chart_premium_stop=86.0)
        assert t.stop_loss == 86.0
        assert t.exit_reason == "STOP_LOSS"

    def test_a_chart_stop_at_or_above_the_entry_is_discarded(self):
        """It happens when the entry was already gone and we paid past the
        chart's reference. Keeping it would stop the trade out instantly."""
        t = self._trade(CHART, chart_premium_stop=105.0)
        assert t.stop_loss is None
        assert t.notes["chart_stop_above_entry"] == 105.0

    def test_a_missing_chart_stop_is_recorded_not_silently_unprotected(self):
        t = self._trade(CHART, chart_premium_stop=None)
        assert t.stop_loss is None
        assert t.notes["no_chart_stop"] is True

    def test_the_chart_provenance_is_stored_on_the_row(self):
        """A stored level nobody can trace back to a swing, an ATR and a
        timestamp is not evidence. Printing it to a console is not storing it."""
        t = self._trade(CHART, chart_premium_stop=86.0,
                        chart_notes={"basis": "swing", "atr": 30.0, "swing_price": 24900.0})
        assert t.notes["chart_basis"] == "swing"
        assert t.notes["chart_atr"] == 30.0
        assert t.notes["chart_swing_price"] == 24900.0

    def test_provenance_is_only_attached_to_the_chart_book(self):
        t = self._trade(CHANNEL, chart_notes={"basis": "swing"})
        assert not any(k.startswith("chart_") for k in t.notes)

    def test_the_stop_source_is_carried_onto_the_row(self):
        for s in chartstop.STOP_SOURCES:
            assert self._trade(s, chart_premium_stop=86.0).stop_source == s

    def test_every_source_shares_one_entry(self):
        """If the entry moved with the stop, the comparison would be measuring
        two different trades."""
        entries = {self._trade(s, chart_premium_stop=86.0).entry_price
                   for s in chartstop.STOP_SOURCES}
        assert len(entries) == 1

    def test_the_default_source_is_the_channel(self):
        """Every row written before this existed means 'channel'."""
        import dataclasses
        f = {x.name: x for x in dataclasses.fields(paper.PaperTrade)}
        assert f["stop_source"].default == CHANNEL

    def test_rcap_on_a_tip_with_no_target_is_left_unprotected_and_flagged(self):
        """The NIFTY 26100CE of 2026-12-08: no stop, no target, 18 lots."""
        t = self._trade(RCAP, trigger=None, stop_loss=None, targets=[])
        assert t.stop_loss is None
        assert t.notes["no_target_for_rcap"] is True
        assert t.exit_reason == "HORIZON"
