"""Stops for the tip book that come from the chart, not from the tip.

THE QUESTION THIS ANSWERS. The blind book lost Rs.795,522 over 157 tips at a
49.7% win rate. The win rate is a coin, so the loss is entirely in the SHAPE:
targets are posted at +2% to +5% by house rule, while the stops that got hit
ran -20% to -68%. The channel's levels are the suspect. These are the two
alternatives, over identical entries, so the only thing that varies is where
the trade is abandoned:

  RCAP  - the stop is derived from the target. Risk the same distance you
          intend to make: stop = entry - (target - entry) / rr. It is not a
          chart stop at all, and the engine's own spec forbids it outright
          ("Never determine SL from desired R:R", stops.py). It is here as the
          CONTROL: it is the dumbest rule that addresses the measured problem,
          and a chart stop that cannot beat it has earned nothing.

  CHART - the structural stop. The level at which the move that justified the
          trade is wrong: the last fractal-confirmed swing against the trade,
          buffered, clamped to a sane ATR band.

WHY THE STOP GOES ON THE UNDERLYING. A premium chart is the wrong instrument
to read structure from: it is journaled every 5 minutes (not every minute), it
carries an IV component that moves the level without the market moving, and it
decays. The underlying has clean 1m candles for all three indices. So the stop
is placed on the underlying's structure and translated into a premium level
through the delta and gamma RECORDED for that contract at entry - the same
direction of travel the engine uses (stops.build_plan), and the reason the
option stop is a consequence of the market stop rather than the reverse.

NO LOOKAHEAD, and this is the only thing here that can silently fake a good
result. A stop chosen with knowledge of the bar it is about to be judged
against will look excellent and mean nothing. Two guards:

  * `visible_swings(candles, i)` is the repo's existing lookahead guard - a
    swing at index j exists only once its confirming candles have closed by i.
  * `last_closed_index()` excludes the candle CONTAINING the tip. A tip at
    10:17 may use the 10:15 bar only once it has closed at 10:20, which it
    has not, so the newest bar available is 10:10-10:15's predecessor.

Both are tested in tests/test_external_chartstop.py, and the second has a
test that fails loudly if the boundary moves.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from trading_bot.engine.stops import StopParams, _option_at
from trading_bot.engine.structure import visible_swings
from trading_bot.indicators import atr

CHANNEL, RCAP, CHART = "channel", "rcap", "chart"
STOP_SOURCES: tuple[str, ...] = (CHANNEL, RCAP, CHART)

# A CE tip needs the underlying UP, a PE tip needs it DOWN. That is the
# direction the thesis is priced in, and the stop sits on the other side.
DIRECTION_OF: dict[str, str] = {"CE": "up", "PE": "down"}

# The buffer past the swing. A stop exactly ON the level gets taken by the
# wick that tests it, which is not the thesis failing.
SWING_BUFFER_ATR = 0.25

# When no swing has been confirmed yet - the first half hour, mostly - the
# chart still has a volatility read. Recorded separately so the two
# populations never get averaged into one claim.
ATR_FALLBACK = 1.0


@dataclass
class ChartStop:
    """A stop on both price scales, with its own provenance."""

    underlying_stop: float
    underlying_ref: float
    distance: float
    atr: float
    stop_atr: float
    basis: str  # "swing" | "atr_fallback"
    premium_stop: float | None = None
    notes: dict = field(default_factory=dict)


def last_closed_index(candles: list[dict], at: dt.datetime, tf_minutes: int) -> int:
    """Index of the newest candle that had CLOSED by `at`.

    A candle stamped at its open time t covers [t, t+tf). It is closed, and
    therefore usable, only once at >= t + tf. Returns -1 when nothing has
    closed yet.
    """
    last = -1
    for i, c in enumerate(candles):
        ts = c["ts"]
        if ts + dt.timedelta(minutes=tf_minutes) <= at:
            last = i
        else:
            break
    return last


def structural_stop(
    candles: list[dict],
    at: dt.datetime,
    option_type: str,
    *,
    tf_minutes: int = 5,
    atr_period: int = 14,
    params: StopParams | None = None,
    left: int = 3,
    right: int = 3,
) -> ChartStop | None:
    """Where the chart says this trade is wrong, as an underlying level.

    `candles` are the underlying's bars, oldest first; only those closed by
    `at` are read. Returns None when there is not enough chart to measure -
    missing data, never a judgment.
    """
    p = params or StopParams()
    direction = DIRECTION_OF.get(option_type.upper())
    if direction is None:
        return None

    i = last_closed_index(candles, at, tf_minutes)
    if i <= atr_period:
        return None  # ATR's first value is at index `atr_period`
    usable = candles[: i + 1]
    a = atr(usable, atr_period)[i]
    if not a or a <= 0:
        return None

    ref = float(usable[i]["close"])
    notes: dict = {"bars_seen": i + 1, "ref_bar_ts": usable[i]["ts"].isoformat()}

    # The swing on the side the trade can be wrong on: a long CE is wrong
    # below, a long PE is wrong above.
    want = "low" if direction == "up" else "high"
    swings = [s for s in visible_swings(usable, i, left=left, right=right) if s.kind == want]
    beyond = [s for s in swings
              if (s.price < ref if direction == "up" else s.price > ref)]

    if beyond:
        anchor = max(beyond, key=lambda s: s.index)  # the most recent one
        buf = SWING_BUFFER_ATR * a
        stop = anchor.price - buf if direction == "up" else anchor.price + buf
        basis = "swing"
        notes["swing_bar_ts"] = usable[anchor.index]["ts"].isoformat()
        notes["swing_price"] = round(anchor.price, 2)
    else:
        stop = ref - ATR_FALLBACK * a if direction == "up" else ref + ATR_FALLBACK * a
        basis = "atr_fallback"
        notes["no_confirmed_swing"] = True

    dist = abs(ref - stop)
    # Clamp. The minimum is a noise floor; the maximum is the repo's sanity
    # bound, and past it the stop is not structural - but this book has no
    # filter, so it is clamped and recorded rather than refused.
    if dist / a < p.min_stop_atr:
        dist = p.min_stop_atr * a
        notes["widened_to_min_atr"] = p.min_stop_atr
    elif dist / a > p.max_stop_atr:
        dist = p.max_stop_atr * a
        notes["clamped_to_max_atr"] = p.max_stop_atr
    stop = ref - dist if direction == "up" else ref + dist

    return ChartStop(underlying_stop=round(stop, 2), underlying_ref=round(ref, 2),
                     distance=round(dist, 2), atr=round(a, 2),
                     stop_atr=round(dist / a, 3), basis=basis, notes=notes)


def to_premium(cs: ChartStop, option_type: str, entry_premium: float,
               delta: float, gamma: float | None,
               min_distance: float | None = None) -> float | None:
    """Translate the underlying stop into a premium level through the greeks
    recorded for that contract, and write it onto `cs`.

    Returns None when the greeks are missing - the premium stop is then
    unknown, which is missing data and must not be guessed at: a stop
    invented here would be the whole measurement.
    """
    direction = DIRECTION_OF.get(option_type.upper())
    if direction is None or not delta or entry_premium <= 0:
        return None
    adverse = "down" if direction == "up" else "up"

    # MEASURED 2026-12-08. The adverse branch of the delta/gamma expansion is
    # a downward parabola in the move: loss = d*m - 0.5*g*m^2. Past its vertex
    # at m = d/g the modelled loss starts SHRINKING, and far enough out it
    # reaches zero - so a wide chart stop on a cheap far-OTM contract (small
    # delta, relatively large gamma) came back with a premium stop exactly
    # equal to the entry. Six trades, and because a stop at the entry is not a
    # stop they were left completely unprotected, costing Rs.182,281:
    #
    #   2026-10-19 NIFTY 22800PE  entry 22.00  -> stop 22.00  -Rs.48,579
    #   2026-10-27 NIFTY 22800CE  entry 20.00  -> stop 20.00  -Rs.49,346
    #   2026-11-26 SENSEX 83900PE entry 55.00  -> stop 55.00  -Rs.49,479
    #
    # The vertex is where a second-order expansion stops saying anything, so
    # the move is capped there. The loss it reports then is the largest the
    # model can validly express (d^2/2g) - an understatement of what a far
    # move really does to the premium, and so a TIGHTER stop than the truth,
    # which is the honest direction to err when the alternative is no stop at
    # all. Capped rows are flagged, because the level is then a limit of the
    # model rather than a reading of the chart.
    move = cs.distance
    g = abs(gamma or 0.0)
    if g > 0:
        vertex = abs(delta) / g
        if move > vertex:
            move = vertex
            cs.notes["move_capped_at_gamma_vertex"] = round(vertex, 1)

    px = _option_at(entry_premium, delta, gamma, move, adverse, direction)

    # MEASURED 2026-12-08, the other half of the same problem. Capping at the
    # vertex keeps the stop below the entry, but on a very low-delta contract
    # the largest loss the model can express is tiny: NIFTY 22800PE, entry
    # 22.00, modelled stop 21.98 - a stop 0.1% wide, which the spread alone
    # takes out. It stopped out instantly for -Rs.24,646, worse than having no
    # stop at all.
    #
    # The floor is the SPREAD, not a tuned percentage. A stop closer to the
    # fill than the bid-ask distance is not a level the market has to reach -
    # it is a level you are already through the moment you buy. Below it the
    # model has nothing to say about this contract, and the row is recorded
    # unprotected rather than carrying a stop that only looks like one.
    if min_distance is not None and (entry_premium - px) < min_distance:
        cs.notes["stop_inside_spread"] = round(entry_premium - px, 2)
        cs.notes["spread_was"] = round(min_distance, 2)
        return None

    cs.premium_stop = round(px, 2)
    cs.notes["premium_risk_pct"] = round((entry_premium - px) / entry_premium * 100.0, 2)
    return cs.premium_stop


def rcap_stop(entry: float, target: float | None, rr: float = 1.0) -> float | None:
    """The control: risk exactly what you intend to make, divided by `rr`.

    None when the call carried no usable target, which is NOT a detail. A tip
    posted with neither a stop nor a target cannot be protected by a rule that
    reads the target, and those are exactly the calls the blind book sized
    largest - cheap premium, maximum lots, nothing to exit on.
    """
    if target is None or entry <= 0 or rr <= 0:
        return None
    reward = target - entry
    if reward <= 0:
        return None
    return round(max(0.05, entry - reward / rr), 2)
