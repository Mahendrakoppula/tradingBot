"""Postgres persistence for logged tips, and the chain lookup used to score them.

Writes are idempotent on (source, msg_id): re-running a backfill over the same
window cannot duplicate a call or double-count a claimed price.
"""
from __future__ import annotations

import datetime as dt

from trading_bot.external.parse import Call, Update
from trading_bot.external.score import Quote, Score


def ensure_schema(db) -> list[int]:
    """Apply any missing migrations (v2 adds the external_* tables)."""
    return db.migrate()


def insert_call(db, source: str, msg_id: int, posted_at: dt.datetime, call: Call) -> int | None:
    """Insert a call; returns its id, or None if this message was already stored."""
    row = db.conn.execute(
        """
        INSERT INTO external_signals
          (source, msg_id, posted_at, underlying, strike, option_type, month, expiry_day,
           side, trigger_price, trigger_kind, stop_loss, targets, label, positional, raw)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (source, msg_id) DO NOTHING
        RETURNING id
        """,
        (source, msg_id, posted_at, call.underlying, call.strike, call.option_type,
         call.month, call.expiry_day, call.side, call.trigger, call.trigger_kind,
         call.stop_loss, call.targets, call.label, call.positional, call.raw),
    ).fetchone()
    return row["id"] if row else None


def complete_call(db, signal_id: int, stop_loss: float | None, targets: list[float]) -> None:
    """Fill in a stop/targets that arrived in a later message.

    COALESCE, never overwrite: the channel repeats the call header on every
    price print, and a repeat must not blank out details already captured.
    """
    db.conn.execute(
        """
        UPDATE external_signals
           SET stop_loss = COALESCE(stop_loss, %s),
               targets   = CASE WHEN cardinality(targets) = 0 THEN %s ELSE targets END
         WHERE id = %s
        """,
        (stop_loss, targets or [], signal_id),
    )


def insert_update(db, source: str, msg_id: int, posted_at: dt.datetime,
                  update: Update, signal_id: int | None) -> None:
    db.conn.execute(
        """
        INSERT INTO external_signal_updates
          (signal_id, source, msg_id, posted_at, claimed_price, marker, raw)
        VALUES (%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (source, msg_id) DO NOTHING
        """,
        (signal_id, source, msg_id, posted_at, update.claimed_price, update.marker, update.raw),
    )


def last_msg_id(db, source: str) -> int:
    row = db.conn.execute(
        "SELECT COALESCE(MAX(m), 0) AS m FROM ("
        "  SELECT MAX(msg_id) AS m FROM external_signals WHERE source = %s"
        "  UNION ALL SELECT MAX(msg_id) FROM external_signal_updates WHERE source = %s) t",
        (source, source),
    ).fetchone()
    return int(row["m"] or 0)


def open_calls(db, source: str, underlying: str, strike: float, option_type: str,
               since: dt.datetime) -> list[dict]:
    """Recent calls on one contract, newest first - used to attach an update
    that did not quote its parent message."""
    return db.conn.execute(
        """
        SELECT id, posted_at FROM external_signals
         WHERE source = %s AND underlying = %s AND strike = %s AND option_type = %s
           AND posted_at >= %s
         ORDER BY posted_at DESC LIMIT 5
        """,
        (source, underlying, strike, option_type, since),
    ).fetchall()


def signal_id_for_msg(db, source: str, msg_id: int) -> int | None:
    row = db.conn.execute(
        "SELECT id FROM external_signals WHERE source = %s AND msg_id = %s", (source, msg_id)
    ).fetchone()
    if row:
        return row["id"]
    row = db.conn.execute(
        "SELECT signal_id FROM external_signal_updates WHERE source = %s AND msg_id = %s",
        (source, msg_id),
    ).fetchone()
    return row["signal_id"] if row else None


