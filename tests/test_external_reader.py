"""Ingestion, driven by the real 2026-12-01 transcript.

The channel's shape is awkward in two specific ways, and both are the point of
these tests:

  1. A call is split across messages - "BUY SENSEX 84300 PE ABOVE 380", then
     "SL 330", then "TARGETS 410...450...500+".
  2. The call header is REPEATED on top of every price print, because each
     print is a reply quoting it. Treating those repeats as new calls would
     turn one trade into eighteen and make any hit-rate meaningless.
"""
import datetime as dt

import pytest

from trading_bot.external import reader

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


class FakeDB:
    """Records what the reader would persist, with the same uniqueness rule as
    Postgres: (source, msg_id) is the primary key for both tables."""

    def __init__(self):
        self.calls = {}      # msg_id -> dict
        self.updates = {}    # msg_id -> dict
        self._next = 1

    # --- the store interface the reader uses -------------------------------
    def insert_call(self, source, msg_id, posted_at, call):
        if msg_id in self.calls:
            return None
        sid = self._next
        self._next += 1
        self.calls[msg_id] = {"id": sid, "posted_at": posted_at, "call": call}
        return sid

    def complete_call(self, signal_id, stop_loss, targets):
        for v in self.calls.values():
            if v["id"] == signal_id:
                if v["call"].stop_loss is None and stop_loss is not None:
                    v["call"].stop_loss = stop_loss
                if not v["call"].targets and targets:
                    v["call"].targets = targets

    def insert_update(self, source, msg_id, posted_at, update, signal_id):
        self.updates.setdefault(msg_id, {"signal_id": signal_id, "update": update})

    def signal_id_for_msg(self, source, msg_id):
        if msg_id in self.calls:
            return self.calls[msg_id]["id"]
        return (self.updates.get(msg_id) or {}).get("signal_id")


@pytest.fixture
def fake(monkeypatch):
    db = FakeDB()
    monkeypatch.setattr(reader.store, "insert_call",
                        lambda d, s, m, p, c: db.insert_call(s, m, p, c))
    monkeypatch.setattr(reader.store, "complete_call",
                        lambda d, sid, sl, t: db.complete_call(sid, sl, t))
    monkeypatch.setattr(reader.store, "insert_update",
                        lambda d, s, m, p, u, sid: db.insert_update(s, m, p, u, sid))
    monkeypatch.setattr(reader.store, "signal_id_for_msg",
                        lambda d, s, m: db.signal_id_for_msg(s, m))
    return db


def _m(i, hh, mm, text, reply_to=None):
    return {"id": i, "date": dt.datetime(2026, 12, 1, hh, mm, tzinfo=IST),
            "text": text, "reply_to": reply_to}


# The 09:56 SENSEX call exactly as it arrived: header, then SL, then targets,
# then price prints that each quote the header.
TRANSCRIPT = [
    _m(101, 9, 51, "SENSEX 84300 PE WATCHLIST"),
    _m(102, 9, 56, "BUY SENSEX 84300 PE ABOVE 380"),
    _m(103, 9, 56, "SL 330"),
    _m(104, 9, 56, "TARGETS 410...450...500+"),
    _m(105, 10, 2, "408", reply_to=102),
    _m(106, 10, 5, "safe book", reply_to=102),
    _m(107, 10, 24, "450", reply_to=102),
    _m(108, 10, 24, "2ND TARGET DONE", reply_to=102),
    _m(109, 10, 31, "500", reply_to=102),
    _m(110, 10, 31, "ALL DONE", reply_to=102),
    _m(111, 10, 39, "Share your profit screenshots to @<promo_handle>"),
]


class TestIngestingTheRealTranscript:
    def test_one_call_not_eighteen(self, fake):
        stats = reader.ingest_messages(None, "chan", TRANSCRIPT)
        assert stats["calls"] == 1, "the repeated header must not create new calls"
        assert len(fake.calls) == 1

    def test_the_watchlist_line_is_not_logged_as_a_call(self, fake):
        reader.ingest_messages(None, "chan", TRANSCRIPT)
        assert 101 not in fake.calls

    def test_the_split_stop_and_targets_are_attached(self, fake):
        reader.ingest_messages(None, "chan", TRANSCRIPT)
        call = fake.calls[102]["call"]
        assert call.stop_loss == 330.0
        assert call.targets == [410.0, 450.0, 500.0]
        assert call.is_complete()

    def test_price_prints_attach_to_the_call_they_quote(self, fake):
        reader.ingest_messages(None, "chan", TRANSCRIPT)
        sid = fake.calls[102]["id"]
        assert fake.updates[105]["signal_id"] == sid
        assert fake.updates[109]["update"].claimed_price == 500.0
        assert fake.updates[110]["update"].marker == "ALL_DONE"

    def test_promotional_noise_is_skipped(self, fake):
        stats = reader.ingest_messages(None, "chan", TRANSCRIPT)
        assert 111 not in fake.updates and stats["skipped"] >= 1

    def test_reingesting_the_same_window_is_idempotent(self, fake):
        """Backfill overlaps are normal; a re-read must not double-count a
        claimed price or the hit rate is inflated on every run."""
        reader.ingest_messages(None, "chan", TRANSCRIPT)
        before = (len(fake.calls), len(fake.updates))
        stats = reader.ingest_messages(None, "chan", TRANSCRIPT)
        assert (len(fake.calls), len(fake.updates)) == before
        assert stats["calls"] == 0, "nothing new on the second pass"


