"""The blind tip book.

This book has no filters by design, so every protection against flattering it
has to live in the arithmetic. These tests pin exactly those: that the stop
wins a tie, that a fill is never better than the book, that a missing chain is
a recorded skip rather than a free 0% trade, and that real costs are charged.
Each failure here would produce a believable ledger with the wrong sign.
"""
import datetime as dt

import pytest

from trading_bot.external import paper
from trading_bot.external.score import Quote

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
T0 = dt.datetime(2026, 12, 2, 10, 0, tzinfo=IST)


def q(minute, ltp, bid=None, ask=None):
    """A chain sample. Defaults to a 1-rupee-wide book around the ltp."""
    return Quote(ts=T0 + dt.timedelta(minutes=minute), ltp=ltp,
                 bid=ltp - 0.5 if bid is None else bid,
                 ask=ltp + 0.5 if ask is None else ask)


def trade(**kw):
    base = dict(signal_id=1, posted_at=T0, underlying="NIFTY", strike=25700.0,
                option_type="CE", trigger=None, stop_loss=None, targets=[],
                quotes=[q(0, 100.0)])
    return paper.paper_trade(**{**base, **kw})


class TestEntry:
    def test_it_buys_at_the_ask_not_the_ltp_or_the_mid(self):
        """Entering at the ltp is the single easiest way to invent an edge
        here, because the spread is most of what kills tip-following."""
        t = trade(quotes=[q(0, 100.0, bid=98.0, ask=102.0)])
        assert t.entry_price == 102.0

    def test_a_trigger_below_the_market_does_not_buy_cheap(self):
        """"ABOVE 380" when the ask is 420 means you pay 420. Honouring the
        quoted 380 would hand the book a fill that never existed - and 51%
        of this channel's entries were already gone when posted."""
        t = trade(trigger=380.0, quotes=[q(0, 418.0, bid=416.0, ask=420.0)])
        assert t.entry_price == 420.0
        assert t.notes["entry_was_already_gone"] is True
        assert t.notes["entry_gap_pct"] == pytest.approx(10.53, abs=0.01)

    def test_a_trigger_above_the_market_is_what_you_wait_for(self):
        t = trade(trigger=120.0, quotes=[q(0, 100.0)])
        assert t.entry_price == 120.0
        assert "entry_was_already_gone" not in t.notes


class TestExitSequencing:
    def test_the_stop_wins_when_one_sample_satisfies_both(self):
        """An inverted tip - a stop quoted ABOVE target 1 - satisfies both
        conditions on the very first sample. Checking the target first would
        book an instant win on every such call, which is the most dangerous
        way this book could lie. The channel does post malformed calls, so
        this is data hygiene, not a hypothetical.
        """
        t = trade(trigger=100.0, stop_loss=120.0, targets=[110.0],
                  quotes=[q(0, 115.0, bid=114.0, ask=116.0)])
        assert t.exit_reason == "STOP_LOSS"
        assert t.net_pnl < 0

    def test_the_first_stop_touch_ends_the_trade(self):
        """Targets reached after the stop are not available to anyone who
        actually followed the stop."""
        t = trade(stop_loss=90.0, targets=[200.0],
                  quotes=[q(0, 100.0), q(5, 85.0), q(10, 250.0)])
        assert t.exit_reason == "STOP_LOSS"
        assert t.exit_ts == T0 + dt.timedelta(minutes=5)

    def test_an_unresolved_trade_is_marked_out_at_the_last_bid(self):
        t = trade(stop_loss=50.0, targets=[500.0],
                  quotes=[q(0, 100.0), q(30, 97.0, bid=96.0, ask=98.0)])
        assert t.exit_reason == "HORIZON"
        assert t.exit_price == 96.0


