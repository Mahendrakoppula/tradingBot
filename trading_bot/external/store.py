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
