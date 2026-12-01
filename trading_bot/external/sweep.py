"""Replay alternative exit rules over logged tips, on the recorded chain.

The point is NOT to find a rule that looks good. 210 rules over 148 calls will
always produce a winner by luck, so this module is built around that problem:

  * `split_in_out` cuts the calls chronologically. A rule is chosen on the
    first half and reported on the second. The out-of-sample number is the
    only one worth reading.
  * `evaluate` reports how MANY rules beat the baseline out of sample. If a
    third of them do, the best one is noise.
  * Every fill assumption is the pessimistic one (see `apply_rule`).

What is being varied is the EXIT, not the setup. The setups are the channel's,
unchanged, because the measurement said the median call is roughly break-even
and the mean is wrecked by a fat left tail - that is an exit problem, and an
exit problem is the only kind this data can answer.

GRANULARITY: the chain is journaled every 5 minutes per contract, so a stop is
checked at 5-minute marks, not continuously. A real stop would fill somewhere
inside the gap, usually worse. Treat these returns as an upper bound.
"""
from __future__ import annotations

import datetime as dt
import itertools
from dataclasses import dataclass

from trading_bot.external.score import Quote

# Round-trip spread, slippage, brokerage and STT on an index option.
ROUND_TRIP_COST_PCT = 2.0


@dataclass(frozen=True)
class Rule:
    """An exit rule. `None` means "do not use this exit".

    stop_pct / take_pct are percentages of the ENTRY price, not of the index.
    time_stop_min is minutes held before exiting at market.
    """

    stop_pct: float | None = None
    take_pct: float | None = None
    time_stop_min: int | None = None

    def label(self) -> str:
        parts = [
            f"stop {self.stop_pct:g}%" if self.stop_pct else "no stop",
            f"take {self.take_pct:g}%" if self.take_pct else "no take",
            f"{self.time_stop_min}m" if self.time_stop_min else "to EOD",
        ]
        return " / ".join(parts)


@dataclass
class Fill:
    exit_px: float
    reason: str
    held_min: float | None


def apply_rule(entry: float, quotes: list[Quote], rule: Rule,
               short: bool = False) -> Fill | None:
    """Walk the recorded quotes once and return where this rule got out.

    Every assumption here is chosen so it cannot flatter the result:

      * A stop and a take crossed inside the SAME 5-minute bar is scored as the
        STOP. We cannot see the order within the gap, and assuming the good one
        first is how a backtest invents profit it would never have had.
      * A fill is never better than its own level, and never better than the
        side of the book being traded against. A long exits into the BID and a
        short buys back at the ASK, so both pay the spread, both ways.
      * Anything still open at the last sample is closed at that price.

    `short` flips the direction only. A short's stop is the price RISING by
    stop_pct and its take is the price FALLING by take_pct, because the risk
    on a sold option is the opposite of the risk on a bought one.
    """
    if not quotes or entry <= 0:
        return None
    if short:
        # Selling: loss if it rises, profit if it decays.
        stop_px = entry * (1 + rule.stop_pct / 100.0) if rule.stop_pct else None
        take_px = entry * (1 - rule.take_pct / 100.0) if rule.take_pct else None
    else:
        stop_px = entry * (1 - rule.stop_pct / 100.0) if rule.stop_pct else None
        take_px = entry * (1 + rule.take_pct / 100.0) if rule.take_pct else None
    start = quotes[0].ts

    def closing(q: Quote) -> float:
        """The price the position is closed at: a long sells into the bid, a
        short buys back at the ask."""
        return q.ask if short else q.bid

    def worse(level: float, q: Quote) -> float:
        """Never better than the level, never better than the book."""
        return max(level, q.ask) if short else min(level, q.bid)

    for q in quotes:
        held = (q.ts - start).total_seconds() / 60.0
        if rule.time_stop_min is not None and held >= rule.time_stop_min:
            return Fill(exit_px=closing(q), reason="time", held_min=held)
        # Stop is tested before take: see the docstring.
        if stop_px is not None and (q.ltp >= stop_px if short else q.ltp <= stop_px):
            return Fill(exit_px=worse(stop_px, q), reason="stop", held_min=held)
        if take_px is not None and (q.ltp <= take_px if short else q.ltp >= take_px):
            return Fill(exit_px=worse(take_px, q), reason="take", held_min=held)

    last = quotes[-1]
    return Fill(exit_px=closing(last), reason="eod",
                held_min=(last.ts - start).total_seconds() / 60.0)


def net_return_pct(entry: float, exit_px: float,
                   cost_pct: float = ROUND_TRIP_COST_PCT,
                   short: bool = False) -> float:
    """Gross return minus round-trip cost. Net is the only number that decides
    anything, so it is what the sweep ranks on.

    For a short the denominator is the premium RECEIVED. That is the right unit
    for comparing against the buyer of the same contract, but it is not the
    capital at risk: a sold option is margined, and its loss is unbounded while
    this percentage is not. Read it alongside `worst_pct`, never alone.
    """
    if entry <= 0:
        return 0.0
    move = (entry - exit_px) if short else (exit_px - entry)
    return round(move / entry * 100.0 - cost_pct, 3)


@dataclass
class Case:
    """One logged call with the quotes needed to replay it.

    `entry` is the follower's fill (the worse of the quoted trigger and the
    ask). `entry_short` is what a SELLER of the same contract would have
    received at the same moment - the bid, not the ask - so the two sides are
    not mirror images of one price and each pays its own half of the spread.
    """

    signal_id: int
    posted_at: dt.datetime
    entry: float
    quotes: list[Quote]
    entry_short: float | None = None