class TestExitPriceIsNeverBetterThanTheBook:
    def test_a_gap_through_the_stop_fills_below_it(self):
        """The stop level is not a guarantee. Today's engine trade blew
        through its stop by 4.8x the risk, so this is not hypothetical."""
        t = trade(stop_loss=90.0, quotes=[q(0, 100.0), q(5, 80.0, bid=78.0, ask=82.0)])
        assert t.exit_price == 78.0, "filled at the bid, not the stop level"

    def test_a_target_printed_on_the_ltp_is_not_a_bid_you_can_sell_into(self):
        t = trade(targets=[110.0], quotes=[q(0, 100.0), q(5, 110.0, bid=108.0, ask=112.0)])
        assert t.exit_price == 108.0


class TestTargetBelowEntry:
    def test_the_first_target_above_the_entry_is_used_and_flagged(self):
        """The channel's target 1 is sometimes below the achievable entry
        because the quoted entry was stale. Booking there is a guaranteed
        instant loss nobody would take."""
        t = trade(trigger=100.0, targets=[105.0, 130.0],
                  quotes=[q(0, 118.0, bid=116.0, ask=120.0), q(5, 135.0)])
        assert t.entry_price == 120.0
        assert t.target == 130.0
        assert t.notes["target_1_below_entry"] is True

    def test_every_target_below_entry_leaves_no_target_at_all(self):
        t = trade(trigger=100.0, targets=[105.0],
                  quotes=[q(0, 118.0, bid=116.0, ask=120.0), q(5, 125.0)])
        assert t.target is None
        assert t.notes["every_target_below_entry"] is True
        assert t.exit_reason == "HORIZON"


class TestSizing:
    def test_it_buys_whole_lots_within_the_budget(self):
        t = trade(quotes=[q(0, 100.0, bid=99.0, ask=100.0)], budget=50_000.0)
        # NIFTY lot 65 at 100 = Rs.6,500/lot -> 7 lots = Rs.45,500
        assert (t.lot_size, t.lots, t.quantity) == (65, 7, 455)

    def test_one_lot_is_taken_even_when_it_blows_the_budget(self):
        """Refusing a tip for being too expensive would be a filter, and this
        book has none. The P&L carries the consequence instead."""
        t = trade(quotes=[q(0, 2000.0, bid=1999.0, ask=2000.0)], budget=50_000.0)
        assert t.lots == 1 and t.quantity == 65

    def test_an_underlying_with_no_known_lot_is_skipped_not_guessed(self):
        """Guessing a lot size would silently scale a whole index's P&L."""
        t = trade(underlying="RELIANCE")
        assert t.skipped == "no_lot_size_known"
        assert t.net_pnl is None

    @pytest.mark.parametrize("name,lot", [
        ("NIFTY", 65), ("BANKNIFTY", 30), ("SENSEX", 20), ("MIDCPNIFTY", 120)])
    def test_lot_sizes_match_the_scrip_master(self, name, lot):
        """Read from the Angel One scrip master 2026-12-02. A wrong lot here
        misstates every rupee figure for that index."""
        assert paper.lot_size_for(name) == lot


class TestCosts:
    def test_a_flat_round_trip_loses_money(self):
        """Buying and selling at the same price must come out negative. A zero
        here would mean costs are not being charged at all."""
        t = trade(quotes=[q(0, 100.0, bid=100.0, ask=100.0),
                          q(30, 100.0, bid=100.0, ask=100.0)])
        assert t.gross_pnl == 0.0
        assert t.costs > 0
        assert t.net_pnl < 0

    def test_costs_scale_with_the_position(self):
        small = trade(quotes=[q(0, 100.0, bid=100.0, ask=100.0), q(30, 100.0, bid=100.0, ask=100.0)],
                      budget=6_500.0)
        big = trade(quotes=[q(0, 100.0, bid=100.0, ask=100.0), q(30, 100.0, bid=100.0, ask=100.0)],
                    budget=65_000.0)
        assert big.costs > small.costs


