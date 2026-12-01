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
    def _run(self, path, monkeypatch, seen):
        monkeypatch.setattr(external_cli, "_open", lambda cfg: "db")
        monkeypatch.setattr(external_cli.EngineConfig, "from_env", staticmethod(lambda: None))
        monkeypatch.setattr(external_cli.store, "ensure_schema", lambda db: None)
        monkeypatch.setattr(external_cli.reader, "ingest_messages",
                            lambda db, src, msgs: seen.append((src, msgs)) or {})
        return external_cli.cmd_load(Args(infile=str(path)))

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