def unscored_calls(db, source: str | None = None, limit: int = 500) -> list[dict]:
    return db.conn.execute(
        """
        SELECT s.* FROM external_signals s
         -- ::text is load-bearing: with a NULL parameter and no cast Postgres
         -- cannot infer the type and raises IndeterminateDatatype.
         WHERE (%s::text IS NULL OR s.source = %s::text)
         ORDER BY s.posted_at
         LIMIT %s
        """,
        (source, source, limit),
    ).fetchall()


def nearest_expiry(db, underlying: str, on_date: dt.date, month: str | None,
                   day: int | None = None) -> dt.date | None:
    """The series a call refers to.

    A bare call means the nearest weekly. A call naming a month
    ("BANKNIFTY DEC") means that month's series, for which the LAST expiry on
    or after the date is the right one. A call naming a DAY ("12TH NOV") means
    that exact weekly - and returns None rather than falling back, because
    silently scoring the monthly instead would measure a different contract
    and report it as this one.
    """
    if day is not None:
        row = db.conn.execute(
            """
            SELECT MIN(expiry) AS e FROM option_chain_snapshots
             WHERE underlying = %s AND ts::date = %s
               AND EXTRACT(DAY FROM expiry) = %s AND expiry >= %s
            """ + (" AND to_char(expiry, 'MON') = %s" if month else ""),
            (underlying, on_date, day, on_date) + ((month.upper(),) if month else ()),
        ).fetchone()
        return row["e"] if row and row["e"] else None
    if month:
        row = db.conn.execute(
            """
            SELECT MAX(expiry) AS e FROM option_chain_snapshots
             WHERE underlying = %s AND ts::date = %s
               AND to_char(expiry, 'MON') = %s AND expiry >= %s
            """,
            (underlying, on_date, month.upper(), on_date),
        ).fetchone()
    else:
        row = db.conn.execute(
            """
            SELECT MIN(expiry) AS e FROM option_chain_snapshots
             WHERE underlying = %s AND ts::date = %s AND expiry >= %s
            """,
            (underlying, on_date, on_date),
        ).fetchone()
    return row["e"] if row and row["e"] else None


def quotes_after(db, underlying: str, strike: float, option_type: str,
                 expiry: dt.date, start: dt.datetime, end: dt.datetime) -> list[Quote]:
    rows = db.conn.execute(
        """
        SELECT ts, ltp, bid, ask FROM option_chain_snapshots
         WHERE underlying = %s AND strike = %s AND option_type = %s AND expiry = %s
           AND ts >= %s AND ts <= %s
         ORDER BY ts
        """,
        (underlying, strike, option_type, expiry, start, end),
    ).fetchall()
    return [Quote(r["ts"], float(r["ltp"] or 0), float(r["bid"] or 0), float(r["ask"] or 0))
            for r in rows if r["ltp"] is not None]


def claimed_prices(db, signal_id: int) -> list[float]:
    rows = db.conn.execute(
        "SELECT claimed_price FROM external_signal_updates "
        " WHERE signal_id = %s AND claimed_price IS NOT NULL", (signal_id,)
    ).fetchall()
    return [float(r["claimed_price"]) for r in rows]


def save_score(db, score: Score) -> None:
    db.conn.execute(
        """
        INSERT INTO external_signal_scores
          (signal_id, expiry, ltp_at_post, ask_at_post, bid_at_post, entry_gap_pct,
           entry_reachable, actual_max, actual_min, sl_hit_at, targets_hit,
           first_target_at, max_claimed, claim_exceeds_max, realistic_return_pct,
           samples, notes)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (signal_id) DO UPDATE SET
          scored_at = now(), expiry = EXCLUDED.expiry, ltp_at_post = EXCLUDED.ltp_at_post,
          ask_at_post = EXCLUDED.ask_at_post, bid_at_post = EXCLUDED.bid_at_post,
          entry_gap_pct = EXCLUDED.entry_gap_pct, entry_reachable = EXCLUDED.entry_reachable,
          actual_max = EXCLUDED.actual_max, actual_min = EXCLUDED.actual_min,
          sl_hit_at = EXCLUDED.sl_hit_at, targets_hit = EXCLUDED.targets_hit,
          first_target_at = EXCLUDED.first_target_at, max_claimed = EXCLUDED.max_claimed,
          claim_exceeds_max = EXCLUDED.claim_exceeds_max,
          realistic_return_pct = EXCLUDED.realistic_return_pct,
          samples = EXCLUDED.samples, notes = EXCLUDED.notes
        """,
        (score.signal_id, score.expiry, score.ltp_at_post, score.ask_at_post,
         score.bid_at_post, score.entry_gap_pct, score.entry_reachable, score.actual_max,
         score.actual_min, score.sl_hit_at, score.targets_hit, score.first_target_at,
         score.max_claimed, score.claim_exceeds_max, score.realistic_return_pct,
         score.samples, __import__("json").dumps(score.notes)),
    )