class TestMissingDataIsNotAFreeTrade:
    def test_no_chain_data_is_a_recorded_skip(self):
        """Counting an unpriceable tip as a flat trade would drag the book
        towards zero and hide both the wins and the losses."""
        t = trade(quotes=[])
        assert t.skipped == "no_chain_data"
        assert t.net_pnl is None and t.taken is False

    def test_a_zero_ask_is_not_tradeable(self):
        t = trade(quotes=[q(0, 0.0, bid=0.0, ask=0.0)])
        assert t.skipped == "no_tradeable_ask"


class TestSummarise:
    def _t(self, net, day=2, underlying="NIFTY", reason="TARGET"):
        return paper.PaperTrade(
            signal_id=1, posted_at=dt.datetime(2026, 12, day, 10, 0, tzinfo=IST),
            underlying=underlying, strike=25700.0, option_type="CE", lot_size=65,
            lots=1, quantity=65, entry_price=100.0, exit_price=110.0,
            exit_reason=reason, gross_pnl=net + 250.0, costs=250.0, net_pnl=net,
            return_pct=net / 6500.0 * 100.0, holding_minutes=15.0, samples=5)

    def test_skips_are_counted_separately_from_trades(self):
        bad = paper.PaperTrade(signal_id=2, posted_at=T0, underlying="MIDCPNIFTY",
                               strike=1.0, option_type="CE", skipped="no_chain_data")
        got = paper.summarise([self._t(500.0), bad])
        assert got["tips_seen"] == 2
        assert got["trades_taken"] == 1
        assert got["skipped"] == {"no_chain_data": 1}

    def test_it_reports_the_net_in_rupees_and_a_profit_factor(self):
        got = paper.summarise([self._t(1000.0), self._t(-500.0), self._t(-500.0)])
        assert got["net_pnl_rs"] == 0.0
        assert got["win_rate_pct"] == pytest.approx(33.3, abs=0.1)
        assert got["profit_factor"] == 1.0

    def test_an_all_losing_book_has_no_profit_factor_rather_than_a_crash(self):
        got = paper.summarise([self._t(-100.0)])
        assert got["profit_factor"] == 0.0
        assert got["avg_win_rs"] is None

    def test_an_empty_book_is_not_a_crash(self):
        assert paper.summarise([])["trades_taken"] == 0

    def test_by_day_keeps_the_sessions_apart(self):
        """A week whose total rests on one day is the thing to look for, and an
        average over the week would hide exactly that."""
        got = paper.by_day([self._t(100.0, day=2), self._t(-50.0, day=3),
                            self._t(-50.0, day=3)])
        assert got["2026-12-02"] == {"trades": 1, "net_pnl_rs": 100.0, "wins": 1}
        assert got["2026-12-03"]["net_pnl_rs"] == -100.0


def upd(minute, marker, claimed=None):
    return paper.ChannelUpdate(ts=T0 + dt.timedelta(minutes=minute),
                               marker=marker, claimed_price=claimed)


