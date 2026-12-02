"""Journaling the chain between 5m closes.

Measured 2026-12-02: every one of 54 consecutive chain gaps was exactly 300s,
so a stop touched and left inside a gap was invisible to every replay - and
the engine's own exit fills were judged against data up to 5 minutes stale.
The cache was already refreshing every 60s and four of every five
observations were discarded.

These tests pin the parts that would make the extra rows worthless or wrong:
that nothing is written when the flag is off, that the same observation is
never written twice, and that each row carries the time the quotes were
OBSERVED rather than the time they were saved. A duplicate or a mis-stamped
row is worse than no row, because every replay trusts this table.
"""
import datetime as dt

from trading_bot.timeutil import IST

T0 = dt.datetime(2026, 12, 2, 10, 0, tzinfo=IST)


class FakeQuote:
    def __init__(self, token="t1"):
        self.token = token

    def as_dict(self):
        return {"token": self.token, "ltp": 100.0}


class FakeCache:
    def __init__(self, last_refresh, quotes=None):
        self.last_refresh = last_refresh
        self.quotes = {"a": FakeQuote()} if quotes is None else quotes


class FakeChains:
    def __init__(self, caches):
        self.caches = caches


class Recorder:
    """Stands in for the DAL, capturing (ts, underlying, rowcount)."""

    def __init__(self):
        self.writes = []

    def insert_option_chain_snapshots(self, run_id, ts, underlying, rows):
        self.writes.append((ts, underlying, len(rows)))
        return len(rows)


class Loop:
    """The journal method lifted off PaperLoop without building a whole engine.

    Binding the real method to a stub is deliberate: a hand-rolled copy of the
    logic would pass these tests while the shipped code did something else.
    """

    def __init__(self, journal_seconds, caches):
        from trading_bot.engine.paper_loop import PaperLoop

        class Cfg:
            chain_journal_seconds = journal_seconds

        self.cfg = Cfg()
        self.chains = FakeChains(caches)
        self.dal = Recorder()
        self.run_id = "run-1"
        self._journaled_chain_at = {}
        self._journal_chain_refresh = PaperLoop._journal_chain_refresh.__get__(self)

    def _journal(self, fn, *a, **kw):
        return fn(*a, **kw)


def test_the_flag_off_writes_nothing():
    """Default must be inert - this runs inside the live engine's hot loop."""
    loop = Loop(0, {"NIFTY": FakeCache(T0)})
    loop._journal_chain_refresh("NIFTY")
    assert loop.dal.writes == []


def test_it_stamps_the_observation_time_not_the_save_time():
    """A row stamped `now` would claim quotes were on screen at a moment they
    were not, and every replay reads this table as ground truth."""
    observed = T0 + dt.timedelta(seconds=47)
    loop = Loop(60, {"NIFTY": FakeCache(observed)})
    loop._journal_chain_refresh("NIFTY")
    assert loop.dal.writes == [(observed, "NIFTY", 1)]


def test_the_same_observation_is_never_written_twice():
    """`_housekeeping` runs every loop iteration, far more often than the
    chain refreshes. Without this guard the table would fill with duplicates
    and every per-timestamp replay would double-count."""
    cache = FakeCache(T0)
    loop = Loop(60, {"NIFTY": cache})
    for _ in range(5):
        loop._journal_chain_refresh("NIFTY")
    assert len(loop.dal.writes) == 1


def test_a_fresh_observation_is_written():
    cache = FakeCache(T0)
    loop = Loop(60, {"NIFTY": cache})
    loop._journal_chain_refresh("NIFTY")
    cache.last_refresh = T0 + dt.timedelta(seconds=60)
    loop._journal_chain_refresh("NIFTY")
    assert [w[0] for w in loop.dal.writes] == [T0, T0 + dt.timedelta(seconds=60)]


def test_an_observation_inside_the_interval_is_skipped():
    """The interval is a floor, so setting it to 60 cannot be turned into a
    per-iteration write by a chain that refreshes faster."""
    cache = FakeCache(T0)
    loop = Loop(60, {"NIFTY": cache})
    loop._journal_chain_refresh("NIFTY")
    cache.last_refresh = T0 + dt.timedelta(seconds=30)
    loop._journal_chain_refresh("NIFTY")
    assert len(loop.dal.writes) == 1


def test_each_underlying_is_tracked_separately():
    """One shared marker would let a NIFTY write suppress SENSEX's."""
    loop = Loop(60, {"NIFTY": FakeCache(T0), "SENSEX": FakeCache(T0)})
    loop._journal_chain_refresh("NIFTY")
    loop._journal_chain_refresh("SENSEX")
    assert sorted(w[1] for w in loop.dal.writes) == ["NIFTY", "SENSEX"]


def test_an_empty_or_unrefreshed_cache_is_not_written():
    loop = Loop(60, {"NIFTY": FakeCache(T0, quotes={}),
                     "SENSEX": FakeCache(None),
                     "BANKNIFTY": None})
    for u in ("NIFTY", "SENSEX", "BANKNIFTY"):
        loop._journal_chain_refresh(u)
    assert loop.dal.writes == []


def test_the_config_default_is_off():
    """A storage increase must be an explicit operator decision, so the field
    default and the unset environment must both mean off."""
    import dataclasses

    from trading_bot.engine.config import EngineConfig

    fields = {f.name: f for f in dataclasses.fields(EngineConfig)}
    assert fields["chain_journal_seconds"].default == 0
