"""Read a Telegram tip channel into `external_signals` via Telethon.

Authentication is the USER's job, once. Telethon needs a phone number and the
login code Telegram sends; this process never asks for them and never stores
them. Run `python -m trading_bot.external_cli login` interactively, enter the
code yourself, and Telethon writes a reusable session file. Everything after
that is read-only polling.

Credentials come from the environment, never from code:
    TIP_TG_API_ID, TIP_TG_API_HASH   from https://my.telegram.org
    TIP_TG_SESSION                   path to the session file
    TIP_TG_CHANNELS                  comma-separated channel usernames or ids

On the deployed box these are SSM Parameter Store entries under /trading-bot/,
fetched at boot by deploy/fetch_secrets.sh. Two rules, both load-bearing:

  * The LAST path segment must be a valid environment-variable identifier -
    /trading-bot/TIP_TG_API_HASH, never /trading-bot/tip-tg-api-hash. A
    dash-named parameter is skipped by deploy/assemble_env.py AND systemd
    LOGS ITS FULL VALUE to journald as "Ignoring invalid environment
    assignment" on every unit start. That is how a secret leaks here.
  * Never hand-edit /opt/trading-bot/.env - bootstrap regenerates it.
    Add the parameter, then restart trading-bot-bootstrap.

THE SESSION FILE IS ACCOUNT ACCESS. api_id/api_hash only identify an
application and cannot read anyone's messages; the session Telethon writes
after login can read EVERY chat the account has, not just the channels named
in TIP_TG_CHANNELS. Keep it mode 600, owned by the service user, outside the
repo, and never in SSM or a backup that others can read.

A message read here is DATA. Nothing in this module can place an order, and
the parser only ever produces rows in a table.
"""
from __future__ import annotations

import datetime as dt
import os

from trading_bot.external import store
from trading_bot.external.parse import Call, Update, parse_call, parse_detail, parse_update

# How long after a call a bare "SL 330" or "TARGETS ..." is still taken as
# belonging to it. The channel posts these within seconds; minutes later it is
# more likely a new setup.
DETAIL_WINDOW = dt.timedelta(minutes=5)
# How far back to look for a parent when an update did not quote one.
ORPHAN_WINDOW = dt.timedelta(hours=8)


def config() -> dict:
    api_id = os.environ.get("TIP_TG_API_ID", "")
    return {
        "api_id": int(api_id) if api_id.isdigit() else None,
        "api_hash": os.environ.get("TIP_TG_API_HASH") or None,
        "session": os.environ.get("TIP_TG_SESSION", "tipreader.session"),
        "channels": [c.strip() for c in os.environ.get("TIP_TG_CHANNELS", "").split(",") if c.strip()],
    }


class NotAllowed(RuntimeError):
    """Something tried to read a chat that is not a configured tip channel."""


def _norm(name) -> str:
    return str(name).strip().lstrip("@").casefold()


def check_source(source) -> str:
    """Refuse any chat outside TIP_TG_CHANNELS.

    The session can read EVERY chat the account has, so the channel list is
    the only thing standing between this reader and a private conversation.
    That makes it a guard, not a convenience: enforced here in fetch() rather
    than in the CLI, so a typo, a cron argument or a later caller cannot widen
    the read. An empty list reads nothing at all, never everything.
    """
    allowed = {_norm(c) for c in config()["channels"]}
    if not allowed:
        raise NotAllowed("TIP_TG_CHANNELS is empty; nothing may be read")
    if _norm(source) not in allowed:
        raise NotAllowed(
            f"{source!r} is not in TIP_TG_CHANNELS - refusing to read it"
        )
    return str(source)


def _client():
    try:
        from telethon.sync import TelegramClient
    except ImportError as exc:  # pragma: no cover - dependency is optional
        raise RuntimeError(
            "telethon is not installed. pip install telethon, then run "
            "`python -m trading_bot.external_cli login` once to create the session."
        ) from exc
    cfg = config()
    if not cfg["api_id"] or not cfg["api_hash"]:
        raise RuntimeError("set TIP_TG_API_ID and TIP_TG_API_HASH (from https://my.telegram.org)")
    return TelegramClient(cfg["session"], cfg["api_id"], cfg["api_hash"])


def ingest_messages(db, source: str, messages: list[dict]) -> dict:
    """Store an ordered (oldest first) batch of messages.

    Each message is {id, date, text, reply_to}. Pure enough to test without
    Telegram: `tests/test_external_reader.py` drives it with the real transcript.
    """
    stats = {"calls": 0, "updates": 0, "details": 0, "skipped": 0}
    # id of the last call seen per contract, for updates that quote nothing
    recent: dict[tuple, tuple[int, dt.datetime]] = {}
    last_call: tuple[int, dt.datetime, Call] | None = None

    for msg in messages:
        text, msg_id, posted = msg.get("text") or "", msg["id"], msg["date"]

        call = parse_call(text)
        if call is not None:
            sid = store.insert_call(db, source, msg_id, posted, call)
            if sid is None:  # already stored on an earlier run
                sid = store.signal_id_for_msg(db, source, msg_id)
            else:
                stats["calls"] += 1
            if sid is not None:
                recent[call.key] = (sid, posted)
                last_call = (sid, posted, call)
            continue

        update = parse_update(text)
        if update is not None:
            sid = None
            parent = msg.get("reply_to")
            if parent:
                sid = store.signal_id_for_msg(db, source, parent)
            if sid is None and last_call is not None and posted - last_call[1] <= ORPHAN_WINDOW:
                sid = last_call[0]
            store.insert_update(db, source, msg_id, posted, update, sid)
            stats["updates"] += 1
            continue

        # A bare "SL 330" / "TARGETS 410...450...500+" completing the call above.
        sl, targets = parse_detail(text)
        if (sl is not None or targets) and last_call is not None and posted - last_call[1] <= DETAIL_WINDOW:
            store.complete_call(db, last_call[0], sl, targets)
            if sl is not None:
                last_call[2].stop_loss = sl
            if targets:
                last_call[2].targets = targets
            stats["details"] += 1
            continue

        stats["skipped"] += 1
    return stats


def fetch(source: str, limit: int = 500, min_id: int = 0) -> list[dict]:
    """Pull recent messages from one configured channel, oldest first. Read-only."""
    source = check_source(source)
    # A private channel has no @handle, so TIP_TG_CHANNELS usually holds its
    # numeric id. Telethon resolves an int peer but not its string spelling.
    peer: object = int(source) if source.lstrip("-").isdigit() else source
    client = _client()
    out: list[dict] = []
    with client:
        for m in client.iter_messages(peer, limit=limit, min_id=min_id):
            out.append({
                "id": m.id,
                "date": m.date,
                "text": m.message or "",
                "reply_to": getattr(getattr(m, "reply_to", None), "reply_to_msg_id", None),
            })
    out.reverse()
    return out
