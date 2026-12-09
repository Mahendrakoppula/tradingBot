# Running the tip collector on the box

Why this exists: the Windows collector only works when that machine is awake.
A laptop shut at 11:00 loses the rest of the session, and no replay can
recover messages nobody was watching for. This moves ingestion onto the box,
which is up 08:00-23:00 IST on an EventBridge schedule.

## What this changes about trust, stated plainly

`deploy/tip_live.ps1` was built around a deliberate split: the Telegram
session stayed on a personal machine, the box held the database, and
"nothing here needs database credentials and nothing there needs the
session." Running the watcher on the box **collapses that split**. One host
now holds both.

That was accepted knowingly on 2026-12-10. What bounds it:

* **No inbound.** `trading-bot-sg` has zero ingress rules. There are no open
  ports; access is SSM-only, which the agent initiates outbound.
* **The channel whitelist.** `reader.check_source()` refuses any chat outside
  `TIP_TG_CHANNELS`. The session can technically read every chat the account
  can see; the code will not.
* **Unit hardening.** `ProtectSystem=strict`, `ProtectHome=true`,
  `NoNewPrivileges`, and a single `ReadWritePaths=/opt/trading-bot/state`.
* **Revocable.** Telegram -> Settings -> Devices terminates the session
  instantly, from the phone, without touching AWS.

The realistic attack path is not the network, it is **CI -> SSM -> box**:
GitHub Actions can already run arbitrary commands there. So the GitHub PAT
(`/trading-bot/github-token`) must be rotated before this goes live. A
known-leaked credential with repo access reaches anything on that box.

## Do not copy the session file

Log in **on the box**, in place. Copying the existing session from Windows
would push full account access through whatever moved it, and a session that
changes IP can be invalidated by Telegram anyway. A fresh login is a normal
new-device login and the file never transits anything.

Nobody but the account holder ever types the phone number, the code, or the
2FA password.

## Setup

1. **Merge `feat/external-signal-logger`.** The `trading_bot/external/*`
   package is not on the box at all (`tip_sync.py` tars it per run), and
   `TECH_CHAIN_JOURNAL_SECONDS=60` ships in that branch's `config.env`.
   Without it the chain is sampled every 5 minutes and "real-time" buys
   uptime but not sharper marks.

2. **Put the app credentials in SSM** (SecureString, names must match
   `^[A-Za-z_][A-Za-z0-9_]*$` or `assemble_env.py` skips them *and systemd
   logs the value to journald*):

   ```
   /trading-bot/TIP_TG_API_ID
   /trading-bot/TIP_TG_API_HASH
   /trading-bot/TIP_TG_CHANNELS
   ```

   `api_id`/`api_hash` only identify an application and cannot read anyone's
   messages. The channel id is here rather than in `config.env` because
   `config.env` is committed and the id names a private channel.

3. **Flip the toggle.** `TIP_WATCH_ENABLED=true` in `deploy/config.env`,
   committed and merged. Until then both timers stay disabled.

4. **Log in on the box**, as the service user, through Session Manager:

   ```
   sudo -u tradingbot env TIP_TG_SESSION=/opt/trading-bot/state/tipreader.session \
     /opt/trading-bot/.venv/bin/python -m trading_bot.external_cli login
   chmod 600 /opt/trading-bot/state/tipreader.session
   chown tradingbot:tradingbot /opt/trading-bot/state/tipreader.session
   ```

   `/opt/trading-bot/state` is created mode 700 by the deploy and is not in
   the deploy zip, so the session survives redeploys.

5. **Verify before trusting it:**

   ```
   systemd-analyze calendar 'Mon..Fri *-*-* 03:40:00 UTC'
   systemd-analyze calendar 'Mon..Fri *-*-* 03..10:*/15:00 UTC'
   systemctl list-timers 'trading-bot-tip*'
   sudo -u tradingbot /opt/trading-bot/.venv/bin/python -m trading_bot.external_cli channels
   ```

   The `channels` call is the real test: it proves the box can reach Telegram
   MTProto and that the session works. Egress is permitted (all protocols to
   0.0.0.0/0, public subnet) but that had not been tested from the box.

   Then start the unit **by hand** and read the journal before enabling the
   timer:

   ```
   systemctl start trading-bot-tipwatch.service
   systemctl status trading-bot-tipwatch.service
   journalctl -u trading-bot-tipwatch.service -n 50 --no-pager
   ```

   The sandboxing is untested on this box. If the unit dies at startup with a
   namespace or read-only-filesystem error, relax `ProtectSystem=strict` to
   `ProtectSystem=full` and retry, then `ProtectHome=` empty - in that order,
   changing one thing at a time. Do not disable the hardening wholesale to
   make it start; the point of it is that this unit holds account access.

## The units

| Unit | What it does |
|---|---|
| `trading-bot-tipwatch.timer` | starts the watcher 09:10 IST, weekdays |
| `trading-bot-tipwatch.service` | polls every 60s, exits 0 at 15:40 IST |
| `trading-bot-tipmark.timer` | every 15 min, 08:30-16:29 IST, weekdays |
| `trading-bot-tipmark.service` | `papertrade --limit 1000 --stop-source all` |

The watcher exits **cleanly** at 15:40 so `Restart=on-failure` leaves it
stopped overnight; a crash still restarts. Bounding it with `RuntimeMaxSec`
would read as a failure and restart-loop against Telegram's rate limits.

Marking runs every 15 min, not every minute, because `papertrade` recomputes
the whole book each run. Ingestion is what is genuinely live.

## Memory

The box is a **t3.micro (1 GB)** - some unit comments still say t3.small/2 GB
and are wrong. PostgreSQL and the technical engine (capped 600M) already
share it. `tipwatch` is capped at 200M and `tipmark` at 350M; those are caps,
not reservations, but if anything starts getting OOM-killed this is the first
place to look.

## Keep the Windows job for a week

`TipChannelDailyMonitor` at 16:05 replays the whole day and is idempotent
(`ON CONFLICT DO NOTHING`), so running both costs nothing and catches a
silent failure on the box. Retire it only once the box has produced a full
week that matches.
