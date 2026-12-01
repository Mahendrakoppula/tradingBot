"""Does a defined-risk vertical spread change the answer?

Everything measured so far - 148 tip calls and 618 engine signals - is a
single long option. All of it loses, and no exit rule rescues it, because a
long option needs direction AND magnitude AND timing while paying theta and
crossing the spread twice. A vertical changes the structure rather than the
signal, which is the only untested variable left in this data.

TWO STRUCTURES, both defined risk:

  DEBIT  buy the signalled strike, sell one further out.
         Costs less than the outright, caps the upside, bleeds less theta.
         Capital at risk = what you paid.

  CREDIT sell the signalled strike, buy one further out.
         Collects premium with a BOUNDED loss, unlike the naked short
         measured earlier whose worst case was -400% of the credit.
         Capital at risk = width - credit.

HOW IT IS MODELLED. The two legs are collapsed into one synthetic instrument:

    ask_spread = ask(near) - bid(far)      # what you pay to open a debit
    bid_spread = bid(near) - ask(far)      # what you receive to open a credit
    ltp_spread = ltp(near) - ltp(far)      # the mark the rules trigger on

A debit spread is then a LONG position in that instrument and a credit spread
is a SHORT one, so `sweep.apply_rule` - already tested, already pessimistic -
does the exit logic unchanged. Both legs pay their own side of the book, both
ways, which is the main reason spreads disappoint in practice.

THE DENOMINATOR IS CAPITAL AT RISK, not premium. The earlier naked-short
measurement used premium received, which flattered it: a sold option's loss is
unbounded while that percentage is not. Here both structures are divided by
the most that can actually be lost, so a debit and a credit spread are
directly comparable to each other and to money.

NOT A LIVE-PATH CHANGE. Reads journaled rows and the recorded chain.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from trading_bot.engine.research.counterfactual import (
    HORIZON, _atm_strike, _first_snapshot, _TYPE_FOR, session_phase, signal_rows,
)
from trading_bot.external.score import Quote
from trading_bot.external.sweep import ROUND_TRIP_COST_PCT, Rule, apply_rule

# Both legs cross the book, so the round trip is paid twice over.
SPREAD_COST_PCT = 2.0 * ROUND_TRIP_COST_PCT


@dataclass
class SpreadOutcome:
    signal_id: str
    ts: dt.datetime
    stage: str
    underlying: str
    direction: str
    structure: str                  # "debit" | "credit"
    width_steps: int
    near: float | None = None
    far: float | None = None
    width: float | None = None
    entry: float | None = None      # paid (debit) or received (credit)
    exit_px: float | None = None
    capital_at_risk: float | None = None
    exit_reason: str | None = None
    net_pct: float | None = None    # on capital at risk, after costs
    samples: int = 0
    note: str | None = None


def strike_step(db, underlying: str, expiry: dt.date, at: dt.datetime) -> float | None:
    """The gap between adjacent listed strikes, read from the chain itself.

    Hardcoding 50 for NIFTY and 100 for SENSEX would silently produce a
    one-step spread on one index and a two-step spread on another.
    """
    rows = db.conn.execute(
        """
        SELECT DISTINCT strike FROM option_chain_snapshots
         WHERE underlying = %s AND expiry = %s AND ts >= %s AND ts < %s
         ORDER BY strike
        """,
        (underlying, expiry, at, at + dt.timedelta(minutes=30)),
    ).fetchall()
    strikes = [float(r["strike"]) for r in rows]
    if len(strikes) < 3:
        return None
    gaps: dict[float, int] = {}
    for a, b in zip(strikes, strikes[1:]):
        g = round(b - a, 2)
        if g > 0:
            gaps[g] = gaps.get(g, 0) + 1
    return max(gaps, key=lambda g: gaps[g]) if gaps else None


def _leg_quotes(db, underlying: str, strike: float, option_type: str, expiry: dt.date,
                start: dt.datetime, end: dt.datetime) -> dict[dt.datetime, Quote]:
    rows = db.conn.execute(
        """
        SELECT ts, ltp, bid, ask FROM option_chain_snapshots
         WHERE underlying = %s AND strike = %s AND option_type = %s AND expiry = %s
           AND ts >= %s AND ts <= %s
         ORDER BY ts
        """,
        (underlying, strike, option_type, expiry, start, end),
    ).fetchall()
    out: dict[dt.datetime, Quote] = {}
    for r in rows:
        if r["ltp"] is None or r["bid"] is None or r["ask"] is None:
            continue
        out[r["ts"]] = Quote(ts=r["ts"], ltp=float(r["ltp"]),
                             bid=float(r["bid"]), ask=float(r["ask"]))
    return out


def synthesise(near: dict[dt.datetime, Quote], far: dict[dt.datetime, Quote],
               width: float) -> list[Quote]:
    """Collapse two legs into one instrument, keeping only sane timestamps.

    A row is dropped when the two legs disagree enough to produce an
    impossible spread - a negative value, one wider than the strike gap, or a
    bid above the ask. Those come from one leg's quote being stale, and
    keeping them would invent either free money or a loss nobody could take.
    """
    out: list[Quote] = []
    for ts in sorted(set(near) & set(far)):
        n, f = near[ts], far[ts]
        ask_s = n.ask - f.bid     # pay to open a debit
        bid_s = n.bid - f.ask     # receive to open a credit
        ltp_s = n.ltp - f.ltp
        if not (0 < bid_s <= ltp_s <= ask_s < width):
            continue
        out.append(Quote(ts=ts, ltp=ltp_s, bid=bid_s, ask=ask_s))
    return out


def replay_spread(db, row: dict, structure: str, width_steps: int = 2,
                  rule: Rule | None = None,
                  cost_pct: float = SPREAD_COST_PCT) -> SpreadOutcome:
    rule = rule or Rule()
    out = SpreadOutcome(signal_id=row["signal_id"], ts=row["ts"], stage=row["stage"],
                        underlying=row["underlying"], direction=row["direction"],
                        structure=structure, width_steps=width_steps)
    option_type = _TYPE_FOR.get(row["direction"])
    if option_type is None:
        out.note = "direction_not_directional"
        return out

    snap = _first_snapshot(db, row["underlying"], row["ts"])
    if snap is None or snap["spot"] is None or snap["expiry"] is None:
        out.note = "no_chain_at_signal"
        return out
    expiry = snap["expiry"]

    near = _atm_strike(db, row["underlying"], option_type, expiry,
                       row["ts"], float(snap["spot"]))
    step = strike_step(db, row["underlying"], expiry, row["ts"])
    if near is None or step is None:
        out.note = "no_strike_or_step"
        return out
    # Further OUT of the money: up for a call, down for a put.
    far = near + step * width_steps if option_type == "CE" else near - step * width_steps
    out.near, out.far, out.width = near, far, step * width_steps

    end = row["ts"] + HORIZON
    near_q = _leg_quotes(db, row["underlying"], near, option_type, expiry, row["ts"], end)
    far_q = _leg_quotes(db, row["underlying"], far, option_type, expiry, row["ts"], end)
    quotes = synthesise(near_q, far_q, out.width)
    out.samples = len(quotes)
    if not quotes:
        out.note = "no_usable_spread_quotes"
        return out

    short = structure == "credit"
    entry = quotes[0].bid if short else quotes[0].ask
    fill = apply_rule(entry, quotes, rule, short=short)
    if fill is None:
        out.note = "unfillable"
        return out

    # Capital at risk: what you paid (debit), or what the width leaves you
    # exposed to after the credit (credit). Never the premium.
    risk = (out.width - entry) if short else entry
    if risk <= 0:
        out.note = "credit_exceeds_width"
        return out

    move = (entry - fill.exit_px) if short else (fill.exit_px - entry)
    out.entry, out.exit_px, out.exit_reason = entry, fill.exit_px, fill.reason
    out.capital_at_risk = round(risk, 2)
    out.net_pct = round(move / risk * 100.0 - cost_pct, 3)
    return out


def summarise(outcomes: list[SpreadOutcome]) -> dict:
    scored = [o for o in outcomes if o.net_pct is not None]
    unscored: dict[str, int] = {}
    for o in outcomes:
        if o.net_pct is None:
            unscored[o.note or "unknown"] = unscored.get(o.note or "unknown", 0) + 1
    if not scored:
        return {"n": 0, "unscored": unscored}
    vals = sorted(o.net_pct for o in scored)
    return {
        "n": len(vals),
        "unscored": unscored,
        "mean_net_pct": round(sum(vals) / len(vals), 2),
        "median_net_pct": round(vals[len(vals) // 2], 2),
        "win_rate_pct": round(100.0 * sum(1 for v in vals if v > 0) / len(vals), 1),
        "worst_pct": round(vals[0], 2),
        "best_pct": round(vals[-1], 2),
        "mean_capital_at_risk": round(
            sum(o.capital_at_risk for o in scored) / len(scored), 1),
    }


def split_halves(outcomes: list[SpreadOutcome]) -> dict:
    """Chronological split. A structure whose sign flips between halves has
    not shown anything, however good the full-sample number looks."""
    scored = sorted((o for o in outcomes if o.net_pct is not None), key=lambda o: o.ts)
    if len(scored) < 50:
        return {"verdict": "too few to split", "n": len(scored)}
    cut = len(scored) // 2
    a, b = summarise(scored[:cut]), summarise(scored[cut:])
    holds = (a["mean_net_pct"] > 0) == (b["mean_net_pct"] > 0)
    return {"first_half": a, "second_half": b,
            "verdict": ("same sign in both halves" if holds
                        else "DOES NOT HOLD - the sign flips between halves")}


def main(argv=None) -> int:
    """python -m trading_bot.engine.research.spreads [--widths 1,2,4]"""
    import argparse
    import json

    from trading_bot.engine.config import EngineConfig
    from trading_bot.engine.db.dal import Database

    ap = argparse.ArgumentParser(prog="spreads")
    ap.add_argument("--limit", type=int, default=2000)
    ap.add_argument("--widths", default="1,2,4")
    ap.add_argument("--phase", default=None,
                    help="restrict to one session phase, e.g. MORNING")
    args = ap.parse_args(argv)

    db = Database(EngineConfig.from_env().database_url).connect()
    rows = signal_rows(db, limit=args.limit)
    if args.phase:
        rows = [r for r in rows if session_phase(r["ts"]) == args.phase]

    report: dict = {"signals": len(rows), "phase": args.phase or "all",
                    "cost_pct": SPREAD_COST_PCT, "cells": {}}
    for width in [int(w) for w in args.widths.split(",")]:
        for structure in ("debit", "credit"):
            outs = [replay_spread(db, r, structure, width) for r in rows]
            key = f"{structure}_{width}step"
            report["cells"][key] = {**summarise(outs), "split": split_halves(outs)}
    report["reading"] = (
        "Compare each cell's mean and median against the single-option result "
        "(mean +1.2%, median -11.3%, win 34.6%). A spread only earns its extra "
        "leg if it beats that AFTER the doubled round trip, and only if the "
        "split holds.")
    print(json.dumps(report, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