def default_grid() -> list[Rule]:
    """The rules to try, as three plain hypotheses.

    stop: does capping the left tail help? (the measurement found 11 of 148
          calls worse than -50%, against only 10 better than +20%)
    take: does booking earlier beat the channel's own targets?
    time: does getting out beat holding, given long premium bleeds theta?
    """
    stops = [None, 50.0, 40.0, 30.0, 25.0, 20.0, 15.0]
    takes = [None, 50.0, 30.0, 20.0, 15.0, 10.0]
    times = [None, 180, 120, 60, 30]
    return [Rule(s, t, m) for s, t, m in itertools.product(stops, takes, times)]


def run_rule(cases: list[Case], rule: Rule,
             cost_pct: float = ROUND_TRIP_COST_PCT, short: bool = False) -> dict:
    rets, reasons = [], {"stop": 0, "take": 0, "time": 0, "eod": 0}
    for c in cases:
        entry = (c.entry_short if short else c.entry) or 0.0
        fill = apply_rule(entry, c.quotes, rule, short=short)
        if fill is None:
            continue
        reasons[fill.reason] += 1
        rets.append(net_return_pct(entry, fill.exit_px, cost_pct, short=short))
    if not rets:
        return {"rule": rule.label(), "calls": 0}
    rets.sort()
    wins = [r for r in rets if r > 0]
    return {
        "rule": rule.label(),
        "side": "short" if short else "long",
        "stop_pct": rule.stop_pct,
        "take_pct": rule.take_pct,
        "time_stop_min": rule.time_stop_min,
        "calls": len(rets),
        "mean_net_pct": round(sum(rets) / len(rets), 2),
        "median_net_pct": round(rets[len(rets) // 2], 2),
        "win_rate_pct": round(100.0 * len(wins) / len(rets), 1),
        "worst_pct": round(rets[0], 2),
        "best_pct": round(rets[-1], 2),
        "total_net_pct": round(sum(rets), 1),
        "exits": reasons,
    }


def split_in_out(cases: list[Case]) -> tuple[list[Case], list[Case]]:
    """Chronological half and half. Not random: a strategy is used forward in
    time, so it has to be tested forward in time."""
    ordered = sorted(cases, key=lambda c: c.posted_at)
    cut = len(ordered) // 2
    return ordered[:cut], ordered[cut:]


def evaluate(cases: list[Case], grid: list[Rule] | None = None,
             cost_pct: float = ROUND_TRIP_COST_PCT, short: bool = False) -> dict:
    """Pick the best rule in-sample, then report it out-of-sample.

    Also reports how many rules beat the baseline out of sample, which is the
    number that says whether the winner is signal or luck.
    """
    grid = grid or default_grid()
    in_s, out_s = split_in_out(cases)
    if not in_s or not out_s:
        return {"error": "not enough calls to split"}

    baseline = Rule()  # no stop, no take, hold to the last sample
    in_results = [r for r in (run_rule(in_s, g, cost_pct, short) for g in grid) if r.get("calls")]
    in_results.sort(key=lambda r: r["mean_net_pct"], reverse=True)
    best_label = in_results[0]["rule"]
    best = next(g for g in grid if g.label() == best_label)

    out_base = run_rule(out_s, baseline, cost_pct, short)
    out_best = run_rule(out_s, best, cost_pct, short)
    out_all = [r for r in (run_rule(out_s, g, cost_pct, short) for g in grid) if r.get("calls")]
    beat_out = sum(1 for r in out_all if r["mean_net_pct"] > out_base["mean_net_pct"])
    # Ranking the TEST window by its own outcome is cheating and cannot be
    # traded. It is reported for one reason: it is an upper bound. If even the
    # rule picked with hindsight loses, no exit rule saves these setups, and
    # that is a conclusion rather than a tuning problem.
    out_all.sort(key=lambda r: r["mean_net_pct"], reverse=True)
    ceiling = out_all[0] if out_all else None
    return {
        "side": "short" if short else "long",
        "upper_bound_with_hindsight": {
            "note": ("Best of the grid ranked ON the test window. NOT tradeable - "
                     "it uses the answer. Only meaningful as a ceiling: if this is "
                     "negative, no exit rule in the grid makes these setups work."),
            "rule": ceiling["rule"] if ceiling else None,
            "mean_net_pct": ceiling["mean_net_pct"] if ceiling else None,
            "median_net_pct": ceiling["median_net_pct"] if ceiling else None,
            "win_rate_pct": ceiling["win_rate_pct"] if ceiling else None,
            "rules_with_positive_mean": sum(1 for r in out_all if r["mean_net_pct"] > 0),
        },
        "cost_pct": cost_pct,
        "in_sample": {"calls": len(in_s),
                      "window": [min(c.posted_at for c in in_s).isoformat(),
                                 max(c.posted_at for c in in_s).isoformat()],
                      "baseline": run_rule(in_s, baseline, cost_pct, short),
                      "best": in_results[0],
                      "runners_up": in_results[1:4]},
        "out_of_sample": {"calls": len(out_s),
                          "window": [min(c.posted_at for c in out_s).isoformat(),
                                     max(c.posted_at for c in out_s).isoformat()],
                          "baseline": out_base,
                          "chosen_rule": out_best},
        "rules_tried": len(grid),
        "rules_beating_baseline_out_of_sample": beat_out,
        "honesty_note": (
            "If a large share of the grid beats the baseline out of sample, the "
            "chosen rule is not a discovery - the baseline is just bad. Judge "
            "'chosen_rule' only against 'baseline' in the SAME window."),
        "granularity_note": (
            "Chain journaled every 5 minutes per contract, so stops are checked "
            "at 5-minute marks. A real stop fills inside the gap, usually worse. "
            "These returns are an upper bound."),
    }
