"""Score a logged tip against the option chain the engine actually recorded.

What this measures, and what it deliberately does not:

MEASURED
  * entry gap - what the contract was really trading at (the ASK, since a
    reader buys) at the moment the message was posted, against the entry the
    channel quoted. A negative gap means the quoted entry was already gone.
  * sequencing - whether the stop was touched BEFORE a target. Max and min
    alone cannot answer this, and a call that hits target 1 then stops out is
    not the same trade as one that runs clean.
  * claim integrity - the highest price the channel printed against the
    highest price the chain ever showed.
  * a realistic return, taken at the ask on entry and the bid on exit.

NOT MEASURED
  * anything between two chain samples. The chain refreshes every
    TECH_CHAIN_REFRESH_SECONDS (60s live) but is JOURNALED every 5 minutes, so
    a spike that begins and ends inside one gap is invisible here. A single
    claim above `actual_max` is therefore weak evidence; a consistent pattern
    across many calls is strong evidence, which is the whole reason for
    logging rather than arguing about one trade.
  * costs. `realistic_return_pct` is GROSS. Round-trip spread, slippage,
    brokerage and STT on an index option run roughly 1.5-2.5% of premium, so a
    gross figure under about 2% per trade is a losing strategy in practice.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field


@dataclass
class Quote:
    """One journaled chain row for the scored contract."""

    ts: dt.datetime
    ltp: float
    bid: float
    ask: float


@dataclass
class Score:
    signal_id: int | None = None
    expiry: dt.date | None = None
    ltp_at_post: float | None = None
    bid_at_post: float | None = None
    ask_at_post: float | None = None
    entry_gap_pct: float | None = None
    entry_reachable: bool | None = None
    actual_max: float | None = None
    actual_min: float | None = None
    sl_hit_at: dt.datetime | None = None
    targets_hit: int = 0
    first_target_at: dt.datetime | None = None
    max_claimed: float | None = None
    claim_exceeds_max: bool | None = None
    realistic_return_pct: float | None = None
    samples: int = 0
    notes: dict = field(default_factory=dict)


def _pct(a: float, b: float) -> float:
    return round((a - b) / b * 100.0, 3) if b else 0.0


def score_call(
    *,
    trigger: float | None,
    stop_loss: float | None,
    targets: list[float],
    quotes: list[Quote],
    claimed_prices: list[float] | None = None,
    signal_id: int | None = None,
    expiry: dt.date | None = None,
) -> Score:
    """Score one call. `quotes` must already be filtered to the right contract
    and expiry, and ordered by time, starting at or after the posting time.
    """
    out = Score(signal_id=signal_id, expiry=expiry, samples=len(quotes))
    claimed = [c for c in (claimed_prices or []) if c is not None]
    out.max_claimed = max(claimed) if claimed else None
    if not quotes:
        out.notes["no_chain_data"] = True
        return out

    first = quotes[0]
    out.ltp_at_post, out.bid_at_post, out.ask_at_post = first.ltp, first.bid, first.ask
    out.actual_max = max(q.ltp for q in quotes)
    out.actual_min = min(q.ltp for q in quotes)

    if out.max_claimed is not None:
        out.claim_exceeds_max = out.max_claimed > out.actual_max

    # --- entry ---------------------------------------------------------------
    # A reader buys at the ask. "ABOVE 380" means enter once it trades through
    # 380, so the achievable entry is whichever is worse: the quoted trigger or
    # the ask already on screen.
    entry = first.ask
    if trigger is not None:
        out.entry_gap_pct = _pct(first.ask, trigger)
        out.entry_reachable = first.ask <= trigger
        entry = max(trigger, first.ask)

    # --- sequencing ----------------------------------------------------------
    # Walk forward once. The first stop touch ends the trade: targets reached
    # afterwards are not available to anyone who followed the stop.
    hit = 0
    for q in quotes:
        if stop_loss is not None and q.ltp <= stop_loss:
            out.sl_hit_at = q.ts
            break
        while hit < len(targets) and q.ltp >= targets[hit]:
            hit += 1
            if out.first_target_at is None:
                out.first_target_at = q.ts
    out.targets_hit = hit

    # --- a realistic gross return -------------------------------------------
    # Exit at the BID, since a reader sells into it. Following the channel's own
    # "book at target 1" rule; if the stop went first, that is the exit instead.
    if entry:
        if out.sl_hit_at is not None and hit == 0:
            exit_px = stop_loss if stop_loss is not None else first.bid
        elif hit:
            # The channel's target 1 is sometimes BELOW the achievable entry,
            # because the quoted entry was already stale when it was posted
            # (1 Dec BANKNIFTY 64400 CE: "above 1240", target 1300, ask already
            # 1319.95). "Book at target 1" is then an instant loss. Score the
            # first target that is actually above the entry; if none is, the
            # call was unfollowable as written and is flagged, not scored.
            # Only a target that was BOTH reached and above the achievable entry
            # can be an exit. Crediting an unreached target would invent profit.
            usable = [t for t in targets[:hit] if t > entry]
            if not usable:
                out.notes["target_1_below_entry"] = True
                exit_px = quotes[-1].bid
            else:
                if usable[0] != targets[0]:
                    out.notes["target_1_below_entry"] = True
                target_px = usable[0]
                bids_at_or_after = [q.bid for q in quotes if q.ltp >= target_px]
                exit_px = min(target_px, bids_at_or_after[0]) if bids_at_or_after else target_px
        else:
            exit_px = quotes[-1].bid
            out.notes["open_at_last_sample"] = True
        out.realistic_return_pct = _pct(exit_px, entry)
    return out


def summarise(scores: list[Score]) -> dict:
    """Aggregate across calls. Counts are what matter here - a mean return over
    a handful of calls says nothing, but 'how often is a printed price above
    anything that traded' is a property of the channel, not of the sample."""
    scored = [s for s in scores if s.samples]
    inflated = [s for s in scored if s.claim_exceeds_max]
    unreachable = [s for s in scored if s.entry_reachable is False]
    returns = [s.realistic_return_pct for s in scored if s.realistic_return_pct is not None]
    gaps = [s.entry_gap_pct for s in scored if s.entry_gap_pct is not None]
    return {
        "calls": len(scores),
        "scoreable": len(scored),
        "no_chain_data": len(scores) - len(scored),
        "entry_already_gone": len(unreachable),
        "entry_already_gone_pct": round(100.0 * len(unreachable) / len(scored), 1) if scored else None,
        "median_entry_gap_pct": round(sorted(gaps)[len(gaps) // 2], 3) if gaps else None,
        "claimed_above_actual_max": len(inflated),
        "claimed_above_actual_max_pct": round(100.0 * len(inflated) / len(scored), 1) if scored else None,
        "stopped_out": sum(1 for s in scored if s.sl_hit_at is not None),
        "reached_target_1": sum(1 for s in scored if s.targets_hit >= 1),
        "mean_gross_return_pct": round(sum(returns) / len(returns), 3) if returns else None,
        "total_gross_return_pct": round(sum(returns), 3) if returns else None,
        "costs_note": "GROSS. Round-trip costs on an index option run ~1.5-2.5% of premium.",
    }