class TestAttachingUpdatesWithoutAQuote:
    def test_a_bare_print_falls_back_to_the_most_recent_call(self, fake):
        msgs = [_m(1, 9, 56, "BUY SENSEX 84300 PE ABOVE 380 SL 330 TARGETS 410...450"),
                _m(2, 10, 2, "408")]
        reader.ingest_messages(None, "chan", msgs)
        assert fake.updates[2]["signal_id"] == fake.calls[1]["id"]

    def test_a_stale_orphan_is_not_attached_to_an_old_call(self, fake):
        """Beyond the orphan window a bare number is noise, not an outcome."""
        msgs = [{"id": 1, "date": dt.datetime(2026, 12, 1, 9, 56, tzinfo=IST),
                 "text": "BUY SENSEX 84300 PE ABOVE 380 SL 330 TARGETS 410", "reply_to": None},
                {"id": 2, "date": dt.datetime(2026, 12, 3, 10, 2, tzinfo=IST),
                 "text": "408", "reply_to": None}]
        reader.ingest_messages(None, "chan", msgs)
        assert fake.updates[2]["signal_id"] is None


class TestDetailWindow:
    def test_a_much_later_sl_line_does_not_complete_an_old_call(self, fake):
        """'SL 330' twenty minutes on is far more likely a new setup than a
        late detail for the previous one."""
        msgs = [_m(1, 9, 56, "BUY SENSEX 84300 PE ABOVE 380"),
                _m(2, 10, 30, "SL 330")]
        reader.ingest_messages(None, "chan", msgs)
        assert fake.calls[1]["call"].stop_loss is None


class TestTheChannelAllowlistIsAGuard:
    """TIP_TG_CHANNELS must bound what can be read, not merely what is parsed.

    The Telethon session can read every chat the account has. If `fetch` would
    accept any `--source` handed to it, one typo or one stray cron argument
    pulls a private conversation into `external_signals`. These tests pin that
    the refusal lives in fetch(), before any network call.
    """

    def test_a_channel_not_in_the_list_is_refused(self, monkeypatch):
        monkeypatch.setenv("TIP_TG_CHANNELS", "tipchannel")
        with pytest.raises(reader.NotAllowed):
            reader.fetch("some_private_chat")

    def test_an_empty_list_reads_nothing_rather_than_everything(self, monkeypatch):
        """Failing open here would be the worst possible default."""
        monkeypatch.setenv("TIP_TG_CHANNELS", "")
        with pytest.raises(reader.NotAllowed):
            reader.fetch("tipchannel")

    @pytest.mark.parametrize("given", ["tipchannel", "@tipchannel", " TipChannel "])
    def test_the_configured_channel_passes_in_the_forms_people_type_it(self, monkeypatch, given):
        """'@name' is how Telegram shows it and how a user will paste it."""
        monkeypatch.setenv("TIP_TG_CHANNELS", "@TipChannel")
        assert reader.check_source(given) == given

    def test_the_guard_runs_before_telethon_is_touched(self, monkeypatch):
        """Refusal must not depend on telethon being installed or logged in."""
        monkeypatch.setenv("TIP_TG_CHANNELS", "tipchannel")
        monkeypatch.setattr(reader, "_client",
                            lambda: pytest.fail("_client must not be reached"))
        with pytest.raises(reader.NotAllowed):
            reader.fetch("other_chat")


class TestNumericChannelIds:
    """A private channel has no @handle, so TIP_TG_CHANNELS holds its numeric
    id. Telethon resolves an int peer but not its string spelling, so passing
    the config value through verbatim would fail to resolve every time."""

    class FakeClient:
        def __init__(self):
            self.peer = "<unset>"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def iter_messages(self, peer, limit=None, min_id=0):
            self.peer = peer
            return []

    def test_a_numeric_id_reaches_telethon_as_an_int(self, monkeypatch):
        monkeypatch.setenv("TIP_TG_CHANNELS", "-1001234567890")
        fake = self.FakeClient()
        monkeypatch.setattr(reader, "_client", lambda: fake)
        reader.fetch("-1001234567890")
        assert fake.peer == -1001234567890
        assert isinstance(fake.peer, int)

    def test_a_username_is_left_as_a_string(self, monkeypatch):
        monkeypatch.setenv("TIP_TG_CHANNELS", "tipchannel")
        fake = self.FakeClient()
        monkeypatch.setattr(reader, "_client", lambda: fake)
        reader.fetch("tipchannel")
        assert fake.peer == "tipchannel"

    def test_a_numeric_id_still_has_to_be_allowlisted(self, monkeypatch):
        monkeypatch.setenv("TIP_TG_CHANNELS", "-1001234567890")
        with pytest.raises(reader.NotAllowed):
            reader.fetch("-1009999999999")
