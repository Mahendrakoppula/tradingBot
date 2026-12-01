"""Parse tip-channel messages into calls and updates.

Deliberately conservative: anything not recognised as a call returns None
rather than a half-populated guess. A wrong parse becomes a wrong measurement,
which is worse than no measurement - the whole point of this package is that
the resulting numbers can be trusted.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# BANKNIFTY before NIFTY: longest match first, or "BANKNIFTY" parses as "NIFTY".
UNDERLYINGS = ("MIDCPNIFTY", "BANKNIFTY", "FINNIFTY", "SENSEX", "BANKEX", "NIFTY")

_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")

# "BUY SENSEX 84300 PE ABOVE 380", "BUY BANKNIFTY DEC 64000 CE ABOVE 1385".
# The ABOVE/AT clause is optional - the channel sometimes posts it separately.
_CALL = re.compile(
    r"\b(?P<side>BUY|SELL)\s+"
    r"(?P<underlying>" + "|".join(UNDERLYINGS) + r")\s+"
    # "12TH NOV" is a dated weekly, not the NOV monthly series.
    r"(?:(?P<day>\d{1,2})\s*(?:ST|ND|RD|TH)\s+)?"
    r"(?:(?P<month>" + "|".join(_MONTHS) + r")\s+)?"
    r"(?P<strike>\d{3,6}(?:\.\d+)?)\s*"
    r"(?P<option_type>CE|PE)"
    # "PEABOVE 300" has no word boundary after PE but is still a call. The
    # keyword alternative requires a digit, so "REPEAT"/"PEAT" cannot match.
    r"(?=\s|$|[^A-Za-z]|(?:ABOVE|BELOW|AT)\s*\d)"
    r"(?:\s*(?P<trigger_kind>ABOVE|BELOW|AT)\s*(?P<trigger>\d+(?:\.\d+)?))?",
    re.IGNORECASE,
)
_SL = re.compile(r"\bSL\s*:?\s*(?P<sl>\d+(?:\.\d+)?)", re.IGNORECASE)
# "TARGETS 410...450...500+", "TARGETS 1300...1400...1650++", "TARGET 425....450"
_TARGETS = re.compile(r"\bTARGETS?\s*:?\s*(?P<body>[\d\s.+]+)", re.IGNORECASE)
# a standalone price print - the channel's most common update: "463", "1660"
_BARE_PRICE = re.compile(r"^\s*(?P<price>\d{2,6}(?:\.\d+)?)\s*\+{0,2}\s*$")
_WATCHLIST = re.compile(r"\bWATCH\s*LIST\b", re.IGNORECASE)

# Risk tier the channel attaches to a call. Order matters: VERY RISKY first, or
# "RISKY" swallows it. POSITIONAL is NOT a risk tier - a call is routinely
# "POSITIONAL / RISKY", and collapsing the two would lose the holding period,
# which decides whether the call is scored intraday or across sessions.
_LABELS = (
    ("VERY RISKY", "VERY_RISKY"),
    ("HERO ZERO", "HERO_ZERO"),
    ("RISKY", "RISKY"),
)
_POSITIONAL = re.compile(r"\bPOSITIONAL\b")

# Status markers, matched on a normalised (upper, collapsed-space) string.
# "RISK TRIAL" is the channel's own recurring typo for "RISK TRAIL" - kept so a
# spelling slip does not silently drop an exit marker.
_MARKERS = (
    (re.compile(r"\bSL\s*(GONE|HIT|TAKEN)\b"), "SL_HIT"),
    (re.compile(r"\bALL\s*(TARGETS?\s*)?DONE\b"), "ALL_DONE"),
    (re.compile(r"\b(1ST|FIRST)\s*TARGET\s*DONE\b"), "TARGET_1"),
    (re.compile(r"\b(2ND|SECOND)\s*TARGET\s*DONE\b"), "TARGET_2"),
    (re.compile(r"\b(3RD|THIRD)\s*TARGET\s*DONE\b"), "TARGET_3"),
    (re.compile(r"\bSAFE\s*(CAN\s*)?(BOOK|EXIT)\b"), "SAFE_BOOK"),
    (re.compile(r"\bRISK\s*(TRAIL|TRIAL)\b"), "RISK_TRAIL"),
    (re.compile(r"\bBOOK\s*(PARTIAL|HALF)\b"), "BOOK_PARTIAL"),
)


@dataclass
class Call:
    """A tip, as posted.

    `trigger` is the entry the channel quoted, which is NOT necessarily a price
    that was available when the message went out - establishing that gap is the
    main job of `score.py`.
    """

    side: str
    underlying: str
    strike: float
    option_type: str
    trigger: float | None = None
    trigger_kind: str | None = None          # ABOVE | BELOW | AT
    stop_loss: float | None = None
    targets: list[float] = field(default_factory=list)
    label: str | None = None                 # None (= "safe") | RISKY | VERY_RISKY | HERO_ZERO
    positional: bool = False                 # held across sessions, not intraday
    month: str | None = None                 # "DEC" -> monthly series; None -> weekly
    expiry_day: int | None = None            # "12TH NOV" -> that weekly, not the monthly
    raw: str = ""

    @property
    def key(self) -> tuple:
        return (self.underlying, self.strike, self.option_type, self.month, self.expiry_day)

    def is_complete(self) -> bool:
        """Scoreable only once it has a stop and at least one target. The
        channel routinely splits these across consecutive messages."""
        return self.stop_loss is not None and bool(self.targets)


@dataclass
class Update:
    """A follow-up on an open call: a claimed price print, a status marker, or both."""

    claimed_price: float | None = None
    marker: str | None = None
    raw: str = ""


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip().upper()


def _targets_from(body: str) -> list[float]:
    """'410...450...500+' -> [410, 450, 500].

    A trailing + or ++ means "and beyond" and carries no number, so it is
    dropped rather than invented as a fourth target.
    """
    out: list[float] = []
    for tok in re.findall(r"\d+(?:\.\d+)?", body or ""):
        try:
            value = float(tok)
        except ValueError:
            continue
        if value > 0:
            out.append(value)
    return out


def parse_call(text: str) -> Call | None:
    """A call, or None.

    A WATCHLIST line names a contract but is explicitly not an instruction to
    enter ("SENSEX 84300 PE WATCHLIST" precedes the real call by minutes), so
    it is not scored as one.
    """
    if not text:
        return None
    if _WATCHLIST.search(text):
        return None
    match = _CALL.search(text)
    if not match:
        return None
    upper = _norm(text)
    label = next((lab for needle, lab in _LABELS if needle in upper), None)
    sl = _SL.search(text)
    targets = _TARGETS.search(text)
    return Call(
        side=match.group("side").upper(),
        underlying=match.group("underlying").upper(),
        strike=float(match.group("strike")),
        option_type=match.group("option_type").upper(),
        trigger=float(match.group("trigger")) if match.group("trigger") else None,
        trigger_kind=(match.group("trigger_kind") or "").upper() or None,
        stop_loss=float(sl.group("sl")) if sl else None,
        targets=_targets_from(targets.group("body")) if targets else [],
        label=label,
        positional=bool(_POSITIONAL.search(upper)),
        month=(match.group("month") or "").upper() or None,
        expiry_day=int(match.group("day")) if match.group("day") else None,
        raw=text,
    )


def parse_update(text: str) -> Update | None:
    """A price print and/or a status marker. None if the message is neither."""
    if not text:
        return None
    upper = _norm(text)
    marker = next((name for rx, name in _MARKERS if rx.search(upper)), None)
    bare = _BARE_PRICE.match(text.strip())
    price = float(bare.group("price")) if bare else None
    if price is None and marker is None:
        return None
    return Update(claimed_price=price, marker=marker, raw=text)


def parse_detail(text: str) -> tuple[float | None, list[float]]:
    """A stop and/or targets posted on their own, following a bare call line.

    The channel does this constantly: "BUY X ABOVE 380", then "SL 330", then
    "TARGETS 410...450...500+" as three separate messages.
    """
    sl = _SL.search(text or "")
    targets = _TARGETS.search(text or "")
    return (
        float(sl.group("sl")) if sl else None,
        _targets_from(targets.group("body")) if targets else [],
    )


def parse_message(text: str) -> Call | Update | None:
    """Best-effort single-message classification.

    A call wins over an update: "BUY ... ABOVE 380 SL 330 TARGETS ..." contains
    numbers but is unambiguously a call.
    """
    call = parse_call(text)
    if call is not None:
        return call
    return parse_update(text)
