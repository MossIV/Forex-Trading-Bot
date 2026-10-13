"""FIX 4.4 protocol layer tests (cTrader / BlackBull).

These validate the wire format against the cTrader FIX specification without
needing a live session or credentials.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from broker.fix_protocol import (
    SOH,
    FixSessionConfig,
    MsgType,
    SessionRole,
    as_str,
    build_heartbeat,
    build_logon,
    build_logout,
    build_message,
    build_test_request,
    compute_checksum,
    parse_message,
    verify_checksum,
)


def clock() -> datetime:
    return datetime(2026, 10, 4, 21, 30, 0, 123000, tzinfo=timezone.utc)


@pytest.fixture
def trade_config() -> FixSessionConfig:
    return FixSessionConfig(
        host="demo.cfixapi.com",
        port=5212,
        sender_comp_id="demo.blackbull.TESTACCOUNT",
        role=SessionRole.TRADE,
    )


@pytest.fixture
def quote_config() -> FixSessionConfig:
    return FixSessionConfig(
        host="demo.cfixapi.com",
        port=5211,
        sender_comp_id="demo.blackbull.TESTACCOUNT",
        role=SessionRole.QUOTE,
    )


class TestConfigValidation:
    def test_role_drives_both_sub_ids(self, quote_config, trade_config):
        assert quote_config.sender_sub_id == "QUOTE"
        assert quote_config.target_sub_id == "QUOTE"
        assert trade_config.sender_sub_id == "TRADE"
        assert trade_config.target_sub_id == "TRADE"

    def test_target_comp_id_defaults_to_cserver(self, trade_config):
        # The cTrader spec requires the literal value CSERVER.
        assert trade_config.target_comp_id == "CSERVER"

    def test_invalid_port_rejected(self):
        with pytest.raises(ValueError, match="invalid port"):
            FixSessionConfig(host="h", port=0, sender_comp_id="s", role=SessionRole.TRADE)

    def test_empty_sender_comp_id_rejected(self):
        with pytest.raises(ValueError, match="sender_comp_id"):
            FixSessionConfig(host="h", port=1, sender_comp_id="", role=SessionRole.TRADE)

    def test_role_accepts_a_string(self):
        assert SessionRole("quote") is SessionRole.QUOTE
        assert SessionRole("TRADE") is SessionRole.TRADE
        assert SessionRole("  Quote  ") is SessionRole.QUOTE

    def test_unknown_role_rejected(self):
        with pytest.raises(ValueError):
            SessionRole("hedge")


class TestSecretHygiene:
    def test_password_is_absent_from_repr(self):
        config = FixSessionConfig(
            host="h", port=5212, sender_comp_id="s",
            role=SessionRole.TRADE, password="super-secret-value",
        )
        assert "super-secret-value" not in repr(config)
        assert "super-secret-value" not in str(config)

    def test_password_still_usable(self):
        config = FixSessionConfig(
            host="h", port=5212, sender_comp_id="s",
            role=SessionRole.TRADE, password="pw",
        )
        assert config.password == "pw"


class TestHeaderFormat:
    def test_required_header_fields_in_spec_order(self, trade_config):
        raw = build_logon(trade_config, 1, sending_time=clock())
        # Strip SOH for readable assertions.
        text = raw.replace(SOH, b"|").decode()
        order = ["8=FIX.4.4", "35=A", "49=demo.blackbull.TESTACCOUNT",
                 "56=CSERVER", "57=TRADE", "50=TRADE", "34=1", "52=20261004-21:30:00.123"]
        positions = [text.index(field) for field in order]
        assert positions == sorted(positions), f"header out of order: {text}"
        assert text.startswith("8=FIX.4.4|9=")

    def test_sending_time_is_utc_formatted(self, trade_config):
        raw = build_logon(trade_config, 1, sending_time=clock())
        assert b"52=20261004-21:30:00.123" in raw

    def test_naive_sending_time_rejected(self, trade_config):
        with pytest.raises(ValueError, match="timezone-aware"):
            build_logon(trade_config, 1, sending_time=datetime(2026, 10, 4, 21, 30))

    def test_sequence_number_must_be_positive(self, trade_config):
        with pytest.raises(ValueError, match="MsgSeqNum"):
            build_heartbeat(trade_config, 0)

    def test_body_length_and_checksum_present(self, trade_config):
        raw = build_logon(trade_config, 1)
        assert b"9=" in raw
        assert raw.rstrip(SOH).split(SOH)[-1].startswith(b"10=")


class TestChecksum:
    @pytest.mark.parametrize("builder_msg", ["logon", "heartbeat", "logout", "test_request"])
    def test_encoder_checksum_matches_independent_computation(self, trade_config, builder_msg):
        if builder_msg == "logon":
            raw = build_logon(trade_config, 5)
        elif builder_msg == "heartbeat":
            raw = build_heartbeat(trade_config, 5)
        elif builder_msg == "logout":
            raw = build_logout(trade_config, 5, text="bye")
        else:
            raw = build_test_request(trade_config, 5, "REQ-1")
        assert verify_checksum(raw) is True

    def test_tampered_message_fails_verification(self, trade_config):
        raw = build_heartbeat(trade_config, 5)
        tampered = raw.replace(b"35=0", b"35=1")
        assert verify_checksum(tampered) is False

    def test_checksum_is_modulo_256(self, trade_config):
        raw = build_logon(trade_config, 1)
        assert 0 <= compute_checksum(raw) < 256

    def test_missing_checksum_field_raises(self):
        with pytest.raises(ValueError, match="no checksum field"):
            compute_checksum(b"8=FIX.4.4\x0135=0\x01")


class TestRoundTrip:
    def test_logon_parses_back_with_all_session_qualifiers(self, trade_config):
        raw = build_logon(trade_config, 1)
        parsed = parse_message(raw)
        assert parsed is not None
        assert as_str(parsed, 35) == MsgType.LOGON.value
        assert as_str(parsed, 56) == "CSERVER"
        assert as_str(parsed, 57) == "TRADE"
        assert as_str(parsed, 50) == "TRADE"
        assert as_str(parsed, 49) == "demo.blackbull.TESTACCOUNT"

    def test_logon_omits_password_when_not_configured(self, trade_config):
        raw = build_logon(trade_config, 1)
        assert b"554=" not in raw

    def test_logon_includes_password_when_configured(self):
        config = FixSessionConfig(
            host="h", port=5212, sender_comp_id="s",
            role=SessionRole.TRADE, password="pw123",
        )
        raw = build_logon(config, 1)
        assert b"554=pw123" in raw
        # And it must not leak via the config object itself.
        assert "pw123" not in repr(config)

    def test_logon_requests_sequence_reset(self, trade_config):
        raw = build_logon(trade_config, 1)
        assert b"141=Y" in raw

    def test_encrypt_method_none_and_heartbeat_interval(self, trade_config):
        raw = build_logon(trade_config, 1)
        assert b"98=0" in raw
        assert b"108=30" in raw

    def test_heartbeat_echoes_test_request_id(self, trade_config):
        raw = build_heartbeat(trade_config, 9, test_req_id="REQ-42")
        parsed = parse_message(raw)
        assert as_str(parsed, 35) == MsgType.HEARTBEAT.value
        assert as_str(parsed, 112) == "REQ-42"

    def test_test_request_carries_id(self, trade_config):
        raw = build_test_request(trade_config, 9, "REQ-42")
        parsed = parse_message(raw)
        assert as_str(parsed, 35) == MsgType.TEST_REQUEST.value
        assert as_str(parsed, 112) == "REQ-42"

    def test_logout_carries_free_text(self, trade_config):
        raw = build_logout(trade_config, 9, text="shutting down")
        parsed = parse_message(raw)
        assert as_str(parsed, 35) == MsgType.LOGOUT.value
        assert as_str(parsed, 58) == "shutting down"

    def test_quote_session_uses_quote_qualifiers(self, quote_config):
        raw = build_logon(quote_config, 1)
        parsed = parse_message(raw)
        assert as_str(parsed, 57) == "QUOTE"
        assert as_str(parsed, 50) == "QUOTE"


class TestGenericBuilder:
    def test_custom_message_type_and_body(self, trade_config):
        raw = build_message(trade_config, MsgType.MARKET_DATA_REQUEST, 3, [(262, "EURUSD"), (263, "1")])
        parsed = parse_message(raw)
        assert as_str(parsed, 35) == "V"
        assert as_str(parsed, 262) == "EURUSD"
        assert verify_checksum(raw) is True

    def test_each_message_gets_its_own_body_length(self, trade_config):
        short = build_heartbeat(trade_config, 1)
        longer = build_message(trade_config, MsgType.MARKET_DATA_REQUEST, 2, [(262, "EURUSD" * 10)])
        length_of = lambda raw: int(raw.split(b"\x019=")[1].split(SOH)[0])  # noqa: E731
        assert length_of(longer) > length_of(short)


class TestUsernameDerivation:
    """BlackBull requires tag 553 even though the cTrader spec calls it optional.
    The trader login is the trailing component of SenderCompID, so we derive it."""

    def test_username_derived_from_sender_comp_id(self):
        config = FixSessionConfig(
            host="h", port=5212, sender_comp_id="demo.blackbull.7654321",
            role=SessionRole.TRADE,
        )
        assert config.trader_login == "7654321"
        assert config.username == "7654321"

    def test_explicit_username_is_preserved(self):
        config = FixSessionConfig(
            host="h", port=5212, sender_comp_id="demo.blackbull.7654321",
            role=SessionRole.TRADE, username="custom-user",
        )
        assert config.username == "custom-user"

    def test_logon_carries_username_before_password(self):
        config = FixSessionConfig(
            host="h", port=5212, sender_comp_id="demo.blackbull.7654321",
            role=SessionRole.TRADE, password="pw",
        )
        raw = build_logon(config, 1)
        assert b"553=7654321" in raw
        assert raw.index(b"553=") < raw.index(b"554=")

    def test_single_component_sender_comp_id_yields_itself_as_username(self):
        # SenderCompID is mandatory, so a derived username is always present;
        # a single-component ID simply yields itself.
        plain = FixSessionConfig(
            host="h", port=5212, sender_comp_id="justlogin", role=SessionRole.TRADE
        )
        assert plain.username == "justlogin"


class TestEnvConfig:
    def test_from_env_reads_settings(self, monkeypatch):
        monkeypatch.setenv("BLACKBULL_FIX_HOST", "demo.cfixapi.com")
        monkeypatch.setenv("BLACKBULL_FIX_TRADE_PORT", "5212")
        monkeypatch.setenv("BLACKBULL_FIX_QUOTE_PORT", "5211")
        monkeypatch.setenv("BLACKBULL_FIX_SENDER_COMP_ID", "demo.blackbull.TESTACCOUNT")
        monkeypatch.setenv("BLACKBULL_FIX_PASSWORD", "pw-from-env")

        trade = FixSessionConfig.from_env("TRADE")
        assert (trade.host, trade.port, trade.role) == ("demo.cfixapi.com", 5212, SessionRole.TRADE)
        assert trade.password == "pw-from-env"
        assert "pw-from-env" not in repr(trade)

        quote = FixSessionConfig.from_env(SessionRole.QUOTE)
        assert quote.port == 5211

    def test_from_env_names_the_missing_variable(self, monkeypatch):
        monkeypatch.delenv("BLACKBULL_FIX_HOST", raising=False)
        with pytest.raises(KeyError, match="BLACKBULL_FIX_HOST"):
            FixSessionConfig.from_env("TRADE")

    def test_use_ssl_parsing(self, monkeypatch):
        monkeypatch.setenv("BLACKBULL_FIX_HOST", "h")
        monkeypatch.setenv("BLACKBULL_FIX_TRADE_PORT", "5212")
        monkeypatch.setenv("BLACKBULL_FIX_SENDER_COMP_ID", "s")
        monkeypatch.setenv("BLACKBULL_FIX_USE_SSL", "false")
        assert FixSessionConfig.from_env("TRADE").use_ssl is False


class TestPerSessionCredentials:
    """cTrader issues a SEPARATE credential set per connection type, so the
    price and trade sessions may carry different passwords."""

    @pytest.fixture(autouse=True)
    def _base_env(self, monkeypatch):
        monkeypatch.setenv("BLACKBULL_FIX_HOST", "demo.cfixapi.com")
        monkeypatch.setenv("BLACKBULL_FIX_QUOTE_PORT", "5211")
        monkeypatch.setenv("BLACKBULL_FIX_TRADE_PORT", "5212")
        monkeypatch.setenv("BLACKBULL_FIX_SENDER_COMP_ID", "demo.blackbull.7654321")
        for name in (
            "BLACKBULL_FIX_PASSWORD", "BLACKBULL_FIX_QUOTE_PASSWORD",
            "BLACKBULL_FIX_TRADE_PASSWORD", "BLACKBULL_FIX_QUOTE_USERNAME",
            "BLACKBULL_FIX_TRADE_USERNAME", "BLACKBULL_FIX_QUOTE_SENDER_COMP_ID",
            "BLACKBULL_FIX_TRADE_SENDER_COMP_ID",
        ):
            monkeypatch.delenv(name, raising=False)

    def test_shared_password_used_when_no_override(self, monkeypatch):
        monkeypatch.setenv("BLACKBULL_FIX_PASSWORD", "shared-pw")
        assert FixSessionConfig.from_env("QUOTE").password == "shared-pw"
        assert FixSessionConfig.from_env("TRADE").password == "shared-pw"

    def test_per_session_password_wins(self, monkeypatch):
        monkeypatch.setenv("BLACKBULL_FIX_PASSWORD", "shared-pw")
        monkeypatch.setenv("BLACKBULL_FIX_QUOTE_PASSWORD", "quote-pw")
        monkeypatch.setenv("BLACKBULL_FIX_TRADE_PASSWORD", "trade-pw")
        assert FixSessionConfig.from_env("QUOTE").password == "quote-pw"
        assert FixSessionConfig.from_env("TRADE").password == "trade-pw"

    def test_per_session_password_overrides_even_without_shared(self, monkeypatch):
        monkeypatch.setenv("BLACKBULL_FIX_TRADE_PASSWORD", "trade-only")
        quote = FixSessionConfig.from_env("QUOTE")
        assert quote.password == ""
        assert FixSessionConfig.from_env("TRADE").password == "trade-only"

    def test_per_session_sender_comp_id_wins(self, monkeypatch):
        monkeypatch.setenv("BLACKBULL_FIX_QUOTE_SENDER_COMP_ID", "demo.blackbull.1111111")
        assert FixSessionConfig.from_env("QUOTE").sender_comp_id == "demo.blackbull.1111111"
        # trade falls back to the shared value
        assert FixSessionConfig.from_env("TRADE").sender_comp_id == "demo.blackbull.7654321"

    def test_per_session_username_wins(self, monkeypatch):
        monkeypatch.setenv("BLACKBULL_FIX_QUOTE_USERNAME", "override-user")
        assert FixSessionConfig.from_env("QUOTE").username == "override-user"

    def test_missing_sender_comp_id_is_reported_clearly(self, monkeypatch):
        monkeypatch.delenv("BLACKBULL_FIX_SENDER_COMP_ID", raising=False)
        with pytest.raises(KeyError, match="SENDER_COMP_ID"):
            FixSessionConfig.from_env("TRADE")
