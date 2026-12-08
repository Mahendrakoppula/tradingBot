"""Schema v1 (spec §59-§65). Each entry is (version, sql); `Database.migrate()`
applies the ones not yet recorded in `schema_migrations`, in order, each in
its own transaction. NEVER edit an applied version - append a new one.

Tables populated in M1: runs, config_versions, candles, context_snapshots,
presignal_events, signals (status='would_be'). DDL-only until M2:
strategy_versions, option_chain_snapshots, risk_decisions, executions,
trade_results, kill_switch_events.
"""

V1 = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version     integer PRIMARY KEY,
    applied_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS config_versions (
    id              bigserial PRIMARY KEY,
    hash            text NOT NULL UNIQUE,
    payload         jsonb NOT NULL,
    engine_version  text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS runs (
    run_id              uuid PRIMARY KEY,
    mode                text NOT NULL,
    started_at          timestamptz NOT NULL,
    ended_at            timestamptz,
    git_sha             text,
    host                text,
    config_version_id   bigint REFERENCES config_versions(id),
    status              text NOT NULL DEFAULT 'running',
    notes               jsonb
);

CREATE TABLE IF NOT EXISTS strategy_versions (
    id          bigserial PRIMARY KEY,
    strategy    text NOT NULL,
    version     text NOT NULL,
    params      jsonb NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (strategy, version)
);

CREATE TABLE IF NOT EXISTS candles (
    token       text NOT NULL,
    exchange    text NOT NULL,
    underlying  text NOT NULL,
    tf          text NOT NULL,
    ts          timestamptz NOT NULL,
    open        numeric(12,2) NOT NULL,
    high        numeric(12,2) NOT NULL,
    low         numeric(12,2) NOT NULL,
    close       numeric(12,2) NOT NULL,
    volume      bigint NOT NULL DEFAULT 0,
    oi          bigint,
    tick_count  integer NOT NULL DEFAULT 0,
    max_gap_ms  integer NOT NULL DEFAULT 0,
    complete    boolean NOT NULL DEFAULT true,
    source      text NOT NULL,
    run_id      uuid REFERENCES runs(run_id),
    PRIMARY KEY (token, tf, ts)
);
CREATE INDEX IF NOT EXISTS candles_underlying_tf_ts ON candles (underlying, tf, ts);

CREATE TABLE IF NOT EXISTS option_chain_snapshots (
    id          bigserial PRIMARY KEY,
    run_id      uuid REFERENCES runs(run_id),
    ts          timestamptz NOT NULL,
    underlying  text NOT NULL,
    expiry      date NOT NULL,
    strike      numeric(12,2) NOT NULL,
    option_type text NOT NULL,
    token       text NOT NULL,
    ltp         numeric(12,2),
    bid         numeric(12,2),
    ask         numeric(12,2),
    bid_qty     integer,
    ask_qty     integer,
    volume      bigint,
    oi          bigint,
    iv          numeric(10,4),
    delta       numeric(10,4),
    gamma       numeric(10,6),
    theta       numeric(10,4),
    vega        numeric(10,4),
    spot        numeric(12,2),
    quality     text
);
CREATE INDEX IF NOT EXISTS ocs_underlying_ts ON option_chain_snapshots (underlying, ts);

CREATE TABLE IF NOT EXISTS context_snapshots (
    id                  bigserial PRIMARY KEY,
    run_id              uuid NOT NULL REFERENCES runs(run_id),
    ts                  timestamptz NOT NULL,
    underlying          text NOT NULL,
    trigger_tf          text NOT NULL,
    spot                numeric(12,2) NOT NULL,
    session_phase       text NOT NULL,
    quality             text NOT NULL,
    bar_index           integer NOT NULL,
    trends              jsonb NOT NULL DEFAULT '{}'::jsonb,
    alignment           jsonb NOT NULL DEFAULT '{}'::jsonb,
    regime              jsonb NOT NULL DEFAULT '{}'::jsonb,
    structure           jsonb NOT NULL DEFAULT '{}'::jsonb,
    levels              jsonb NOT NULL DEFAULT '{}'::jsonb,
    price_action        jsonb NOT NULL DEFAULT '{}'::jsonb,
    indicators          jsonb NOT NULL DEFAULT '{}'::jsonb,
    volume              jsonb NOT NULL DEFAULT '{}'::jsonb,
    config_version_id   bigint REFERENCES config_versions(id)
);
CREATE INDEX IF NOT EXISTS ctx_run_underlying_ts ON context_snapshots (run_id, underlying, ts);

CREATE TABLE IF NOT EXISTS presignal_events (
    id                  bigserial PRIMARY KEY,
    run_id              uuid NOT NULL REFERENCES runs(run_id),
    ts                  timestamptz NOT NULL,
    underlying          text NOT NULL,
    setup_id            uuid NOT NULL,
    direction           text NOT NULL,
    from_stage          text NOT NULL,
    to_stage            text NOT NULL,
    confidence          numeric(6,3) NOT NULL,
    reason_code         text NOT NULL,
    bar_index           integer NOT NULL,
    details             jsonb NOT NULL DEFAULT '{}'::jsonb,
    context_snapshot_id bigint REFERENCES context_snapshots(id)
);
CREATE INDEX IF NOT EXISTS pse_run_setup ON presignal_events (run_id, setup_id);
CREATE INDEX IF NOT EXISTS pse_run_ts ON presignal_events (run_id, ts);

CREATE TABLE IF NOT EXISTS signals (
    signal_id           uuid PRIMARY KEY,
    setup_id            uuid,
    run_id              uuid NOT NULL REFERENCES runs(run_id),
    ts                  timestamptz NOT NULL,
    mode                text NOT NULL,
    underlying          text NOT NULL,
    direction           text NOT NULL,
    option_type         text,
    strategy            text,
    strategy_version    text,
    stage               text NOT NULL,
    score               numeric(6,2),
    status              text NOT NULL,
    reason_code         text,
    explanation         jsonb NOT NULL DEFAULT '{}'::jsonb,
    snapshot            jsonb NOT NULL DEFAULT '{}'::jsonb,
    context_snapshot_id bigint REFERENCES context_snapshots(id),
    CONSTRAINT signals_status_chk CHECK (status IN
        ('would_be','valid','rejected','expired','invalidated','risk_rejected','option_rejected'))
);
CREATE INDEX IF NOT EXISTS signals_run_ts ON signals (run_id, ts);

CREATE TABLE IF NOT EXISTS risk_decisions (
    id              bigserial PRIMARY KEY,
    run_id          uuid NOT NULL REFERENCES runs(run_id),
    signal_id       uuid REFERENCES signals(signal_id),
    ts              timestamptz NOT NULL,
    decision        text NOT NULL,
    reason_code     text,
    risk_amount     numeric(12,2),
    quantity        integer,
    all_in_cost     numeric(12,2),
    expected_value  numeric(12,2),
    details         jsonb NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS executions (
    id                  bigserial PRIMARY KEY,
    run_id              uuid NOT NULL REFERENCES runs(run_id),
    signal_id           uuid REFERENCES signals(signal_id),
    ts                  timestamptz NOT NULL,
    mode                text NOT NULL,
    side                text NOT NULL,
    broker_order_id     text,
    unique_order_id     text,
    ordertag            text,
    state               text NOT NULL,
    requested_price     numeric(12,2),
    fill_price          numeric(12,2),
    quantity            integer,
    filled_quantity     integer,
    latency_ms          integer,
    slippage            numeric(12,2),
    details             jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS executions_run_signal ON executions (run_id, signal_id);

CREATE TABLE IF NOT EXISTS trade_results (
    id              bigserial PRIMARY KEY,
    run_id          uuid NOT NULL REFERENCES runs(run_id),
    signal_id       uuid REFERENCES signals(signal_id),
    entry_ts        timestamptz,
    exit_ts         timestamptz,
    entry_price     numeric(12,2),
    exit_price      numeric(12,2),
    quantity        integer,
    gross_pnl       numeric(12,2),
    costs           numeric(12,2),
    net_pnl         numeric(12,2),
    r_multiple      numeric(8,3),
    exit_reason     text,
    mae             numeric(12,2),
    mfe             numeric(12,2),
    details         jsonb NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS kill_switch_events (
    id          bigserial PRIMARY KEY,
    run_id      uuid NOT NULL REFERENCES runs(run_id),
    ts          timestamptz NOT NULL,
    switch      text NOT NULL,
    action      text NOT NULL,
    reason      text,
    details     jsonb NOT NULL DEFAULT '{}'::jsonb
);
"""


# --- v2: third-party signal logging (trading_bot/external) -------------------
# Claims made by a tip channel, stored as posted so they can be scored against
# option_chain_snapshots later. NOTHING here is ever executed: a message read
# from a chat is data, not an instruction.
V2 = """
CREATE TABLE IF NOT EXISTS external_signals (
    id              bigserial PRIMARY KEY,
    source          text NOT NULL,
    msg_id          bigint NOT NULL,
    posted_at       timestamptz NOT NULL,
    underlying      text NOT NULL,
    strike          numeric(12,2) NOT NULL,
    option_type     text NOT NULL,
    month           text,
    side            text NOT NULL,
    trigger_price   numeric(12,2),
    trigger_kind    text,
    stop_loss       numeric(12,2),
    targets         numeric(12,2)[] NOT NULL DEFAULT '{}',
    label           text,
    positional      boolean NOT NULL DEFAULT false,
    raw             text NOT NULL,
    UNIQUE (source, msg_id)
);
CREATE INDEX IF NOT EXISTS ext_sig_posted ON external_signals (posted_at);
CREATE INDEX IF NOT EXISTS ext_sig_contract ON external_signals (underlying, strike, option_type);

CREATE TABLE IF NOT EXISTS external_signal_updates (
    id              bigserial PRIMARY KEY,
    signal_id       bigint REFERENCES external_signals(id) ON DELETE CASCADE,
    source          text NOT NULL,
    msg_id          bigint NOT NULL,
    posted_at       timestamptz NOT NULL,
    claimed_price   numeric(12,2),
    marker          text,
    raw             text NOT NULL,
    UNIQUE (source, msg_id)
);
CREATE INDEX IF NOT EXISTS ext_upd_signal ON external_signal_updates (signal_id);

-- One row per scored call. Rewritten by `external_cli score`, never by the
-- reader, so re-scoring after a data backfill is safe and idempotent.
CREATE TABLE IF NOT EXISTS external_signal_scores (
    signal_id           bigint PRIMARY KEY REFERENCES external_signals(id) ON DELETE CASCADE,
    scored_at           timestamptz NOT NULL DEFAULT now(),
    expiry              date,
    ltp_at_post         numeric(12,2),
    ask_at_post         numeric(12,2),
    bid_at_post         numeric(12,2),
    entry_gap_pct       numeric(8,3),
    entry_reachable     boolean,
    actual_max          numeric(12,2),
    actual_min          numeric(12,2),
    sl_hit_at           timestamptz,
    targets_hit         int NOT NULL DEFAULT 0,
    first_target_at     timestamptz,
    max_claimed         numeric(12,2),
    claim_exceeds_max   boolean,
    realistic_return_pct numeric(8,3),
    samples             int NOT NULL DEFAULT 0,
    notes               jsonb NOT NULL DEFAULT '{}'::jsonb
);
"""

V3 = """
-- A dated weekly expiry ("BUY SENSEX 12TH NOV 80200 CE"). Without the day,
-- resolving "NOV" takes MAX(expiry) in November - the MONTHLY series - and
-- scores a completely different contract.
ALTER TABLE external_signals ADD COLUMN IF NOT EXISTS expiry_day int;
"""

V4 = """
-- The blind tip book. SEPARATE from executions/trade_results on purpose: that
-- is the engine's own ledger of four trades, and mixing a tip-following
-- experiment into it would destroy the only clean record there is. Nothing in
-- the engine reads this table.
CREATE TABLE IF NOT EXISTS tip_paper_trades (
    signal_id       bigint PRIMARY KEY REFERENCES external_signals(id) ON DELETE CASCADE,
    traded_at       timestamptz NOT NULL DEFAULT now(),
    posted_at       timestamptz NOT NULL,
    underlying      text NOT NULL,
    strike          numeric(12,2) NOT NULL,
    option_type     text NOT NULL,
    expiry          date,
    lot_size        integer,
    lots            integer NOT NULL DEFAULT 0,
    quantity        integer NOT NULL DEFAULT 0,
    entry_ts        timestamptz,
    entry_price     numeric(12,2),
    exit_ts         timestamptz,
    exit_price      numeric(12,2),
    exit_reason     text,
    stop_loss       numeric(12,2),
    target          numeric(12,2),
    gross_pnl       numeric(14,2),
    costs           numeric(14,2),
    net_pnl         numeric(14,2),
    return_pct      numeric(10,3),
    holding_minutes numeric(10,1),
    samples         integer NOT NULL DEFAULT 0,
    -- Why a tip could NOT be taken. Always a data reason, never a filter,
    -- because a book that drops what it cannot price flatters what remains.
    skipped         text,
    notes           jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS tip_paper_posted ON tip_paper_trades (posted_at);
"""

V5 = """
-- Two exit policies over the same tips, side by side. MECHANICAL honours the
-- stop and target the call was posted with. OBEDIENT ignores them and exits
-- only when the channel SAYS to - "SL gone", "all targets done", "safe book" -
-- at the chain price when that message landed, not at the price it claimed.
-- The channel printed a price above anything the chain ever showed in 43% of
-- calls, so the difference between those two is the measurement.
ALTER TABLE tip_paper_trades ADD COLUMN IF NOT EXISTS exit_mode text NOT NULL DEFAULT 'mechanical';
-- The key becomes (signal_id, exit_mode) so both policies can hold a row for
-- the same tip. Dropping the single-column key is what makes that possible.
ALTER TABLE tip_paper_trades DROP CONSTRAINT IF EXISTS tip_paper_trades_pkey;
CREATE UNIQUE INDEX IF NOT EXISTS tip_paper_signal_mode ON tip_paper_trades (signal_id, exit_mode);
"""

V6 = """
-- When WE first saw a message, against the time the channel stamped on it.
-- Kept apart from external_signals on purpose: this is an observation about
-- the feed, not about the call, and it must survive even for messages that
-- parse into nothing.
--
-- Why it is worth storing: posted_at is the channel's own claim. A message
-- edited or backdated after the fact would still read as a clean, early call
-- in every replay, and nothing else here could tell. The first sighting can.
-- ON CONFLICT DO NOTHING keeps that FIRST sighting - a later pull of the same
-- message must never overwrite it, or the evidence erases itself.
CREATE TABLE IF NOT EXISTS tip_message_seen (
    source      text NOT NULL,
    msg_id      bigint NOT NULL,
    posted_at   timestamptz NOT NULL,
    seen_at     timestamptz NOT NULL,
    PRIMARY KEY (source, msg_id)
);
"""

V7 = """
-- Where a paper row's stop came from, so the same entries can be scored under
-- different stops and compared. 'channel' is the tip's own posted level and
-- stays the default, which keeps every existing row meaning what it meant.
-- 'rcap' derives the stop from the target, 'chart' from the underlying's
-- structure. The unique key grows a third column rather than being replaced,
-- because a tip now has one row per (exit policy, stop source) pair.
ALTER TABLE tip_paper_trades ADD COLUMN IF NOT EXISTS stop_source text NOT NULL DEFAULT 'channel';
DROP INDEX IF EXISTS tip_paper_signal_mode;
CREATE UNIQUE INDEX IF NOT EXISTS tip_paper_signal_mode_stop
    ON tip_paper_trades (signal_id, exit_mode, stop_source);
"""

MIGRATIONS: list[tuple[int, str]] = [(1, V1), (2, V2), (3, V3), (4, V4), (5, V5), (6, V6), (7, V7)]
