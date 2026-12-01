"""What would each REJECTED signal have done?

The engine has journaled 700 signals and produced 3 completed trades. Every
gate in the funnel is therefore unvalidated: nothing has ever measured whether
a rejection was correct. That is also why the learning loop has nothing to
learn from - fingerprint statistics need 20 samples per key and there are 3
outcomes in total.

This module turns rejections into measurements. For each signal it picks the
option a follower of that signal would plausibly have bought - the at-the-money
contract in the signal's own direction, at the signal's own timestamp, from the
chain the engine recorded - and replays it forward.

The question it answers is NOT "how much money did we miss". It is:

    do the signals a gate rejected have WORSE outcomes than the ones it let
    through?

If they do, the gate works. If the distributions match, the gate is discarding
signals at random and the engine's selectivity is costing opportunity for
nothing. That is the one question 700 rejections and 3 trades cannot otherwise
answer, and it is the question the 2026-09-29 decision ("stop tuning, collect
data") was waiting on.

DELIBERATELY NOT A LIVE-PATH CHANGE. Nothing here is imported by the engine;
it reads journaled rows and the recorded chain. It cannot alter a decision.

The replay primitives come from trading_bot.external.sweep on purpose rather
than being reimplemented here: using the identical fill assumptions for engine
signals and for third-party tips is what makes the two comparable. Duplicating
them would let the two measurements drift apart silently.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from trading_bot.external.score import Quote
from trading_bot.external.sweep import Rule, apply_rule, net_return_pct

# A signal says "up" or "down"; a follower expresses that with a long option.
_TYPE_FOR = {"up": "CE", "down": "PE"}

# How long a counterfactual intraday trade is held before being closed at the
# last recorded sample. The engine's own setups are intraday.
HORIZON = dt.timedelta(hours=6)

# The rule used for the headline comparison. Not tuned - it is the channel's
# own shape (hold, no take-profit) with a stop, so the number is not the
# product of a search over rules.
DEFAULT_RULE = Rule(stop_pct=25.0, take_pct=None, time_stop_min=None)


@dataclass
class SignalOutcome:
    signal_id: str
    ts: dt.datetime
    stage: str
    status: str
    underlying: str
    direction: str
    option_type: str | None = None
    strike: float | None = None
    expiry: dt.date | None = None
    entry: float | None = None
    exit_px: float | None = None
    exit_reason: str | None = None
    net_pct: float | None = None
    samples: int = 0
    note: str | None = None


def _first_snapshot(db, underlying: str, at: dt.datetime) -> dict | None:
    """The first chain row at or after `at`, for spot and the live expiry."""
    return db.conn.execute(
        """
        SELECT ts, spot, MIN(expiry) AS expiry
          FROM option_chain_snapshots
         WHERE underlying = %s AND ts >= %s AND ts < %s AND expiry >= %s
         GROUP BY ts, spot
         ORDER BY ts
         LIMIT 1
        """,
        (underlying, at, at + dt.timedelta(minutes=30), at.date()),
    ).fetchone()


def _atm_strike(db, underlying: str, option_type: str, expiry: dt.date,
                at: dt.datetime, spot: float) -> float | None:
    """The strike closest to spot that actually has recorded quotes.

    Closest-to-spot rather than a delta target: a delta target would need the
    engine's own selection parameters, and the point here is to measure the
    SIGNAL, not to re-run option selection.
    """
    row = db.conn.execute(
        """
        SELECT strike FROM option_chain_snapshots
         WHERE underlying = %s AND option_type = %s AND expiry = %s
           AND ts >= %s AND ts < %s
         GROUP BY strike
         ORDER BY abs(strike - %s)
         LIMIT 1
        """,
        (underlying, option_type, expiry, at, at + dt.timedelta(minutes=30), spot),
    ).fetchone()
    return float(row["strike"]) if row else None


def _quotes(db, underlying: str, strike: float, option_type: str, expiry: dt.date,
            start: dt.datetime, end: dt.datetime) -> list[Quote]:
    rows = db.conn.execute(
        """
        SELECT ts, ltp, bid, ask FROM option_chain_snapshots
         WHERE underlying = %s AND strike = %s AND option_type = %s AND expiry = %s
           AND ts >= %s AND ts <= %s
         ORDER BY ts
        """,
        (underlying, strike, option_type, expiry, start, end),
    ).fetchall()
    return [Quote(ts=r["ts"], ltp=float(r["ltp"]), bid=float(r["bid"]), ask=float(r["ask"]))
            for r in rows if r["ltp"] is not None and r["bid"] is not None and r["ask"] is not None]


def signal_rows(db, limit: int = 2000) -> list[dict]:
    return db.conn.execute(
        """
        SELECT signal_id::text AS signal_id, ts, stage, status, underlying, direction
          FROM signals
         WHERE direction IN ('up', 'down')
         ORDER BY ts DESC
         LIMIT %s
        """,
        (limit,),
    ).fetchall()


def replay_signal(db, row: dict, rule: Rule = DEFAULT_RULE) -> SignalOutcome:
    out = SignalOutcome(signal_id=row["signal_id"], ts=row["ts"], stage=row["stage"],
                        status=row["status"], underlying=row["underlying"],
                        direction=row["direction"])
    option_type = _TYPE_FOR.get(row["direction"])
    if option_type is None:
        out.note = "direction_not_directional"
        return out
    out.option_type = option_type

    snap = _first_snapshot(db, row["underlying"], row["ts"])
    if snap is None or snap["spot"] is None or snap["expiry"] is None:
        out.note = "no_chain_at_signal"
        return out
    out.expiry = snap["expiry"]

    strike = _atm_strike(db, row["underlying"], option_type, snap["expiry"],
                         row["ts"], float(snap["spot"]))
    if strike is None:
        out.note = "no_strike"
        return out
    out.strike = strike

    quotes = _quotes(db, row["underlying"], strike, option_type, snap["expiry"],
                     row["ts"], row["ts"] + HORIZON)
    out.samples = len(quotes)
    if not quotes:
        out.note = "no_quotes"
        return out

    entry = quotes[0].ask
    fill = apply_rule(entry, quotes, rule)
    if fill is None:
        out.note = "unfillable"
        return out
    out.entry, out.exit_px, out.exit_reason = entry, fill.exit_px, fill.reason
    out.net_pct = net_return_pct(entry, fill.exit_px)
    return out


def by_stage(outcomes: list[SignalOutcome]) -> dict:
    """Group by the stage that rejected the signal.

    The comparison that matters is between stages, not the absolute numbers.
    A gate earns its place only if what it rejected did worse than what it
    passed.
    """
    scored = [o for o in outcomes if o.net_pct is not None]
    groups: dict[str, list[float]] = {}
    for o in scored:
        groups.setdefault(o.stage, []).append(o.net_pct)

    def stat(vals: list[float]) -> dict:
        vals = sorted(vals)
        return {
            "n": len(vals),
            "mean_net_pct": round(sum(vals) / len(vals), 2),
            "median_net_pct": round(vals[len(vals) // 2], 2),
            "win_rate_pct": round(100.0 * sum(1 for v in vals if v > 0) / len(vals), 1),
            "worst_pct": round(vals[0], 2),
            "best_pct": round(vals[-1], 2),
        }

    unscored: dict[str, int] = {}
    for o in outcomes:
        if o.net_pct is None:
            unscored[o.note or "unknown"] = unscored.get(o.note or "unknown", 0) + 1

    return {
        "rule": rule_label(),
        "scored": len(scored),
        "unscored": unscored,
        "all_signals": stat([o.net_pct for o in scored]) if scored else None,
        "by_stage": {k: stat(v) for k, v in sorted(groups.items(), key=lambda kv: -len(kv[1]))},
        "reading": (
            "Compare stages. If the stage that rejected the most signals shows "
            "the same distribution as the rest, that gate is not discriminating "
            "and its selectivity is costing opportunity for nothing."),
        "caveats": (
            "ATM contract at the signal's timestamp, not the engine's own option "
            "selection, so this measures the SIGNAL rather than the trade the "
            "engine would have placed. Chain journaled every 5 minutes, so stops "
            "are checked at 5-minute marks and these returns are an upper bound. "
            "Net of 2% round-trip costs."),
    }


def rule_label(rule: Rule = DEFAULT_RULE) -> str:
    return rule.label()


def main(argv=None) -> int:
    """python -m trading_bot.engine.research.counterfactual [--limit N]"""
    import argparse
    import json

    from trading_bot.engine.config import EngineConfig
    from trading_bot.engine.db.dal import Database

    ap = argparse.ArgumentParser(prog="counterfactual")
    ap.add_argument("--limit", type=int, default=2000)
    ap.add_argument("--stop-pct", type=float, default=DEFAULT_RULE.stop_pct)
    args = ap.parse_args(argv)

    rule = Rule(stop_pct=args.stop_pct, take_pct=None, time_stop_min=None)
    db = Database(EngineConfig.from_env().database_url).connect()
    outcomes = [replay_signal(db, r, rule) for r in signal_rows(db, limit=args.limit)]
    print(json.dumps(by_stage(outcomes), indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
