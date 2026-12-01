"""Parsing of tip-channel messages.

Every fixture below is a VERBATIM message read off the channel on 2026-11-30
and 2026-12-01, including its typos ("RISK TRIAL") and its inconsistent target
punctuation ("1450...1600..1800+"). Synthetic examples would have let a parser
pass that cannot read the real thing.
"""
import pytest

from trading_bot.external.parse import Call, Update, parse_call, parse_detail, parse_message, parse_update


class TestTheCallsAsPosted:
    def test_a_one_line_call_with_everything_inline(self):
        c = parse_call("BUY SENSEX 84300 PE ABOVE 380 SL 330 TARGETS 410...450...500+")
        assert c.side == "BUY" and c.underlying == "SENSEX"
        assert c.strike == 84300.0 and c.option_type == "PE"
        assert c.trigger == 380.0 and c.trigger_kind == "ABOVE"
        assert c.stop_loss == 330.0
        assert c.targets == [410.0, 450.0, 500.0]
        assert c.month is None and c.is_complete()

    def test_the_monthly_banknifty_call(self):
        c = parse_call("POSITIONAL / RISKY BUY BANKNIFTY DEC 64000 CE ABOVE 1385 SL 1200 TARGETS 1450...1600..1800+")
        assert c.underlying == "BANKNIFTY" and c.month == "DEC"
        assert c.strike == 64000.0 and c.trigger == 1385.0
        assert c.targets == [1450.0, 1600.0, 1800.0], "two dots vs three must not change the parse"
        assert c.label == "RISKY" and c.positional is True, "both facts are kept, not collapsed"

    def test_banknifty_is_not_parsed_as_nifty(self):
        """The regex alternation must try the longest name first."""
        assert parse_call("BUY BANKNIFTY DEC 64400 CE ABOVE 1240").underlying == "BANKNIFTY"
        assert parse_call("BUY NIFTY 25900 CE ABOVE 120").underlying == "NIFTY"

    def test_a_call_split_across_messages(self):
        """The channel's usual shape: the contract first, then SL, then targets."""
        c = parse_call("BUY SENSEX 84700 CE ABOVE 400")
        assert c is not None and not c.is_complete(), "no stop or target yet"
        sl, targets = parse_detail("SL 340\nTARGETS 425....450....500+")
        c.stop_loss, c.targets = sl, targets
        assert c.is_complete() and c.targets == [425.0, 450.0, 500.0]

    def test_a_multiline_positional_call(self):
        c = parse_call("POSITIONAL\n\nBUY BANKNIFTY DEC 64400 CE ABOVE 1240\n\nSL 1100\n\nTARGETS 1300...1400...1650++")
        assert c.positional is True and c.label is None and c.targets == [1300.0, 1400.0, 1650.0]
        assert c.stop_loss == 1100.0

    def test_trailing_plus_is_not_a_target(self):
        """'500+' means 'and beyond'. Inventing a fourth target from the + would
        manufacture a goal the channel never set."""
        assert parse_call("BUY SENSEX 84900 CE ABOVE 420 SL 370 TARGETS 450...500+").targets == [450.0, 500.0]

    @pytest.mark.parametrize("text,label", [
        ("RISKY BUY SENSEX 84700 CE ABOVE 400", "RISKY"),
        ("VERY RISKY BUY SENSEX 84700 CE ABOVE 400", "VERY_RISKY"),
        ("BUY SENSEX 84700 CE ABOVE 400", None),
        ("POSITIONAL BUY SENSEX 84700 CE ABOVE 400", None),
    ])
    def test_risk_labels(self, text, label):
        """The channel claims ~90% accuracy for unlabelled calls, ~80% risky and
        ~65% very risky. Keeping the label is what makes those claims testable."""
        assert parse_call(text).label == label


class TestWhatIsNotACall:
    def test_a_watchlist_line_is_not_a_call(self):
        """'SENSEX 84300 PE WATCHLIST' ran 5 minutes before the real call. Scoring
        it as an entry would date every trade too early."""
        assert parse_call("SENSEX 84300 PE WATCHLIST") is None
        assert parse_call("SENSEX 85300 CE WATCHLIST") is None

    @pytest.mark.parametrize("text", [
        "Share your profit screenshots to @<promo_handle>",
        "Important Levels for Tuesday, December 1, 2026",
        "Join Premium with Offer FLAT 55% OFF",
        "",
    ])
    def test_promotional_and_empty_messages(self, text):
        assert parse_call(text) is None

    def test_a_rules_post_mentioning_a_contract_shape_is_not_a_call(self):
        """The pinned rules post contains 'Nifty 18000 ce 35' as an EXAMPLE. It
        has no BUY verb, so it must not become a trade."""
        assert parse_call("Low Risk - Another type will be Nifty 18000 ce ABOVE 35.") is None


