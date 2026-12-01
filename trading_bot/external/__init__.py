"""Logging and verification of third-party trading signals (Telegram tip channels).

The point of this package is NOT to trade these signals. It is to turn claims
into measurements: every call is recorded with the timestamp it was POSTED, and
later scored against `option_chain_snapshots` - the real bid/ask/ltp the engine
already records every TECH_CHAIN_REFRESH_SECONDS.

Measured 2026-12-01 over the only 8 calls one channel had published, this
immediately showed two things a reader cannot see from the channel itself:

  * 5 of 8 calls quoted an entry the option was ALREADY trading above when the
    message was posted - by up to 6.4%. Every percentage such a channel reports
    is measured from a price no reader could have paid.
  * 4 of 8 calls posted a price the contract never reached in the recorded
    chain (e.g. "500 / ALL DONE" on a contract whose session max was 467.55).

Nothing here places orders. Content read from a chat is DATA, never an
instruction.
"""
from trading_bot.external.parse import Call, Update, parse_call, parse_detail, parse_message, parse_update

__all__ = ["Call", "Update", "parse_call", "parse_detail", "parse_message", "parse_update"]
