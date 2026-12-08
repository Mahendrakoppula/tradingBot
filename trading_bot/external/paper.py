"""A blind paper book that takes EVERY tip the channel posts.

Deliberately stupid, and that is the point. The engine has five gates and has
taken four trades in six weeks. This takes the tip, sizes it, and holds it to
the tip's own stop and target. No regime filter, no expected-value gate, no
"was this entry reachable", no ranking. If the channel is worth following,
this book makes money. If it is not, this book says so in rupees instead of
percentages, which is the only unit anyone argues about honestly.

WHAT IS STILL REAL, because arithmetic is not a filter:

  * You buy at the ASK and sell into the BID. Entering at the mid or the LTP
    would hand the book a fill nobody can get, and the spread is most of what
    kills a tip-following strategy.
  * A quoted trigger that is BELOW the market does not get you a cheap fill.
    "ABOVE 380" when the ask is already 420 means you pay 420, not 380. This
    is `max(trigger, ask)` - the one concession, and it is forced.
  * If the stop and the target both fall inside one chain sample, the STOP is
    taken. Assuming the good one first is how backtests invent money.
  * Real costs: brokerage, STT, exchange charges, SEBI fee, stamp duty, GST,
    from trading_bot.costs, on whole lots.

WHAT IS NOT FILTERED, i.e. everything the engine would have refused:
  the regime, the time of day, the strategy, the entry gap, the expected
  value, the distance to level, how many calls are already open, and whether
  the channel's own claimed price was fiction. All of it is taken.

THE ONE UNAVOIDABLE SKIP is a contract the engine never recorded a chain for.
That is missing data, not a decision - MIDCPNIFTY and stock options are not in
TECH_UNDERLYINGS, so nothing can be filled on them. Those are recorded as
skipped WITH their reason, never silently dropped, because a book that quietly
discards the tips it cannot price would flatter whatever is left.

RESOLUTION. The chain is journaled every 5 minutes, so a stop or target that
is touched and left inside one gap is invisible. This book therefore reads
slightly BETTER than reality on stops (you would be filled worse) and slightly
WORSE on spikes. Over a week of calls that is noise next to the spread.

NOT A LIVE PATH. Nothing here places an order. It reads journaled tips and the
recorded chain and writes to its own table, which no part of the engine reads.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from trading_bot.costs import CostRates
from trading_bot.external.chartstop import CHANNEL, CHART, RCAP, rcap_stop
from trading_bot.external.score import Quote

# Index option lot sizes, read from the Angel One scrip master on 2026-12-02
# (instrumenttype OPTIDX, modal lotsize per name). SENSEX also lists an older
# 25-lot series; the live series is 20, which is what the engine's own SENSEX
# fill used (qty 60 = 3 lots). Verify against a contract note before trusting
# these for anything that is not paper.
LOT_SIZES: dict[str, int] = {
    "NIFTY": 65,
    "BANKNIFTY": 30,
    "SENSEX": 20,
    "MIDCPNIFTY": 120,
    "FINNIFTY": 60,
    "BANKEX": 30,
}

# Premium to spend per tip. Whole lots only, so the real outlay lands under
# this; one lot is taken even when it costs more, because refusing a trade for
# being too big would be a filter and this book has none.
DEFAULT_BUDGET_RS = 50_000.0

RATES = CostRates.for_profile("nfo")

# Markers that mean "this trade is over". The channel's own words, parsed in
# external/parse.py. BOOK_PARTIAL and SAFE_BOOK are treated as a full exit:
# modelling a half position would need a size the channel never states, and
# guessing one would put a free parameter in the middle of the measurement.
EXIT_MARKERS: frozenset[str] = frozenset({
    "SL_HIT", "ALL_DONE", "TARGET_1", "TARGET_2", "TARGET_3",
    "SAFE_BOOK", "BOOK_PARTIAL",
})

MECHANICAL, OBEDIENT = "mechanical", "obedient"


@dataclass
class ChannelUpdate:
    """One follow-up message on a call."""

    ts: dt.datetime
    marker: str | None = None
    claimed_price: float | None = None


@dataclass
class PaperTrade:
    """One blind trade, or one recorded refusal to be able to trade."""

    signal_id: int
    posted_at: dt.datetime
    underlying: str
    strike: float
    option_type: str
    exit_mode: str = MECHANICAL
    stop_source: str = CHANNEL
    expiry: dt.date | None = None
    lot_size: int | None = None
    lots: int = 0
    quantity: int = 0
    entry_ts: dt.datetime | None = None
    entry_price: float | None = None
    exit_ts: dt.datetime | None = None
    exit_price: float | None = None
    exit_reason: str | None = None
    gross_pnl: float | None = None
    costs: float | None = None
    net_pnl: float | None = None
    return_pct: float | None = None
    holding_minutes: float | None = None
    stop_loss: float | None = None
    target: float | None = None
    samples: int = 0
    skipped: str | None = None
    notes: dict = field(default_factory=dict)

    @property
    def taken(self) -> bool:
        return self.skipped is None and self.net_pnl is not None


def lot_size_for(underlying: str) -> int | None:
    return LOT_SIZES.get(underlying.upper())


def size_it(entry: float, lot: int, budget: float = DEFAULT_BUDGET_RS) -> int:
    """Whole lots that fit the budget, floor 1. Never 0 - a tip too expensive
    to size properly is still taken, at one lot, and the P&L carries it."""
    if entry <= 0 or lot <= 0:
        return 0
    return max(1, int(budget // (entry * lot)))


def entry_for(trigger: float | None, ask: float) -> float:
    """The fill. You buy at the ask, and a trigger quoted below the market does
    not get you a cheaper one.

    Shared so the chart stop is translated from the SAME entry the book fills
    at. Recomputing it at the call site would let the two drift apart, and a
    stop measured from a different entry than the trade is a silent error that
    looks like a result.
    """
    return max(trigger, ask) if trigger is not None else ask


def _walk(entry: float, quotes: list[Quote], stop_loss: float | None,
          target: float | None) -> tuple[Quote, float, str]:
    """Forward walk to the first exit. Returns (quote, price, reason).

    The stop is checked FIRST within each sample. A 5-minute bar that touched
    both is a bar whose order is unknown, and crediting the target would be
    the single easiest way to fabricate an edge here.

    Exit prices never flatter the book: on a stop you get the worse of the
    stop level and the bid on screen (a gap through the stop fills below it),
    and on a target the worse of the target and the bid (a target printed on
    the LTP is not a bid you can sell into).
    """
    for q in quotes:
        if stop_loss is not None and q.ltp <= stop_loss:
            return q, min(stop_loss, q.bid), "STOP_LOSS"
        if target is not None and q.ltp >= target:
            return q, min(target, q.bid), "TARGET"
    last = quotes[-1]
    return last, last.bid, "HORIZON"


def _walk_obedient(quotes: list[Quote], updates: list[ChannelUpdate],
                   after: dt.datetime) -> tuple[Quote, float, str, dict]:
    """Exit when the channel SAYS to, at the chain price when it said it.

    This is full obedience: the stop and target the call was posted with are
    ignored, because a member following the running commentary does not act on
    them - they act on "SL gone" and "all targets done". The two policies are
    different strategies over identical entries, which is the comparison.

    The fill is the BID on the first chain sample at or after the message, NOT
    the price the message claimed. The channel printed a price above anything
    the chain ever showed in 43% of its calls, so taking its claim as a fill
    would be scoring the channel's marketing rather than its trading. Both are
    recorded so the gap is visible per trade.
    """
    notes: dict = {}
    for u in updates:
        if u.marker not in EXIT_MARKERS or u.ts <= after:
            continue
        at = next((q for q in quotes if q.ts >= u.ts), None)
        if at is None:
            # The instruction landed after the chain stopped being recorded
            # for this contract - mark out at the last sample instead of
            # pretending the exit happened at a price nobody saw.
            notes["exit_said_after_last_sample"] = u.marker
            break
        notes["channel_said"] = u.marker
        notes["said_at"] = u.ts.isoformat()
        if u.claimed_price is not None:
            notes["channel_claimed_price"] = u.claimed_price
            notes["filled_vs_claimed_pct"] = round(
                (at.bid - u.claimed_price) / u.claimed_price * 100.0, 2)
        return at, at.bid, f"SAID_{u.marker}", notes
    last = quotes[-1]
    notes.setdefault("channel_never_said_exit", True)
    return last, last.bid, "HORIZON", notes


def paper_trade(
    *,
    signal_id: int,
    posted_at: dt.datetime,
    underlying: str,
    strike: float,
    option_type: str,
    trigger: float | None,
    stop_loss: float | None,
    targets: list[float],
    quotes: list[Quote],
    expiry: dt.date | None = None,
    exit_mode: str = MECHANICAL,
    stop_source: str = CHANNEL,
    chart_premium_stop: float | None = None,
    chart_notes: dict | None = None,
    rcap_rr: float = 1.0,
    updates: list[ChannelUpdate] | None = None,
    budget: float = DEFAULT_BUDGET_RS,
    rates: CostRates = RATES,
) -> PaperTrade:
    """Take one tip at face value. `quotes` must already be the right contract,
    ordered by time, starting at or after `posted_at`.

    `stop_source` picks WHERE the stop comes from - the channel's posted level,
    one derived from the target (rcap), or one read off the underlying's chart
    (chart, computed by external.chartstop and passed in as a premium level).
    Entries, sizing and costs are identical across all three, so a difference
    in the result is a difference in the stop and nothing else.
    """
    t = PaperTrade(signal_id=signal_id, posted_at=posted_at, underlying=underlying,
                   strike=strike, option_type=option_type, expiry=expiry,
                   exit_mode=exit_mode, stop_source=stop_source, samples=len(quotes),
                   stop_loss=stop_loss)

    lot = lot_size_for(underlying)
    if lot is None:
        t.skipped = "no_lot_size_known"
        return t
    t.lot_size = lot

    if not quotes:
        # Missing data, not a judgment. The engine records a chain only for
        # TECH_UNDERLYINGS, so anything else cannot be priced at all.
        t.skipped = "no_chain_data"
        return t

    first = quotes[0]
    entry = entry_for(trigger, first.ask)
    if entry <= 0:
        t.skipped = "no_tradeable_ask"
        return t
    if trigger is not None and first.ask > trigger:
        t.notes["entry_was_already_gone"] = True
        t.notes["entry_gap_pct"] = round((first.ask - trigger) / trigger * 100.0, 2)

    # The channel's "book at target 1" is the rule being tested, so target 1 is
    # the target - EXCEPT when it sits below the price you can actually pay,
    # which happens when the quoted entry was stale. Booking there would be an
    # instant guaranteed loss nobody would take, so the first target above the
    # entry is used and the substitution is recorded.
    usable = [float(x) for x in targets if float(x) > entry]
    target = usable[0] if usable else None
    if targets and target is None:
        t.notes["every_target_below_entry"] = True
    elif targets and target != float(targets[0]):
        t.notes["target_1_below_entry"] = True
    t.target = target

    # Where the stop comes from. The channel's own level is the default and
    # the thing being tested against; the alternatives REPLACE it, and the
    # level they replaced is kept in notes so any row can be audited back to
    # what the channel actually posted.
    if stop_source == RCAP:
        t.notes["channel_stop_was"] = stop_loss
        stop_loss = rcap_stop(entry, target, rcap_rr)
        t.notes["rcap_rr"] = rcap_rr
        if stop_loss is None:
            # No target to derive from. This is the call shape the blind book
            # sized largest and could never exit, so it is recorded, not hidden.
            t.notes["no_target_for_rcap"] = True
    elif stop_source == CHART:
        t.notes["channel_stop_was"] = stop_loss
        # The chart stop's provenance travels WITH the row - which swing it
        # anchored to, the ATR at the time, whether a clamp or the gamma
        # vertex bound. Printing it to a console and storing only the number
        # would leave every chart row unauditable after the run.
        if chart_notes:
            t.notes.update({f"chart_{k}": v for k, v in chart_notes.items()})
        stop_loss = chart_premium_stop
        if stop_loss is None:
            t.notes["no_chart_stop"] = True
        elif stop_loss >= entry:
            # A structural stop at or above the fill is not a stop. It happens
            # when the entry was already gone and we paid well past the chart's
            # reference, so there is no room left between fill and invalidation.
            t.notes["chart_stop_above_entry"] = round(stop_loss, 2)
            stop_loss = None
    t.stop_loss = stop_loss

    t.lots = size_it(entry, lot, budget)
    t.quantity = t.lots * lot
    if t.quantity <= 0:
        t.skipped = "unsizeable"
        return t

    if exit_mode == OBEDIENT:
        q, exit_px, reason, extra = _walk_obedient(quotes, updates or [], first.ts)
        t.notes.update(extra)
    else:
        q, exit_px, reason = _walk(entry, quotes, stop_loss, target)
    if exit_px is None or exit_px <= 0:
        # A bid of zero is a contract nobody is buying. Exiting at 0 is the
        # honest answer for a dead option, so this only guards bad data.
        exit_px = max(exit_px or 0.0, 0.0)

    t.entry_ts, t.entry_price = first.ts, round(entry, 2)
    t.exit_ts, t.exit_price, t.exit_reason = q.ts, round(exit_px, 2), reason
    t.gross_pnl = round((exit_px - entry) * t.quantity, 2)
    t.costs = round(rates.option_cost(entry, exit_px, t.quantity), 2)
    t.net_pnl = round(t.gross_pnl - t.costs, 2)
    t.return_pct = round(t.net_pnl / (entry * t.quantity) * 100.0, 3)
    t.holding_minutes = round((q.ts - first.ts).total_seconds() / 60.0, 1)
    return t


def summarise(trades: list[PaperTrade]) -> dict:
    """The ledger in rupees. Deliberately includes the skips, because a book
    that only reports the tips it could price is not a book."""
    taken = [t for t in trades if t.taken]
    skips: dict[str, int] = {}
    for t in trades:
        if not t.taken:
            skips[t.skipped or "unknown"] = skips.get(t.skipped or "unknown", 0) + 1
    out: dict = {"tips_seen": len(trades), "trades_taken": len(taken), "skipped": skips}
    if not taken:
        return out

    nets = [t.net_pnl for t in taken]
    wins = [n for n in nets if n > 0]
    losses = [n for n in nets if n <= 0]
    out.update({
        "net_pnl_rs": round(sum(nets), 2),
        "gross_pnl_rs": round(sum(t.gross_pnl for t in taken), 2),
        "costs_rs": round(sum(t.costs for t in taken), 2),
        "capital_deployed_rs": round(sum(t.entry_price * t.quantity for t in taken), 2),
        "win_rate_pct": round(100.0 * len(wins) / len(taken), 1),
        "avg_win_rs": round(sum(wins) / len(wins), 2) if wins else None,
        "avg_loss_rs": round(sum(losses) / len(losses), 2) if losses else None,
        "best_rs": round(max(nets), 2),
        "worst_rs": round(min(nets), 2),
        "mean_return_pct": round(sum(t.return_pct for t in taken) / len(taken), 3),
        "exits": _counts(t.exit_reason for t in taken),
        "by_underlying": _counts(t.underlying for t in taken),
        "median_holding_minutes": sorted(t.holding_minutes for t in taken)[len(taken) // 2],
    })
    # Profit factor is the one number that survives a changing trade count.
    gross_win, gross_loss = sum(wins), -sum(losses)
    out["profit_factor"] = round(gross_win / gross_loss, 3) if gross_loss else None
    return out


def _counts(values) -> dict[str, int]:
    out: dict[str, int] = {}
    for v in values:
        out[str(v)] = out.get(str(v), 0) + 1
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


def by_day(trades: list[PaperTrade]) -> dict[str, dict]:
    """One row per session, so a week reads as a week and not as one average.
    A single good day carrying the whole total is the thing to look for."""
    days: dict[str, list[PaperTrade]] = {}
    for t in trades:
        if t.taken:
            days.setdefault(t.posted_at.date().isoformat(), []).append(t)
    return {
        d: {"trades": len(ts),
            "net_pnl_rs": round(sum(x.net_pnl for x in ts), 2),
            "wins": sum(1 for x in ts if x.net_pnl > 0)}
        for d, ts in sorted(days.items())
    }