class TestObedientExits:
    """Following the channel's running commentary instead of the posted levels.

    This is a different strategy over identical entries, and the thing that
    would quietly break it is taking the channel's CLAIMED price as the fill -
    it printed a price above anything the chain showed in 43% of its calls.
    """

    def _obedient(self, quotes, updates, **kw):
        return trade(exit_mode=paper.OBEDIENT, quotes=quotes, updates=updates, **kw)

    def test_it_exits_when_the_channel_says_so(self):
        t = self._obedient([q(0, 100.0), q(5, 120.0), q(10, 150.0)],
                           [upd(5, "ALL_DONE")])
        assert t.exit_reason == "SAID_ALL_DONE"
        assert t.exit_ts == T0 + dt.timedelta(minutes=5)
        assert t.notes["channel_said"] == "ALL_DONE"

    def test_it_fills_at_the_bid_not_at_the_price_the_channel_claimed(self):
        """The whole point. Crediting the claim would score the channel's
        marketing rather than its trading."""
        t = self._obedient([q(0, 100.0), q(5, 120.0, bid=118.0, ask=122.0)],
                           [upd(5, "ALL_DONE", claimed=180.0)])
        assert t.exit_price == 118.0
        assert t.notes["channel_claimed_price"] == 180.0
        assert t.notes["filled_vs_claimed_pct"] == pytest.approx(-34.44, abs=0.01)

    def test_the_posted_stop_is_ignored_in_this_mode(self):
        """A member acting on the commentary does not act on the posted stop.
        Honouring both would be a third strategy, not this one."""
        t = self._obedient([q(0, 100.0), q(5, 50.0), q(10, 130.0, bid=129.0, ask=131.0)],
                           [upd(10, "ALL_DONE")], stop_loss=90.0)
        assert t.exit_reason == "SAID_ALL_DONE"
        assert t.exit_price == 129.0

    def test_a_non_exit_marker_does_not_close_the_trade(self):
        """"Risk trail" and a bare price update are commentary, not an exit."""
        t = self._obedient([q(0, 100.0), q(5, 120.0), q(30, 140.0, bid=139.0, ask=141.0)],
                           [upd(5, "RISK_TRAIL"), upd(10, None, claimed=135.0)])
        assert t.exit_reason == "HORIZON"
        assert t.exit_price == 139.0

    def test_silence_means_the_trade_runs_to_the_horizon(self):
        t = self._obedient([q(0, 100.0), q(30, 70.0, bid=69.0, ask=71.0)], [])
        assert t.exit_reason == "HORIZON"
        assert t.notes["channel_never_said_exit"] is True
        assert t.net_pnl < 0

    def test_the_first_exit_instruction_wins(self):
        t = self._obedient([q(0, 100.0), q(5, 110.0), q(10, 200.0)],
                           [upd(5, "SAFE_BOOK"), upd(10, "ALL_DONE")])
        assert t.exit_reason == "SAID_SAFE_BOOK"

    def test_an_instruction_before_the_entry_sample_is_not_an_exit(self):
        """A message that landed before we could even be filled cannot close a
        position that did not exist."""
        t = self._obedient([q(0, 100.0), q(30, 130.0, bid=129.0, ask=131.0)],
                           [upd(0, "ALL_DONE")])
        assert t.exit_reason == "HORIZON"

    def test_an_instruction_after_the_last_sample_marks_out_instead(self):
        """Filling at a price the chain never recorded would be invented."""
        t = self._obedient([q(0, 100.0), q(10, 90.0, bid=89.0, ask=91.0)],
                           [upd(90, "SL_HIT")])
        assert t.exit_reason == "HORIZON"
        assert t.notes["exit_said_after_last_sample"] == "SL_HIT"
        assert t.exit_price == 89.0

    def test_the_two_modes_share_an_entry_and_differ_only_on_the_exit(self):
        """Identical entries is what makes the comparison mean anything."""
        quotes = [q(0, 100.0, bid=99.0, ask=101.0), q(5, 85.0), q(10, 140.0, bid=139.0, ask=141.0)]
        mech = trade(quotes=quotes, stop_loss=90.0, targets=[130.0])
        obed = trade(quotes=quotes, stop_loss=90.0, targets=[130.0],
                     exit_mode=paper.OBEDIENT, updates=[upd(10, "ALL_DONE")])
        assert mech.entry_price == obed.entry_price == 101.0
        assert mech.exit_reason == "STOP_LOSS" and obed.exit_reason == "SAID_ALL_DONE"
        assert mech.net_pnl < 0 < obed.net_pnl

    def test_the_mode_is_recorded_on_the_row(self):
        """Two policies share one table, keyed on (signal_id, exit_mode)."""
        assert trade(quotes=[q(0, 100.0)]).exit_mode == paper.MECHANICAL
        assert self._obedient([q(0, 100.0)], []).exit_mode == paper.OBEDIENT