class TestTheUpdates:
    @pytest.mark.parametrize("text,price", [("463", 463.0), ("1660", 1660.0), (" 500 ", 500.0)])
    def test_a_bare_price_print(self, text, price):
        u = parse_update(text)
        assert u.claimed_price == price and u.marker is None

    @pytest.mark.parametrize("text,marker", [
        ("SL GONE", "SL_HIT"),
        ("ALL DONE", "ALL_DONE"),
        ("1ST TARGET DONE", "TARGET_1"),
        ("2ND TARGET DONE", "TARGET_2"),
        ("1st target done", "TARGET_1"),
        ("SAFE BOOK", "SAFE_BOOK"),
        ("safe book", "SAFE_BOOK"),
        ("SAFE CAN EXIT AROUND COST", "SAFE_BOOK"),
        ("RISK TRAIL", "RISK_TRAIL"),
        ("RISK TRIAL", "RISK_TRAIL"),
    ])
    def test_status_markers(self, text, marker):
        assert parse_update(text).marker == marker

    def test_the_channels_own_typo_is_handled(self):
        """'RISK TRIAL' appears as often as 'RISK TRAIL'. Dropping it would lose
        exit markers on roughly half the calls."""
        assert parse_update("RISK TRIAL").marker == parse_update("RISK TRAIL").marker

    def test_prose_is_not_an_update(self):
        assert parse_update("NIFTY is completely range-bound right now.") is None
        assert parse_update("TRADE WITH LESS LOTS") is None

    def test_a_long_number_in_prose_is_not_a_price(self):
        """Only a message that is NOTHING but a number counts as a price print."""
        assert parse_update("Nifty 50 closed at 25972, up 1.4%") is None


class TestClassification:
    def test_a_call_beats_an_update(self):
        """The full call line contains bare numbers but must classify as a Call."""
        got = parse_message("BUY SENSEX 84300 PE ABOVE 380 SL 330 TARGETS 410...450...500+")
        assert isinstance(got, Call)

    def test_a_price_print_classifies_as_an_update(self):
        assert isinstance(parse_message("463"), Update)

    def test_unknown_text_classifies_as_nothing(self):
        assert parse_message("Good morning traders") is None


class TestGapsFoundInFiftyThreeDaysOfFeed:
    """Every fixture here is a message the parser silently DROPPED.

    Found by running the parser over the whole 2026-10-09..2026-12-01 pull and
    auditing what failed to classify. That audit is the only reason these are
    known: each one looked like noise in aggregate and was a real call or a
    real outcome.
    """

    def test_a_missing_space_before_above(self):
        """'PEABOVE 300' - one typo dropped an entire call."""
        c = parse_call("BUY SENSEX OCT 72500 PEABOVE 300")
        assert c is not None
        assert c.strike == 72500.0 and c.option_type == "PE"
        assert c.trigger == 300.0 and c.trigger_kind == "ABOVE"

    @pytest.mark.parametrize("text,day,strike", [
        ("BUY SENSEX 12TH NOV 80200 CE ABOVE 520", 12, 80200.0),
        ("BUY SENSEX 12TH NOV 80400 PE ABOVE 470", 12, 80400.0),
        ("BUY SENSEX 5TH NOV 73700 PE ABOVE 460", 5, 73700.0),
    ])
    def test_a_dated_weekly_expiry(self, text, day, strike):
        """'12TH NOV' is a specific weekly. Resolving it as the NOV monthly
        would score a different contract and report it as this one."""
        c = parse_call(text)
        assert c is not None
        assert c.expiry_day == day and c.month == "NOV" and c.strike == strike

    def test_a_dated_call_is_a_different_contract_from_the_monthly(self):
        """The key must separate them, or an update attaches to the wrong call."""
        dated = parse_call("BUY SENSEX 12TH NOV 80200 CE ABOVE 520")
        monthly = parse_call("BUY SENSEX NOV 80200 CE ABOVE 520")
        assert dated.key != monthly.key

    def test_peat_is_still_not_a_call(self):
        """Loosening the boundary after PE/CE must not let a word through: the
        keyword alternative requires a digit after it."""
        assert parse_call("BUY SENSEX 84300 PEAT") is None
        assert parse_call("BUY SENSEX 84300 PEAK 300") is None

    @pytest.mark.parametrize("text", ["SL TAKEN", "sl taken"])
    def test_sl_taken_is_a_stop_loss(self, text):
        """11 of these in 53 days. Missing them biases a measured hit rate
        UPWARD - it drops losses while keeping wins, which is the worst
        direction for a number meant to decide whether to pay for tips."""
        assert parse_update(text).marker == "SL_HIT"

    @pytest.mark.parametrize("text", ["ALL TARGET DONE", "ALL TARGETS DONE", "ALL DONE"])
    def test_all_target_done_is_the_same_marker_as_all_done(self, text):
        """18 of these. The channel uses all three spellings interchangeably."""
        assert parse_update(text).marker == "ALL_DONE"

    @pytest.mark.parametrize("text,price", [("500+", 500.0), ("1660++", 1660.0)])
    def test_a_price_print_with_a_trailing_plus(self, text, price):
        """32 of these: '500+' is 'reached 500 and beyond', still a price."""
        u = parse_update(text)
        assert u.claimed_price == price

    def test_a_trailing_plus_price_is_not_confused_with_a_percentage(self):
        assert parse_update("50%+") is None