def calls_for_paper(db, source: str | None = None, since: dt.date | None = None,
                    limit: int = 1000) -> list[dict]:
    """Every logged call, newest last, optionally from a date onwards.

    No WHERE on the paper table: re-running is an UPSERT, so a day whose chain
    was still being journaled when the book first ran is corrected on the next
    run rather than frozen at whatever was visible then.
    """
    return db.conn.execute(
        """
        SELECT s.* FROM external_signals s
         WHERE (%s::text IS NULL OR s.source = %s::text)
           AND (%s::date IS NULL OR s.posted_at >= %s::date)
         ORDER BY s.posted_at
         LIMIT %s
        """,
        (source, source, since, since, limit),
    ).fetchall()


def save_paper_trade(db, t) -> None:
    """Upsert one blind paper trade, keyed on the tip it came from."""
    db.conn.execute(
        """
        INSERT INTO tip_paper_trades
          (signal_id, exit_mode, stop_source, posted_at, underlying, strike, option_type, expiry,
           lot_size, lots, quantity, entry_ts, entry_price, exit_ts, exit_price,
           exit_reason, stop_loss, target, gross_pnl, costs, net_pnl, return_pct,
           holding_minutes, samples, skipped, notes)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (signal_id, exit_mode, stop_source) DO UPDATE SET
          traded_at = now(), posted_at = EXCLUDED.posted_at,
          underlying = EXCLUDED.underlying, strike = EXCLUDED.strike,
          option_type = EXCLUDED.option_type, expiry = EXCLUDED.expiry,
          lot_size = EXCLUDED.lot_size, lots = EXCLUDED.lots,
          quantity = EXCLUDED.quantity, entry_ts = EXCLUDED.entry_ts,
          entry_price = EXCLUDED.entry_price, exit_ts = EXCLUDED.exit_ts,
          exit_price = EXCLUDED.exit_price, exit_reason = EXCLUDED.exit_reason,
          stop_loss = EXCLUDED.stop_loss, target = EXCLUDED.target,
          gross_pnl = EXCLUDED.gross_pnl, costs = EXCLUDED.costs,
          net_pnl = EXCLUDED.net_pnl, return_pct = EXCLUDED.return_pct,
          holding_minutes = EXCLUDED.holding_minutes, samples = EXCLUDED.samples,
          skipped = EXCLUDED.skipped, notes = EXCLUDED.notes
        """,
        (t.signal_id, t.exit_mode, t.stop_source, t.posted_at, t.underlying, t.strike, t.option_type, t.expiry,
         t.lot_size, t.lots, t.quantity, t.entry_ts, t.entry_price, t.exit_ts,
         t.exit_price, t.exit_reason, t.stop_loss, t.target, t.gross_pnl, t.costs,
         t.net_pnl, t.return_pct, t.holding_minutes, t.samples, t.skipped,
         __import__("json").dumps(t.notes)),
    )


def channel_updates(db, signal_id: int) -> list[dict]:
    """Every follow-up message on a call, in order: the channel's own running
    commentary, including when it declares the trade over."""
    return db.conn.execute(
        """
        SELECT posted_at, marker, claimed_price FROM external_signal_updates
         WHERE signal_id = %s
         ORDER BY posted_at, msg_id
        """,
        (signal_id,),
    ).fetchall()


