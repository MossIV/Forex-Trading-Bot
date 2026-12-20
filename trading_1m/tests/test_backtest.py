"""Unit tests for historical bar caching, CSV loading, backtesting, and metrics."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import time as time_mod
from types import SimpleNamespace

import pytest

from trading_1m.backtest import (
    BacktestEngine,
    BlackScholesProxyPricingModel,
    HistoricalOptionBarPricingModel,
    bs_price_and_greeks,
)
from trading_1m.backtest_data import BarCache, fetch_historical_bars, load_bars_from_csv
from trading_1m.config import DataFeedChoice
from trading_1m.main import TradingBot
from trading_1m.models import ET_TZ, BarData, OptionSideType, Signal, SignalType
from trading_1m.strategy import VwapReclaimRejectionStrategy
from trading_1m.tests.conftest import make_bar, make_et_dt


class _FakeStockClient:
    def __init__(self, bars_by_day: dict[date, list[SimpleNamespace]]) -> None:
        self.bars_by_day = bars_by_day
        self.calls: list[object] = []

    def get_stock_bars(self, req: object) -> SimpleNamespace:
        self.calls.append(req)
        start_et = req.start.astimezone(ET_TZ).date()  # type: ignore[attr-defined]
        end_et = req.end.astimezone(ET_TZ).date()  # type: ignore[attr-defined]
        out: list[SimpleNamespace] = []
        for day, day_bars in sorted(self.bars_by_day.items()):
            if start_et <= day <= end_et:
                out.extend(day_bars)
        return SimpleNamespace(data={"SPY": out})


def test_bar_cache_hits_avoid_redundant_api_calls(tmp_path) -> None:
    d1 = date(2026, 1, 5)
    d2 = date(2026, 1, 6)
    raw = {
        d1: [
            SimpleNamespace(
                symbol="SPY",
                timestamp=make_et_dt(2026, 1, 5, 9, 30).astimezone(timezone.utc),
                open=500.0,
                high=500.5,
                low=499.8,
                close=500.2,
                volume=10_000,
                vwap=500.1,
                trade_count=100,
            )
        ],
        d2: [
            SimpleNamespace(
                symbol="SPY",
                timestamp=make_et_dt(2026, 1, 6, 9, 30).astimezone(timezone.utc),
                open=501.0,
                high=501.5,
                low=500.8,
                close=501.2,
                volume=12_000,
                vwap=501.1,
                trade_count=120,
            )
        ],
    }
    client = _FakeStockClient(raw)
    cache = BarCache(tmp_path / "cache")

    bars_first = fetch_historical_bars(
        "SPY",
        d1,
        d2,
        stock_client=client,
        feed=DataFeedChoice.IEX,
        cache=cache,
    )
    assert len(bars_first) == 2
    assert len(client.calls) == 1
    assert all(b.timestamp.tzinfo == ET_TZ for b in bars_first)
    assert cache.has_day("SPY", d1)
    assert cache.has_day("SPY", d2)

    # Second run makes zero API calls, even without a client.
    bars_second = fetch_historical_bars(
        "SPY",
        d1,
        d2,
        stock_client=None,
        cache=cache,
    )
    assert bars_second == bars_first
    assert len(client.calls) == 1


def test_load_bars_from_csv_normalizes_utc_to_et_and_rejects_naive(tmp_path) -> None:
    csv_ok = tmp_path / "bars_utc.csv"
    csv_ok.write_text(
        "timestamp,open,high,low,close,volume,vwap\n"
        "2026-01-05T14:30:00Z,500.0,500.5,499.9,500.3,1000,500.2\n"
        "2026-01-05T14:31:00+00:00,500.3,500.8,500.1,500.6,1500,\n",
        encoding="utf-8",
    )
    bars = load_bars_from_csv(csv_ok, symbol="SPY")
    assert len(bars) == 2
    assert bars[0].timestamp == make_et_dt(2026, 1, 5, 9, 30)
    assert bars[1].timestamp == make_et_dt(2026, 1, 5, 9, 31)
    assert bars[1].vwap is None

    csv_naive = tmp_path / "bars_naive.csv"
    csv_naive.write_text(
        "timestamp,open,high,low,close,volume\n"
        "2026-01-05T09:30:00,500.0,500.5,499.9,500.3,1000\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="timezone-aware"):
        load_bars_from_csv(csv_naive, symbol="SPY")


def _build_synthetic_session(
    session_date: date,
    *,
    num_bars: int = 80,
    base_price: float = 500.0,
) -> list[BarData]:
    bars: list[BarData] = []
    start_dt = datetime(session_date.year, session_date.month, session_date.day, 9, 30, tzinfo=ET_TZ)
    for i in range(num_bars):
        ts = start_dt + timedelta(minutes=i)
        if i < 20:
            # Flat consolidation around 500
            o = base_price + (0.05 if i % 2 == 0 else -0.05)
            c = base_price - (0.05 if i % 2 == 0 else -0.05)
            vol = 1000.0
        elif i == 20:
            # Dip below VWAP before reclaim
            o = base_price - 0.1
            c = base_price - 0.4
            vol = 1000.0
        elif i == 21:
            # Strong VWAP reclaim with RVOL spike
            o = base_price - 0.3
            c = base_price + 0.6
            vol = 3500.0
        elif 22 <= i <= 35:
            # Trend up then pull back
            o = base_price + 0.6 + (i - 22) * 0.12
            c = o + 0.1
            vol = 1200.0
        elif i == 36:
            # Rejection bar below VWAP with volume spike
            o = base_price + 0.2
            c = base_price - 0.9
            vol = 4000.0
        else:
            o = base_price - 0.4 + ((i % 4) - 2) * 0.08
            c = o + (0.05 if i % 2 == 0 else -0.05)
            vol = 1100.0
        h = max(o, c) + 0.15
        l = min(o, c) - 0.15
        bars.append(
            BarData(
                symbol="SPY",
                timestamp=ts,
                open=round(o, 2),
                high=round(h, 2),
                low=round(l, 2),
                close=round(c, 2),
                volume=vol,
                vwap=round((o + c) / 2.0, 2),
            )
        )
    return bars


@pytest.mark.asyncio
async def test_backtest_signal_parity_with_trading_bot(bot_config) -> None:
    bot_config.risk.state_file = None
    bot_config.strategy.rvol_threshold = 1.5
    bot_config.strategy.min_bars_since_open = 20
    bars = _build_synthetic_session(date(2026, 1, 5), num_bars=60)

    current_clock = [bars[0].timestamp]

    class _SpyStrategy(VwapReclaimRejectionStrategy):
        def __init__(self, cfg) -> None:
            super().__init__(cfg)
            self.recorded: list[Signal] = []

        def evaluate(self, snapshot, position, *, now_et=None):
            sig = super().evaluate(snapshot, position, now_et=now_et)
            self.recorded.append(sig)
            return sig

    bot_strategy = _SpyStrategy(bot_config.strategy)
    bot = TradingBot(
        bot_config,
        dry_run=True,
        strategy=bot_strategy,
        clock=lambda: current_clock[0],
    )
    for bar in bars:
        current_clock[0] = bar.timestamp
        await bot.handle_bar(bar)

    # Match dry-run's static $1.50 pricing so position state & exit signals also align identically.
    class _StaticDryRunPricing:
        def select_and_quote(self, side, spot, ts_et, dte):
            from trading_1m.models import OptionQuote
            sym = f"SPY260105{'C' if side == OptionSideType.CALL else 'P'}00500000"
            q = OptionQuote(symbol=sym, bid_price=1.49, ask_price=1.50, bid_size=10, ask_size=10, timestamp=ts_et)
            return sym, q, 500.0, 0

        def quote_symbol(self, symbol, spot, ts_et):
            from trading_1m.models import OptionQuote
            return OptionQuote(symbol=symbol, bid_price=1.50, ask_price=1.50, bid_size=10, ask_size=10, timestamp=ts_et)

    bot_config.options.slippage_offset = 0.0
    engine = BacktestEngine(bot_config, pricing_model=_StaticDryRunPricing())
    res = engine.run(bars)

    assert [(s.timestamp, s.signal_type, s.reason) for s in res.signals] == [
        (s.timestamp, s.signal_type, s.reason) for s in bot_strategy.recorded
    ]


def test_backtest_zero_lookahead_bias(bot_config) -> None:
    bot_config.risk.state_file = None
    bars = _build_synthetic_session(date(2026, 1, 5), num_bars=60)
    cutoff_idx = 30
    cutoff_ts = bars[cutoff_idx].timestamp

    mutated = list(bars)
    for idx in range(cutoff_idx + 1, len(mutated)):
        b = mutated[idx]
        mutated[idx] = BarData(
            symbol=b.symbol,
            timestamp=b.timestamp,
            open=b.open + 40.0,
            high=b.high + 45.0,
            low=b.low + 35.0,
            close=b.close + 42.0,
            volume=b.volume * 10.0,
            vwap=b.vwap + 40.0 if b.vwap else None,
        )

    res_orig = BacktestEngine(bot_config).run(bars)
    res_mut = BacktestEngine(bot_config).run(mutated)

    orig_prefix = [(s.timestamp, s.signal_type, s.reason) for s in res_orig.signals if s.timestamp <= cutoff_ts]
    mut_prefix = [(s.timestamp, s.signal_type, s.reason) for s in res_mut.signals if s.timestamp <= cutoff_ts]
    assert orig_prefix == mut_prefix

    orig_trades = [t for t in res_orig.trades if t.exit_time <= cutoff_ts]
    mut_trades = [t for t in res_mut.trades if t.exit_time <= cutoff_ts]
    assert orig_trades == mut_trades


def test_historical_option_bar_pricing_model_fallback() -> None:
    ts = make_et_dt(2026, 1, 5, 10, 0)
    sym = "SPY260105C00500000"

    class _FakeOptClient:
        def get_option_bars(self, req):
            return SimpleNamespace(
                data={
                    sym: [SimpleNamespace(timestamp=ts, close=2.40)]
                }
            )

    model = HistoricalOptionBarPricingModel(
        _FakeOptClient(),
        BlackScholesProxyPricingModel(underlying_symbol="SPY", spread_pct=0.02),
    )
    chosen_sym, q_bar, _, _ = model.select_and_quote(OptionSideType.CALL, 500.0, ts, 0)
    assert chosen_sym == sym
    assert abs(q_bar.mid_price - 2.40) <= 0.02

    # Missing minute falls back to Black-Scholes proxy
    q_fallback = model.quote_symbol(sym, 500.0, ts + timedelta(minutes=1))
    assert q_fallback is not None and q_fallback.is_valid


def test_sixty_day_proxy_backtest_completes_under_10s(bot_config) -> None:
    bot_config.risk.state_file = None
    bars: list[BarData] = []
    cur = date(2026, 1, 5)
    days_added = 0
    while days_added < 60:
        if cur.weekday() < 5:
            bars.extend(_build_synthetic_session(cur, num_bars=390, base_price=500.0 + days_added * 0.2))
            days_added += 1
        cur += timedelta(days=1)

    t0 = time_mod.perf_counter()
    res = BacktestEngine(bot_config).run(bars)
    elapsed = time_mod.perf_counter() - t0
    assert res.bars_processed == 60 * 390
    assert elapsed < 10.0, f"60-day backtest took {elapsed:.2f}s (expected < 10s)"

