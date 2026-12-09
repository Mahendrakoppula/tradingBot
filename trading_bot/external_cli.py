"""CLI for logging and scoring third-party tip channels.

    python -m trading_bot.external_cli login                      # once, interactive
    python -m trading_bot.external_cli channels                   # find the channel id
    python -m trading_bot.external_cli pull  --source <chan> --out msgs.jsonl
    python -m trading_bot.external_cli load  --in  msgs.jsonl
    python -m trading_bot.external_cli backfill --source <chan>
    python -m trading_bot.external_cli watch    --source <chan> --interval 60
    python -m trading_bot.external_cli score
    python -m trading_bot.external_cli sweep                       # exit-rule replay
    python -m trading_bot.external_cli papertrade                  # take EVERY tip, blind
    python -m trading_bot.external_cli book                        # the blind book, in rupees
    python -m trading_bot.external_cli report

This never places an order. It records what a channel claimed and compares it
with the option chain the engine recorded at the time.

The commands split along the trust boundary, which is the point:

  * `login` and `pull` need the Telegram session and NOTHING else - no
    database, no credentials. They are meant to run on a personal machine,
    so the session file never sits next to database access.
  * `load`, `score` and `report` need the database and NOT the session. They
    run on the server, where the option chain the engine recorded lives.
  * `backfill` and `watch` need both. Convenient, but only use them somewhere
    you are willing to keep an account credential.

`load` is idempotent on (source, msg_id), so overlapping pulls are safe and
no local cursor has to be kept.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import sys
import time

from trading_bot.engine.config import EngineConfig
from trading_bot.engine.db.dal import Database
from trading_bot.external import chartstop, paper, reader, store, sweep
from trading_bot.external.score import score_call, summarise
from trading_bot.timeutil import IST

# How long after a call to keep looking for its outcome. Intraday calls resolve
# the same session; a POSITIONAL call is explicitly held across days.
# Candle timeframes the structural stop can be read from, and the minutes
# each bar covers - needed to know when a bar has CLOSED, which is what
# keeps the chart stop free of lookahead.
_TF_MINUTES: dict[str, int] = {"1m": 1, "5m": 5, "30m": 30}

INTRADAY_HORIZON = dt.timedelta(hours=7)
POSITIONAL_HORIZON = dt.timedelta(days=5)


def _open(cfg) -> Database:
    return Database(cfg.database_url).connect()


def _sources(args) -> list[str]:
    """Resolve --source against TIP_TG_CHANNELS and fail fast if it is not one.

    reader.fetch() refuses an unlisted chat anyway; catching it here turns a
    repeating "poll failed" in `watch` into a single clear exit.
    """
    chosen = [args.source] if args.source else reader.config()["channels"]
    if not chosen:
        print("no channel given: pass --source or set TIP_TG_CHANNELS", file=sys.stderr)
        raise SystemExit(2)
    for src in chosen:
        try:
            reader.check_source(src)
        except reader.NotAllowed as exc:
            print(exc, file=sys.stderr)
            raise SystemExit(2) from exc
    return chosen


def cmd_login(args) -> int:
    """One-time interactive Telegram login. You enter the code, not this process."""
    client = reader._client()
    print("Telegram will send a login code to your app. Enter it when prompted.")
    with client:
        me = client.get_me()
        print(f"signed in as: {getattr(me, 'username', None) or getattr(me, 'first_name', '?')}")
        print(f"session file: {reader.config()['session']}")
    return 0


def cmd_channels(args) -> int:
    """List the channels and groups this account is in, to fill TIP_TG_CHANNELS.

    Needed because a private channel has no @handle: its numeric id is the
    only stable way to name it, and Telegram's own UI does not show it.

    Deliberately narrow. It lists broadcast channels and groups only - never
    private conversations - prints a title and an id, and reads no message
    content at all. It also runs before the TIP_TG_CHANNELS guard exists,
    which is the one command that has to.

    The output is a list of what you subscribe to. It prints to your console
    and belongs nowhere else; copy the one id you want into the config file.
    """
    client = reader._client()
    rows = 0
    with client:
        for d in client.iter_dialogs():
            e = d.entity
            broadcast = bool(getattr(e, "broadcast", False))
            if not broadcast and not bool(getattr(e, "megagroup", False)):
                continue
            handle = getattr(e, "username", None)
            ident = f"@{handle}" if handle else str(d.id)
            print(f"{'channel' if broadcast else 'group':8} {ident:22} {d.name}")
            rows += 1
    if not rows:
        print("no channels or groups found on this account")
        return 1
    print('\nPut ONE of the identifiers above into TIP_TG_CHANNELS.')
    return 0


def cmd_pull(args) -> int:
    """Fetch raw messages to a file. Needs the session; touches no database.

    Deliberately keeps no cursor: it pulls the last --limit messages every
    time and lets `load` discard what it already has. A cursor here would be
    one more piece of state to lose, for no gain.
    """
    sources = _sources(args)
    out = pathlib.Path(args.out)
    written = 0
    with out.open("w", encoding="utf-8") as fh:
        for src in sources:
            # Stamped per source, at the moment that source was read, so the
            # drift it measures is the feed's and not this loop's.
            seen_at = dt.datetime.now(dt.timezone.utc).isoformat()
            for m in reader.fetch(src, limit=args.limit, min_id=0):
                fh.write(json.dumps({
                    "source": src,
                    "id": m["id"],
                    "date": m["date"].isoformat(),
                    "seen_at": seen_at,
                    "text": m["text"],
                    "reply_to": m["reply_to"],
                }, ensure_ascii=False) + '\n')
                written += 1
    print(f"wrote {written} message(s) from {sources} to {out}")
    return 0


def cmd_load(args) -> int:
    """Ingest a file written by `pull`. Needs the database; no session.

    The `source` label comes from the file rather than being re-checked
    against TIP_TG_CHANNELS: the guard that matters is in reader.fetch, which
    is what decides whose messages get read in the first place. By the time a
    line is here it has already been read, and re-validating a label on the
    server would only add an environment variable that can be forgotten.
    """
    cfg = EngineConfig.from_env()
    db = _open(cfg)
    store.ensure_schema(db)
    by_source: dict[str, list[dict]] = {}
    for line in pathlib.Path(args.infile).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        by_source.setdefault(row["source"], []).append({
            "id": row["id"],
            "date": dt.datetime.fromisoformat(row["date"]),
            # Older pulls predate this field; without one there is nothing
            # honest to record, so the sighting is simply not claimed.
            "seen_at": (dt.datetime.fromisoformat(row["seen_at"])
                        if row.get("seen_at") else None),
            "text": row.get("text") or "",
            "reply_to": row.get("reply_to"),
        })
    if not by_source:
        print("file is empty: nothing to load")
        return 0
    for src, msgs in by_source.items():
        # ingest_messages needs oldest-first; Telegram ids rise with time, so
        # sorting by id also makes concatenated pulls safe to load at once.
        msgs.sort(key=lambda m: m["id"])
        print(f"{src}: {len(msgs)} message(s) -> {reader.ingest_messages(db, src, msgs)}")
        firsts = store.record_seen(
            db, src, [(m["id"], m["date"], m["seen_at"]) for m in msgs if m["seen_at"]])
        if firsts:
            print(f"{src}: {firsts} message(s) sighted for the first time")
    return 0


def cmd_backfill(args) -> int:
    cfg = EngineConfig.from_env()
    db = _open(cfg)
    store.ensure_schema(db)
    sources = _sources(args)
    for src in sources:
        since_id = 0 if args.all else store.last_msg_id(db, src)
        msgs = reader.fetch(src, limit=args.limit, min_id=since_id)
        stats = reader.ingest_messages(db, src, msgs)
        print(f"{src}: fetched={len(msgs)} from_msg_id={since_id} -> {stats}")
    return 0


def watch_deadline(until: str | None, now: dt.datetime | None = None) -> dt.datetime | None:
    """Parse `--until HH:MM` into an IST instant today, or None for forever.

    Returns None when `until` is empty so the watcher runs until killed. A
    time already past today yields a deadline in the past, which the caller
    treats as "stop immediately" rather than rolling to tomorrow: the timer
    owns when a run starts, and silently running an extra 24h because the
    unit started a minute late is exactly the surprise worth avoiding.
    """
    if not until:
        return None
    hh, _, mm = until.partition(":")
    now = now or dt.datetime.now(IST)
    return now.replace(hour=int(hh), minute=int(mm or 0), second=0, microsecond=0)


def cmd_watch(args) -> int:
    cfg = EngineConfig.from_env()
    db = _open(cfg)
    store.ensure_schema(db)
    sources = _sources(args)
    deadline = watch_deadline(getattr(args, "until", None))
    # A clean exit (0) at the deadline is what lets systemd run this under
    # Restart=on-failure: the end of the session is not a failure, so the
    # unit stays stopped until its timer starts it again tomorrow, while a
    # genuine crash still restarts. Killing it on RuntimeMaxSec instead
    # would look like a failure and restart-loop all night.
    horizon = f"until {deadline:%H:%M} IST" if deadline else "until stopped"
    print(f"watching {sources} every {args.interval}s, {horizon}")
    while True:
        if deadline and dt.datetime.now(IST) >= deadline:
            print(f"{dt.datetime.now(IST):%H:%M:%S} reached {deadline:%H:%M} IST - stopping")
            return 0
        for src in sources:
            try:
                msgs = reader.fetch(src, limit=args.limit, min_id=store.last_msg_id(db, src))
                if msgs:
                    print(f"{dt.datetime.now(IST):%H:%M:%S} {src}: {reader.ingest_messages(db, src, msgs)}",
                          flush=True)
            except Exception as exc:  # noqa: BLE001 - a poll failure must not end the watch
                print(f"{dt.datetime.now(IST):%H:%M:%S} {src}: poll failed: {exc!r}",
                      file=sys.stderr, flush=True)
        time.sleep(args.interval)


def cmd_score(args) -> int:
    cfg = EngineConfig.from_env()
    db = _open(cfg)
    store.ensure_schema(db)
    rows = store.unscored_calls(db, args.source, limit=args.limit)
    scored = []
    for r in rows:
        posted = r["posted_at"]
        horizon = POSITIONAL_HORIZON if r["positional"] else INTRADAY_HORIZON
        expiry = store.nearest_expiry(db, r["underlying"], posted.date(), r["month"],
                                      day=r.get("expiry_day"))
        quotes = []
        if expiry is not None:
            quotes = store.quotes_after(db, r["underlying"], float(r["strike"]), r["option_type"],
                                        expiry, posted, posted + horizon)
        s = score_call(
            trigger=float(r["trigger_price"]) if r["trigger_price"] is not None else None,
            stop_loss=float(r["stop_loss"]) if r["stop_loss"] is not None else None,
            targets=[float(t) for t in (r["targets"] or [])],
            quotes=quotes,
            claimed_prices=store.claimed_prices(db, r["id"]),
            signal_id=r["id"],
            expiry=expiry,
        )
        store.save_score(db, s)
        scored.append(s)
    print(f"scored {len(scored)} call(s)")
    print(json.dumps(summarise(scored), indent=2, default=str))
    return 0


def cmd_sweep(args) -> int:
    """Replay alternative exit rules over the logged calls.

    Uses the same pessimistic entry as scoring - the worse of the quoted
    trigger and the ask already on screen - so the only thing being varied is
    the exit. Reports out-of-sample, see trading_bot/external/sweep.py.
    """
    cfg = EngineConfig.from_env()
    db = _open(cfg)
    store.ensure_schema(db)
    cases, skipped = [], {"no_expiry": 0, "no_quotes": 0}
    for r in store.unscored_calls(db, args.source, limit=args.limit):
        posted = r["posted_at"]
        horizon = POSITIONAL_HORIZON if r["positional"] else INTRADAY_HORIZON
        expiry = store.nearest_expiry(db, r["underlying"], posted.date(), r["month"],
                                      day=r.get("expiry_day"))
        if expiry is None:
            skipped["no_expiry"] += 1
            continue
        quotes = store.quotes_after(db, r["underlying"], float(r["strike"]),
                                    r["option_type"], expiry, posted, posted + horizon)
        if not quotes:
            skipped["no_quotes"] += 1
            continue
        trigger = float(r["trigger_price"]) if r["trigger_price"] is not None else None
        entry = max(trigger, quotes[0].ask) if trigger is not None else quotes[0].ask
        cases.append(sweep.Case(signal_id=r["id"], posted_at=posted,
                                entry=entry, quotes=quotes,
                                # a seller receives the bid, never the ask
                                entry_short=quotes[0].bid))
    print(json.dumps({"replayable_calls": len(cases), "skipped": skipped,
                      **sweep.evaluate(cases, cost_pct=args.cost,
                                       short=args.side == "short")},
                     indent=2, default=str))
    return 0


def cmd_report(args) -> int:
    cfg = EngineConfig.from_env()
    db = _open(cfg)
    rows = db.conn.execute(
        """
        SELECT s.posted_at, s.underlying, s.strike, s.option_type, s.label, s.positional,
               s.trigger_price, s.stop_loss, s.targets,
               c.ask_at_post, c.entry_gap_pct, c.entry_reachable, c.actual_max,
               c.max_claimed, c.claim_exceeds_max, c.targets_hit, c.sl_hit_at,
               c.realistic_return_pct, c.samples
          FROM external_signals s
          LEFT JOIN external_signal_scores c ON c.signal_id = s.id
         -- ::text is load-bearing, see store.unscored_calls
         WHERE (%s::text IS NULL OR s.source = %s::text)
         ORDER BY s.posted_at DESC LIMIT %s
        """,
        (args.source, args.source, args.limit),
    ).fetchall()
    if not rows:
        print("no calls logged yet")
        return 0
    head = (f"{'posted':16} {'contract':26} {'entry':>8} {'ask@post':>9} {'gap%':>7} "
            f"{'max':>9} {'claimed':>9} {'T':>2} {'SL':>3} {'ret%':>7}")
    print(head)
    print("-" * len(head))
    for r in rows:
        contract = f"{r['underlying']} {r['strike']:.0f}{r['option_type']}" + (" P" if r["positional"] else "")
        flag = "!" if r["claim_exceeds_max"] else " "
        print(f"{r['posted_at']:%Y-%m-%d %H:%M} {contract:26} "
              f"{(r['trigger_price'] or 0):>8.2f} {(r['ask_at_post'] or 0):>9.2f} "
              f"{(r['entry_gap_pct'] or 0):>7.2f} {(r['actual_max'] or 0):>9.2f} "
              f"{(r['max_claimed'] or 0):>8.2f}{flag} {r['targets_hit'] or 0:>2} "
              f"{'Y' if r['sl_hit_at'] else '-':>3} {(r['realistic_return_pct'] or 0):>7.2f}")
    print("\n! = the channel printed a price above anything the recorded chain showed.")
    print("ret% is GROSS - round-trip costs on an index option run ~1.5-2.5% of premium.")
    return 0


def cmd_papertrade(args) -> int:
    """Take every logged tip blind and write the result to its own book.

    This is the deliberately unfiltered counterpart to `score`. Scoring asks
    "was this call followable"; this asks "what would the account look like if
    you had just done what it said, every time". Re-running is an upsert, so
    the same day can be replayed after more chain data has landed.
    """
    cfg = EngineConfig.from_env()
    db = _open(cfg)
    store.ensure_schema(db)
    since = dt.date.fromisoformat(args.since) if args.since else None
    rows = store.calls_for_paper(db, args.source, since=since, limit=args.limit)

    modes = ([paper.MECHANICAL, paper.OBEDIENT] if args.exit_mode == "both"
             else [args.exit_mode])
    sources = (list(chartstop.STOP_SOURCES) if args.stop_source == "all"
               else [args.stop_source])
    # The obedient policy ignores the posted stop by construction, so pairing
    # it with an alternative stop would score a stop nothing ever reads. It is
    # only ever run on the channel, and the pair is dropped rather than
    # silently producing a duplicate book under a different name.
    plans = [(m, s) for m in modes for s in sources
             if m == paper.MECHANICAL or s == chartstop.CHANNEL]
    books: dict[tuple[str, str], list] = {p: [] for p in plans}
    chart_misses: dict[str, int] = {}
    for r in rows:
        posted = r["posted_at"]
        horizon = POSITIONAL_HORIZON if r["positional"] else INTRADAY_HORIZON
        expiry = store.nearest_expiry(db, r["underlying"], posted.date(), r["month"],
                                      day=r.get("expiry_day"))
        quotes = []
        if expiry is not None:
            quotes = store.quotes_after(db, r["underlying"], float(r["strike"]),
                                        r["option_type"], expiry, posted, posted + horizon)
        updates = [
            paper.ChannelUpdate(
                ts=u["posted_at"], marker=u["marker"],
                claimed_price=(float(u["claimed_price"])
                               if u["claimed_price"] is not None else None))
            for u in store.channel_updates(db, r["id"])
        ]
        # The chart stop is read off the UNDERLYING and translated through the
        # greeks recorded for this contract. Computed once per tip, outside
        # the plan loop, because it depends on neither the exit policy nor
        # anything the book decides - only on the chart up to the tip.
        chart_px, chart_notes = None, None
        if chartstop.CHART in sources and quotes:
            entry_px = paper.entry_for(
                float(r["trigger_price"]) if r["trigger_price"] is not None else None,
                quotes[0].ask)
            cs = chartstop.structural_stop(
                store.candles_before(db, r["underlying"], args.chart_tf, posted,
                                     bars=args.chart_bars),
                posted, r["option_type"], tf_minutes=_TF_MINUTES[args.chart_tf])
            if cs is None:
                chart_misses["no_chart"] = chart_misses.get("no_chart", 0) + 1
            else:
                delta, gamma = store.greeks_at(db, r["underlying"], float(r["strike"]),
                                               r["option_type"], expiry, posted)
                if delta is None:
                    chart_misses["no_greeks"] = chart_misses.get("no_greeks", 0) + 1
                else:
                    # The spread at the fill is the floor on a believable
                    # stop: closer than that and you are through it on entry.
                    chart_px = chartstop.to_premium(
                        cs, r["option_type"], entry_px, delta, gamma,
                        min_distance=max(0.0, quotes[0].ask - quotes[0].bid))
                    chart_notes = dict(cs.notes, basis=cs.basis, atr=cs.atr,
                                       stop_atr=cs.stop_atr,
                                       underlying_stop=cs.underlying_stop)
                    key = f"basis_{cs.basis}" if chart_px is not None else "inside_spread"
                    chart_misses[key] = chart_misses.get(key, 0) + 1

        # Identical entries across every plan - that is what makes the
        # comparison mean anything. Only the stop and the exit differ.
        for mode, source in plans:
            t = paper.paper_trade(
                signal_id=r["id"], posted_at=posted, underlying=r["underlying"],
                strike=float(r["strike"]), option_type=r["option_type"],
                trigger=float(r["trigger_price"]) if r["trigger_price"] is not None else None,
                stop_loss=float(r["stop_loss"]) if r["stop_loss"] is not None else None,
                targets=[float(x) for x in (r["targets"] or [])],
                quotes=quotes, expiry=expiry, exit_mode=mode, stop_source=source,
                chart_premium_stop=chart_px, chart_notes=chart_notes,
                rcap_rr=args.rcap_rr, updates=updates, budget=args.budget,
            )
            store.save_paper_trade(db, t)
            books[(mode, source)].append(t)

    _WHAT = {paper.MECHANICAL: "the posted stop and target",
             paper.OBEDIENT: "exit only when the channel says to"}
    _STOP = {chartstop.CHANNEL: "stop as posted by the channel",
             chartstop.RCAP: f"stop derived from the target at {args.rcap_rr}R",
             chartstop.CHART: f"stop from the underlying's {args.chart_tf} structure"}
    for (mode, source), trades in books.items():
        print(f"\n=== {mode.upper()} / {source.upper()}: {_WHAT[mode]}, {_STOP[source]} ===")
        print(f"took {sum(1 for t in trades if t.taken)} of {len(trades)} tip(s) blind")
        print(json.dumps(paper.summarise(trades), indent=2, default=str))
        print("per day:")
        print(json.dumps(paper.by_day(trades), indent=2, default=str))

    if chart_misses:
        print("\n=== where the chart stop came from ===")
        for k, n in sorted(chart_misses.items(), key=lambda kv: -kv[1]):
            print(f"  {k:18} {n}")

    if len(books) > 1:
        print("\n=== same entries, one row per plan ===")
        for (mode, source), trades in books.items():
            s = paper.summarise(trades)
            print(f"  {mode:11} {source:8} net Rs.{s.get('net_pnl_rs') or 0:>12,.2f}   "
                  f"win {s.get('win_rate_pct') or 0:>5.1f}%   "
                  f"pf {s.get('profit_factor') or 0:.3f}")
        print("\nSame tips, same fills, same costs. The only difference is "
              "where the trade is abandoned.")
    return 0


def cmd_book(args) -> int:
    """Print the blind tip book as stored. Read-only, no replay."""
    cfg = EngineConfig.from_env()
    db = _open(cfg)
    since = dt.date.fromisoformat(args.since) if args.since else None
    rows = store.paper_ledger(db, since=since, exit_mode=args.exit_mode,
                              stop_source=args.stop_source)
    if not rows:
        print("the tip book is empty - run `papertrade` first")
        return 0

    head = (f"{'posted':16} {'contract':24} {'qty':>5} {'entry':>8} {'exit':>8} "
            f"{'why':>10} {'net Rs':>11} {'ret%':>7}")
    print(head)
    print("-" * len(head))
    net = 0.0
    for r in rows:
        contract = f"{r['underlying']} {r['strike']:.0f}{r['option_type']}"
        if r["skipped"]:
            print(f"{r['posted_at']:%Y-%m-%d %H:%M} {contract:24} {'-':>5} "
                  f"{'-':>8} {'-':>8} {r['skipped'][:10]:>10} {'-':>11} {'-':>7}")
            continue
        net += float(r["net_pnl"])
        print(f"{r['posted_at']:%Y-%m-%d %H:%M} {contract:24} {r['quantity']:>5} "
              f"{float(r['entry_price']):>8.2f} {float(r['exit_price']):>8.2f} "
              f"{(r['exit_reason'] or '')[:10]:>10} {float(r['net_pnl']):>11,.2f} "
              f"{float(r['return_pct']):>7.2f}")
    print("-" * len(head))
    print(f"{'NET':>77} {net:>11,.2f}")
    print("\nPaper. Every tip taken at face value, no filtering. Costs included "
          "(brokerage, STT, exchange, SEBI, stamp duty, GST) on whole lots.")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="external_cli")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login")
    sub.add_parser("channels")

    pull = sub.add_parser("pull")
    pull.add_argument("--source", default=None)
    pull.add_argument("--limit", type=int, default=500)
    pull.add_argument("--out", default="tip_messages.jsonl")

    load = sub.add_parser("load")
    load.add_argument("--in", dest="infile", required=True)

    pt = sub.add_parser("papertrade")
    pt.add_argument("--source", default=None)
    pt.add_argument("--limit", type=int, default=1000)
    pt.add_argument("--since", default=None, help="only tips posted on or after YYYY-MM-DD")
    pt.add_argument("--budget", type=float, default=paper.DEFAULT_BUDGET_RS,
                    help="premium to spend per tip, whole lots (default 50000)")
    pt.add_argument("--exit-mode", dest="exit_mode", default="both",
                    choices=(paper.MECHANICAL, paper.OBEDIENT, "both"),
                    help="mechanical = the call's own stop/target; "
                         "obedient = exit only when the channel says to")
    pt.add_argument("--stop-source", dest="stop_source", default=chartstop.CHANNEL,
                    choices=(*chartstop.STOP_SOURCES, "all"),
                    help="channel = the stop as posted; rcap = derived from the "
                         "target; chart = the underlying's structure")
    pt.add_argument("--rcap-rr", dest="rcap_rr", type=float, default=1.0,
                    help="reward:risk for the rcap stop (1.0 = risk what you "
                         "intend to make)")
    pt.add_argument("--chart-tf", dest="chart_tf", default="5m",
                    choices=tuple(_TF_MINUTES),
                    help="underlying timeframe the structural stop is read from")
    pt.add_argument("--chart-bars", dest="chart_bars", type=int, default=200,
                    help="how many bars of history to read before each tip")

    bk = sub.add_parser("book")
    bk.add_argument("--since", default=None, help="only tips posted on or after YYYY-MM-DD")
    bk.add_argument("--exit-mode", dest="exit_mode", default=paper.MECHANICAL,
                    choices=(paper.MECHANICAL, paper.OBEDIENT),
                    help="which exit policy's book to print")
    bk.add_argument("--stop-source", dest="stop_source", default=chartstop.CHANNEL,
                    choices=chartstop.STOP_SOURCES,
                    help="which stop source's book to print")

    sw = sub.add_parser("sweep")
    sw.add_argument("--source", default=None)
    sw.add_argument("--limit", type=int, default=1000)
    sw.add_argument("--side", choices=("long", "short"), default="long",
                    help="long = follow the tip; short = sell the tipped contract")
    sw.add_argument("--cost", type=float, default=sweep.ROUND_TRIP_COST_PCT,
                    help="round-trip cost as %% of premium (default 2.0)")

    for name in ("backfill", "watch", "score", "report"):
        p = sub.add_parser(name)
        p.add_argument("--source", default=None)
        p.add_argument("--limit", type=int, default=500 if name in ("backfill", "watch") else 1000)
        if name == "backfill":
            p.add_argument("--all", action="store_true", help="re-read the whole channel, not just new messages")
        if name == "watch":
            p.add_argument("--interval", type=int, default=60)
            p.add_argument("--until", default=None, metavar="HH:MM",
                           help="exit cleanly at this IST time (default: run until stopped)")
    args = ap.parse_args(argv)
    fn = {"login": cmd_login, "channels": cmd_channels,
          "pull": cmd_pull, "load": cmd_load,
          "backfill": cmd_backfill, "watch": cmd_watch,
          "score": cmd_score, "sweep": cmd_sweep, "report": cmd_report,
          "papertrade": cmd_papertrade, "book": cmd_book}[args.cmd]
    return fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