def paper_ledger(db, since: dt.date | None = None, exit_mode: str | None = None,
                 stop_source: str | None = None) -> list[dict]:
    """The book as stored, for reporting without re-running the replay."""
    return db.conn.execute(
        """
        SELECT p.*, s.raw, s.label FROM tip_paper_trades p
          JOIN external_signals s ON s.id = p.signal_id
         WHERE (%s::date IS NULL OR p.posted_at >= %s::date)
           AND (%s::text IS NULL OR p.exit_mode = %s::text)
           AND (%s::text IS NULL OR p.stop_source = %s::text)
         ORDER BY p.posted_at
        """,
        (since, since, exit_mode, exit_mode, stop_source, stop_source),
    ).fetchall()


def candles_before(db, underlying: str, tf: str, before: dt.datetime,
                   bars: int = 200) -> list[dict]:
    """The underlying's last `bars` candles up to `before`, oldest first.

    The cutoff is deliberately generous - `before` is the tip's own timestamp,
    and excluding the bar that CONTAINS it is chartstop's job, not the
    query's. Doing it here too would hide which layer enforces the rule.
    """
    rows = db.conn.execute(
        """
        SELECT ts, open, high, low, close, volume FROM candles
         WHERE underlying = %s AND tf = %s AND ts <= %s AND complete
         ORDER BY ts DESC LIMIT %s
        """,
        (underlying, tf, before, bars),
    ).fetchall()
    return [{"ts": r["ts"], "open": float(r["open"]), "high": float(r["high"]),
             "low": float(r["low"]), "close": float(r["close"]),
             "volume": int(r["volume"] or 0)} for r in reversed(rows)]


def greeks_at(db, underlying: str, strike: float, option_type: str,
              expiry: dt.date, at: dt.datetime) -> tuple[float | None, float | None]:
    """(delta, gamma) from the first chain row at or after `at`.

    These translate an underlying stop into a premium stop. They are READ, not
    modelled: a delta guessed here would be the whole measurement. Missing
    greeks therefore return (None, None) and the caller records a skip.
    """
    row = db.conn.execute(
        """
        SELECT delta, gamma FROM option_chain_snapshots
         WHERE underlying = %s AND strike = %s AND option_type = %s AND expiry = %s
           AND ts >= %s AND delta IS NOT NULL
         ORDER BY ts LIMIT 1
        """,
        (underlying, strike, option_type, expiry, at),
    ).fetchone()
    if row is None:
        return None, None
    g = row["gamma"]
    return float(row["delta"]), (float(g) if g is not None else None)


def record_seen(db, source: str, rows: list[tuple[int, dt.datetime, dt.datetime]]) -> int:
    """Record when each message was first observed, against its own timestamp.

    DO NOTHING on conflict is the whole point: the first sighting is the
    evidence, and a later pull of the same message must not overwrite it.
    """
    n = 0
    for msg_id, posted_at, seen_at in rows:
        got = db.conn.execute(
            """
            INSERT INTO tip_message_seen (source, msg_id, posted_at, seen_at)
            VALUES (%s,%s,%s,%s)
            ON CONFLICT (source, msg_id) DO NOTHING
            RETURNING msg_id
            """,
            (source, msg_id, posted_at, seen_at),
        ).fetchone()
        n += 1 if got else 0
    return n


def seen_drift(db, limit: int = 20) -> list[dict]:
    """Calls whose first sighting was well after the time stamped on them.

    A large positive drift on a call means it reached us long after it claims
    to have been posted. That is either a slow pull - which the poll interval
    explains - or a message that was edited or inserted after the fact, which
    the poll interval does not.
    """
    return db.conn.execute(
        """
        SELECT s.posted_at, m.seen_at, s.underlying, s.strike, s.option_type,
               EXTRACT(epoch FROM m.seen_at - s.posted_at)::int drift_s
          FROM external_signals s
          JOIN tip_message_seen m ON m.source = s.source AND m.msg_id = s.msg_id
         ORDER BY drift_s DESC
         LIMIT %s
        """,
        (limit,),
    ).fetchall()
