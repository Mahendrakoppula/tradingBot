"""The pull/load split, which is what keeps the Telegram session off the server.

`pull` runs where the session is (a personal machine) and must not need a
database. `load` runs where the option chain is (the server) and must not need
a session. These tests pin both halves, and the round trip between them.
"""
import datetime as dt
import json

import pytest

from trading_bot import external_cli
from trading_bot.external import reader

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

MESSAGES = [
    {"id": 102, "date": dt.datetime(2026, 12, 1, 9, 56, tzinfo=IST),
     "text": "BUY SENSEX 84300 PE ABOVE 380", "reply_to": None},
    {"id": 103, "date": dt.datetime(2026, 12, 1, 9, 56, tzinfo=IST),
     "text": "SL 330", "reply_to": None},
    {"id": 104, "date": dt.datetime(2026, 12, 1, 9, 56, tzinfo=IST),
     "text": "TARGETS 410...450...500+", "reply_to": None},
    {"id": 105, "date": dt.datetime(2026, 12, 1, 10, 2, tzinfo=IST),
     "text": "408", "reply_to": 102},
]


class Args:
    def __init__(self, **kw):
        self.__dict__.update(kw)


@pytest.fixture
def pulled(tmp_path, monkeypatch):
    monkeypatch.setenv("TIP_TG_CHANNELS", "tipchannel")
    monkeypatch.setattr(reader, "fetch", lambda src, limit=500, min_id=0: list(MESSAGES))
    out = tmp_path / "msgs.jsonl"
    rc = external_cli.cmd_pull(Args(source="tipchannel", limit=500, out=str(out)))
    assert rc == 0
    return out


