"""Unit tests for AlpacaClient paper-only safety lock, parsing, and quote math."""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from broker.alpaca_client import (
    LIVE_TRADING_HOST,
    PAPER_TRADING_HOST,
    AlpacaAuthError,
    AlpacaClient,
    AlpacaQuote,
    _parse_ts,
)


class TestPaperSafetyLock:
    def test_default_is_paper_host(self):
        c = AlpacaClient("k", "s")
        assert c.is_paper is True
        assert c.trading_host == PAPER_TRADING_HOST
        c.close()

    def test_live_host_rejected_by_default(self, monkeypatch):
        monkeypatch.delenv("ALPACA_ALLOW_LIVE", raising=False)
        with pytest.raises(AlpacaAuthError, match="paper-only safety lock"):
            AlpacaClient("k", "s", trading_host=LIVE_TRADING_HOST)

    def test_live_host_rejected_without_env_confirmation(self, monkeypatch):
        monkeypatch.delenv("ALPACA_ALLOW_LIVE", raising=False)
        with pytest.raises(AlpacaAuthError, match="paper-only safety lock"):
            AlpacaClient("k", "s", trading_host=LIVE_TRADING_HOST, allow_live=True)

    def test_live_host_allowed_only_with_both_flag_and_env(self, monkeypatch):
        monkeypatch.setenv("ALPACA_ALLOW_LIVE", "YES_I_UNDERSTAND")
        c = AlpacaClient("k", "s", trading_host=LIVE_TRADING_HOST, allow_live=True)
        assert c.is_paper is False
        c.close()

    def test_empty_keys_rejected(self):
        with pytest.raises(AlpacaAuthError):
            AlpacaClient("", "secret")


class TestParsingAndQuotes:
    def test_nanosecond_rfc3339_timestamp_parsed_to_utc(self):
        dt = _parse_ts("2026-11-21T06:21:21.089361253-05:00")
        assert dt == datetime(2026, 11, 21, 11, 21, 21, 89361, tzinfo=timezone.utc)

    def test_quote_mid_and_spread_bps(self):
        q = AlpacaQuote("SPY", bid=499.95, ask=500.05, timestamp=datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc))
        assert q.mid == pytest.approx(500.0)
        assert q.spread_usd == pytest.approx(0.10)
        assert q.spread_bps == pytest.approx(2.0)

    def test_order_validation_rejects_under_one_dollar_notional(self):
        c = AlpacaClient("k", "s")
        with pytest.raises(ValueError, match="notional"):
            c.submit_market_order(symbol="SPY", side="buy", client_order_id="cid-1", notional_usd=0.50)
        with pytest.raises(ValueError, match="exactly one"):
            c.submit_market_order(symbol="SPY", side="buy", client_order_id="cid-1", notional_usd=10.0, qty=1.0)
        c.close()

    def test_list_dividend_activities_parses_and_paginates(self):
        c = AlpacaClient("k", "s")
        calls = []

        def fake_req(host, method, path, *, params=None, json_body=None):
            calls.append((path, dict(params or {})))
            if "page_token" not in (params or {}):
                return [
                    {"id": "act-1", "symbol": "bil", "date": "2026-12-01", "net_amount": "4.20", "qty": "13.13", "per_share_amount": "0.32"},
                    {"id": "act-2", "symbol": "SPY", "date": "2026-12-18", "net_amount": "2.15"},
                ]
            return []

        c._request = fake_req  # type: ignore[method-assign]
        divs = c.list_dividend_activities(after_date=date(2026, 11, 23), page_size=2)
        c.close()

        assert len(divs) == 2
        assert divs[0].activity_id == "act-1"
        assert divs[0].symbol == "BIL"
        assert divs[0].pay_date == date(2026, 12, 1)
        assert divs[0].net_amount == pytest.approx(4.20)
        assert divs[1].symbol == "SPY"
        assert len(calls) == 2
        assert calls[0][0] == "/v2/account/activities/DIV"
        assert calls[1][1]["page_token"] == "act-2"