class TestPull:
    def test_it_writes_one_json_line_per_message(self, pulled):
        lines = pulled.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == len(MESSAGES)
        first = json.loads(lines[0])
        assert first["id"] == 102 and first["source"] == "tipchannel"
        assert first["text"] == "BUY SENSEX 84300 PE ABOVE 380"

    def test_the_timestamp_survives_as_an_offset_aware_value(self, pulled):
        """A naive timestamp here would silently shift every call by 5h30m and
        score it against the wrong part of the session."""
        row = json.loads(pulled.read_text(encoding="utf-8").splitlines()[0])
        back = dt.datetime.fromisoformat(row["date"])
        assert back.utcoffset() == dt.timedelta(hours=5, minutes=30)
        assert back == MESSAGES[0]["date"]

    def test_the_reply_link_survives(self, pulled):
        """Without reply_to, price prints cannot be attached to their call."""
        rows = [json.loads(l) for l in pulled.read_text(encoding="utf-8").splitlines()]
        assert rows[-1]["reply_to"] == 102

    def test_it_refuses_a_channel_outside_the_allowlist(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TIP_TG_CHANNELS", "tipchannel")
        with pytest.raises(SystemExit) as exc:
            external_cli.cmd_pull(Args(source="private_chat", limit=10,
                                       out=str(tmp_path / "x.jsonl")))
        assert exc.value.code == 2

    def test_it_never_opens_a_database(self, pulled, monkeypatch):
        """The whole point of the split: no database credential where the
        session lives."""
        monkeypatch.setattr(external_cli, "_open",
                            lambda cfg: pytest.fail("pull must not open a database"))
        monkeypatch.setenv("TIP_TG_CHANNELS", "tipchannel")
        monkeypatch.setattr(reader, "fetch", lambda src, limit=500, min_id=0: list(MESSAGES))
        external_cli.cmd_pull(Args(source="tipchannel", limit=500, out=str(pulled)))


class TestLoad:
    def _run(self, path, monkeypatch, seen, sightings=None):
        monkeypatch.setattr(external_cli, "_open", lambda cfg: "db")
        monkeypatch.setattr(external_cli.EngineConfig, "from_env", staticmethod(lambda: None))
        monkeypatch.setattr(external_cli.store, "ensure_schema", lambda db: None)
        monkeypatch.setattr(external_cli.reader, "ingest_messages",
                            lambda db, src, msgs: seen.append((src, msgs)) or {})
        monkeypatch.setattr(external_cli.store, "record_seen",
                            lambda db, src, rows: (sightings is not None
                                                   and sightings.extend(rows)) or len(rows))
        return external_cli.cmd_load(Args(infile=str(path)))

    def test_it_records_when_each_message_was_first_seen(self, pulled, monkeypatch):
        """Loading must pass the sighting through, or live polling records
        nothing a replay could not already work out."""
        seen, sightings = [], []
        assert self._run(pulled, monkeypatch, seen, sightings) == 0
        assert [s[0] for s in sightings] == [102, 103, 104, 105]
        posted, first_seen = sightings[0][1], sightings[0][2]
        assert first_seen >= posted, "a message cannot be seen before it was posted"

    def test_it_ingests_what_pull_wrote(self, pulled, monkeypatch):
        seen = []
        assert self._run(pulled, monkeypatch, seen) == 0
        src, msgs = seen[0]
        assert src == "tipchannel"
        assert [m["id"] for m in msgs] == [102, 103, 104, 105]
        assert msgs[0]["date"] == MESSAGES[0]["date"], "timestamps must round-trip"

    def test_it_sorts_by_id_so_concatenated_pulls_are_safe(self, tmp_path, monkeypatch):
        """ingest_messages needs oldest-first: a split call ("BUY...", then
        "SL 330") loaded out of order loses its stop loss."""
        f = tmp_path / "shuffled.jsonl"
        order = [MESSAGES[3], MESSAGES[1], MESSAGES[0], MESSAGES[2]]
        f.write_text("\n".join(json.dumps(
            {"source": "tipchannel", "id": m["id"], "date": m["date"].isoformat(),
             "text": m["text"], "reply_to": m["reply_to"]}) for m in order), encoding="utf-8")
        seen = []
        self._run(f, monkeypatch, seen)
        assert [m["id"] for m in seen[0][1]] == [102, 103, 104, 105]

    def test_an_empty_file_is_not_an_error(self, tmp_path, monkeypatch):
        f = tmp_path / "empty.jsonl"
        f.write_text("", encoding="utf-8")
        seen = []
        assert self._run(f, monkeypatch, seen) == 0
        assert seen == []

    def test_it_never_needs_a_telegram_session(self, pulled, monkeypatch):
        """load runs on the server, which must not hold an account credential."""
        monkeypatch.delenv("TIP_TG_API_HASH", raising=False)
        monkeypatch.setattr(external_cli.reader, "_client",
                            lambda: pytest.fail("load must not build a Telegram client"))
        seen = []
        assert self._run(pulled, monkeypatch, seen) == 0


class TestOptionalSourceFilterIsCast:
    """`WHERE (%s IS NULL OR col = %s)` with a None parameter makes Postgres
    raise IndeterminateDatatype - it cannot infer the type of a bare NULL
    placeholder. It fails only on the no-source path, which is the default,
    and only against a real server, so no unit test caught it. This pins the
    cast so the footgun cannot come back."""

    def _sql_of(self, fn):
        import inspect
        return inspect.getsource(fn)

    def test_unscored_calls_casts_the_optional_source(self):
        from trading_bot.external import store
        sql = self._sql_of(store.unscored_calls)
        assert "%s::text IS NULL" in sql
        assert "(%s IS NULL" not in sql

    def test_report_casts_the_optional_source(self):
        sql = self._sql_of(external_cli.cmd_report)
        assert "%s::text IS NULL" in sql
        assert "(%s IS NULL" not in sql


class TestSeenAtPlumbing:
    """`seen_at` is the only thing live polling records that a replay cannot.

    It is worth nothing if the first sighting gets overwritten by a later
    pull, or if an old pull without the field fabricates one, so both are
    pinned here.
    """

    def test_pull_writes_the_moment_it_read_each_source(self, tmp_path, monkeypatch):
        import datetime as dt
        import json
        import types

        from trading_bot import external_cli

        monkeypatch.setattr(external_cli.reader, "config",
                            lambda: {"channels": ["-100123"]})
        monkeypatch.setattr(external_cli.reader, "fetch",
                            lambda src, limit, min_id: [
                                {"id": 7, "date": dt.datetime(2026, 12, 2, 10, 0,
                                                              tzinfo=dt.timezone.utc),
                                 "text": "BUY NIFTY 25700 CE", "reply_to": None}])
        out = tmp_path / "msgs.jsonl"
        args = types.SimpleNamespace(source=None, limit=10, out=str(out))
        assert external_cli.cmd_pull(args) == 0

        row = json.loads(out.read_text(encoding="utf-8").strip())
        assert "seen_at" in row
        # a real timestamp, not the channel's own
        assert dt.datetime.fromisoformat(row["seen_at"]).tzinfo is not None
        assert row["seen_at"] != row["date"]

    def test_the_first_sighting_survives_a_later_pull(self):
        """ON CONFLICT DO NOTHING, not DO UPDATE. If a re-pull could rewrite
        seen_at, a backdated message would erase the evidence against it."""
        import pathlib
        sql = pathlib.Path("trading_bot/external/store.py").read_text(encoding="utf-8")
        body = sql.split("def record_seen")[1].split("def ")[0]
        assert "ON CONFLICT (source, msg_id) DO NOTHING" in body
        assert "DO UPDATE" not in body

    def test_a_pull_without_seen_at_claims_nothing(self):
        """Loading an older file must not invent a sighting time."""
        import pathlib
        src = pathlib.Path("trading_bot/external_cli.py").read_text(encoding="utf-8")
        load = src.split("def cmd_load")[1].split("def cmd_backfill")[0]
        assert 'if row.get("seen_at") else None' in load
        assert 'if m["seen_at"]' in load


class TestTheWatcherDeadline:
    """`watch --until` is what lets the box run the watcher under a timer.

    The unit sets Restart=on-failure, so the difference between "exited
    cleanly at 15:40" and "died" decides whether systemd restarts it all
    night. These pin that boundary.
    """

    def test_no_until_means_run_until_stopped(self):
        assert external_cli.watch_deadline(None) is None
        assert external_cli.watch_deadline("") is None

    def test_it_resolves_to_that_time_today_in_ist(self):
        now = dt.datetime(2026, 12, 10, 9, 10, tzinfo=IST)
        got = external_cli.watch_deadline("15:40", now=now)
        assert got == dt.datetime(2026, 12, 10, 15, 40, tzinfo=IST)

    def test_a_bare_hour_is_accepted(self):
        now = dt.datetime(2026, 12, 10, 9, 10, tzinfo=IST)
        assert external_cli.watch_deadline("15", now=now).hour == 15

    def test_a_time_already_past_does_not_roll_to_tomorrow(self):
        """A unit that starts late must stop, not run an extra 24 hours.

        Rolling forward would silently turn a 10-second-late start into a
        watcher polling Telegram through the night, which is exactly the
        surprise the timer is supposed to prevent.
        """
        now = dt.datetime(2026, 12, 10, 16, 0, tzinfo=IST)
        got = external_cli.watch_deadline("15:40", now=now)
        assert got < now
        assert got.day == 10

    def test_the_deadline_is_timezone_aware_so_host_clock_cannot_shift_it(self):
        """The box runs UTC; the deadline is an IST instant regardless."""
        got = external_cli.watch_deadline("15:40", now=dt.datetime(2026, 12, 10, 9, 0, tzinfo=IST))
        assert got.utcoffset() == dt.timedelta(hours=5, minutes=30)
        assert got.astimezone(dt.timezone.utc).hour == 10  # 15:40 IST = 10:10 UTC
