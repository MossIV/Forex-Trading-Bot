"""D-075 5-Macro Risk-Parity Trend signal engine and rebalance planner (pure, zero-I/O).

Implements the exact strategy that achieved the project's first 5-gate PASS across 18.9 years
(2008–2026, including 2008 GFC, 2020 COVID, and 2022 bear market) on Alpaca 1× Cash:

  Risky macro sleeves : SPY (US Equities), TLT (20y Treasuries), GLD (Gold),
                        DBC (Broad Commodities), UUP (US Dollar Index)
  Cash safe harbor    : BIL (0–3m T-Bills, M3/M4) or SHY (1–3y Treasuries, M1)
  Trend rule          : Sleeve is active iff 63d AND 126d total return > cash ETF return
  Weighting           : Inverse 20d realized volatility scaled to target portfolio vol
                        assuming conservative average pairwise correlation 0.35:
                        per_sleeve_vol = target_vol / sqrt(n + n*(n-1)*0.35)
                        w_i = min(max_sleeve_weight, (per_sleeve_vol / vol20_i) * ks_scale)
  Idle capital        : 100% of remaining weight allocated to cash safe harbor (`BIL`/`SHY`)
  KillSwitch (D-010)  : At >= 10% drawdown from equity high-water mark, rotates 100% into
                        the cash safe harbor (exiting all risky sleeves cleanly).
"""
from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field
from datetime import date
from typing import Mapping, Sequence

from broker.alpaca_client import AlpacaAsset, AlpacaPosition, AlpacaQuote
from core.contracts import Candle
from risk.killswitch import KillDecision

__all__ = [
    "RISKY_SLEEVES",
    "MacroRiskParityConfig",
    "PRESETS",
    "SleeveDiagnostics",
    "TargetAllocation",
    "PlannedOrder",
    "RebalancePlan",
    "compute_target_allocation",
    "build_rebalance_plan",
]

RISKY_SLEEVES: tuple[str, ...] = ("SPY", "TLT", "GLD", "DBC", "UUP")


@dataclass(frozen=True)
class MacroRiskParityConfig:
    preset: str = "m3"
    sleeves: tuple[str, ...] = RISKY_SLEEVES
    cash_symbol: str = "BIL"
    rebalance_cadence: str = "weekly"    # 'weekly' | 'biweekly'
    fast_lookback_days: int = 63
    slow_lookback_days: int = 126
    vol_lookback_days: int = 20
    target_vol: float = 0.07
    assumed_correlation: float = 0.35
    max_sleeve_weight: float = 0.35
    deadband: float = 0.02
    min_vol_floor: float = 0.02
    max_data_staleness_days: int = 6
    max_spread_bps: float = 25.0
    min_order_usd: float = 2.00
    buy_cash_buffer_fraction: float = 0.005

    @property
    def all_symbols(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*self.sleeves, self.cash_symbol)))


PRESETS: dict[str, MacroRiskParityConfig] = {
    "m1": MacroRiskParityConfig(
        preset="m1",
        cash_symbol="SHY",
        rebalance_cadence="weekly",
        target_vol=0.07,
        deadband=0.00,
    ),
    "m3": MacroRiskParityConfig(
        preset="m3",
        cash_symbol="BIL",
        rebalance_cadence="weekly",
        target_vol=0.07,
        deadband=0.02,
    ),
    "m4": MacroRiskParityConfig(
        preset="m4",
        cash_symbol="BIL",
        rebalance_cadence="biweekly",
        target_vol=0.07,
        deadband=0.02,
    ),
}


@dataclass(frozen=True)
class SleeveDiagnostics:
    symbol: str
    last_bar_date: date
    last_close: float
    ret_fast: float
    ret_slow: float
    vol_ann: float
    active: bool
    raw_weight: float
    final_weight: float


@dataclass(frozen=True)
class TargetAllocation:
    as_of_date: date
    cash_symbol: str
    weights: dict[str, float]
    diagnostics: list[SleeveDiagnostics]
    halted_to_cash: bool


@dataclass(frozen=True)
class PlannedOrder:
    symbol: str
    side: str                       # 'sell' | 'buy'
    client_order_id: str
    notional_usd: float | None      # set for fractional notional orders
    qty: float | None               # set for full exits (zero dust!) or non-fractionable assets
    estimated_usd: float
    current_weight: float
    target_weight: float
    reference_price: float
    spread_bps: float | None
    reason: str


@dataclass(frozen=True)
class RebalancePlan:
    rebal_date: date
    as_of_date: date
    preset: str
    budget_usd: float
    allocation: TargetAllocation
    sells: list[PlannedOrder] = field(default_factory=list)
    buys: list[PlannedOrder] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    @property
    def all_orders(self) -> list[PlannedOrder]:
        return [*self.sells, *self.buys]

    @property
    def total_sell_usd(self) -> float:
        return sum(o.estimated_usd for o in self.sells)

    @property
    def total_buy_usd(self) -> float:
        return sum(o.estimated_usd for o in self.buys)


def _trailing_stats(
    symbol: str,
    bars: Sequence[Candle],
    as_of_date: date,
    cfg: MacroRiskParityConfig,
) -> tuple[date, float, float, float, float]:
    """Compute strictly causal (last_date, close, ret_fast, ret_slow, vol_ann) <= as_of_date."""
    eligible = sorted(
        (b for b in bars if b.timestamp.date() <= as_of_date),
        key=lambda b: b.timestamp,
    )
    need = max(cfg.slow_lookback_days, cfg.vol_lookback_days) + 1
    if len(eligible) < need:
        raise ValueError(
            f"{symbol}: only {len(eligible)} daily bars <= {as_of_date}; need at least {need} "
            "for causal 126d trend + 20d vol (refusing to guess)"
        )
    last_date = eligible[-1].timestamp.date()
    age_days = (as_of_date - last_date).days
    if age_days > cfg.max_data_staleness_days:
        raise ValueError(
            f"{symbol}: latest bar is {last_date} ({age_days}d before {as_of_date}, "
            f"limit {cfg.max_data_staleness_days}d); refusing to trade on stale data"
        )

    closes = [b.close for b in eligible]
    c_now = closes[-1]
    c_fast = closes[-1 - cfg.fast_lookback_days]
    c_slow = closes[-1 - cfg.slow_lookback_days]
    if c_now <= 0 or c_fast <= 0 or c_slow <= 0:
        raise ValueError(f"{symbol}: non-positive close price in lookback window")

    ret_fast = c_now / c_fast - 1.0
    ret_slow = c_now / c_slow - 1.0

    # Trailing 20 daily simple returns (exact match to D-075 realized_vol_ann)
    vwin = cfg.vol_lookback_days
    rets = [
        closes[i] / closes[i - 1] - 1.0
        for i in range(len(closes) - vwin, len(closes))
    ]
    vol_ann = statistics.stdev(rets) * math.sqrt(252.0)
    return last_date, c_now, ret_fast, ret_slow, vol_ann


def compute_target_allocation(
    bars_by_sym: Mapping[str, Sequence[Candle]],
    as_of_date: date,
    cfg: MacroRiskParityConfig,
    *,
    current_weights: Mapping[str, float] | None = None,
    kill_decision: KillDecision | None = None,
) -> TargetAllocation:
    """Compute strictly causal target portfolio weights using bars <= as_of_date."""
    missing = [s for s in cfg.all_symbols if s not in bars_by_sym]
    if missing:
        raise ValueError(f"Missing daily bar history for required symbols: {missing}")

    cash_d, cash_c, cash_rf, cash_rs, cash_v = _trailing_stats(
        cfg.cash_symbol, bars_by_sym[cfg.cash_symbol], as_of_date, cfg
    )

    sleeve_stats: dict[str, tuple[date, float, float, float, float]] = {}
    for sym in cfg.sleeves:
        sleeve_stats[sym] = _trailing_stats(sym, bars_by_sym[sym], as_of_date, cfg)

    halted = kill_decision is not None and not kill_decision.allow_new_entries
    size_scale = kill_decision.size_factor if kill_decision is not None else 1.0

    raw_weights: dict[str, float] = {}
    active_flags: dict[str, bool] = {}

    if halted:
        for sym in cfg.sleeves:
            active_flags[sym] = False
            raw_weights[sym] = 0.0
    else:
        active_list: list[tuple[str, float]] = []
        for sym in cfg.sleeves:
            _, _, rf, rs, vol = sleeve_stats[sym]
            is_act = (rf > cash_rf) and (rs > cash_rs) and (vol > cfg.min_vol_floor)
            active_flags[sym] = is_act
            if is_act:
                active_list.append((sym, vol))

        if active_list:
            n_act = len(active_list)
            denom = math.sqrt(n_act + n_act * (n_act - 1) * cfg.assumed_correlation)
            per_sleeve_vol = cfg.target_vol / denom
            for sym, vol in active_list:
                raw_weights[sym] = min(cfg.max_sleeve_weight, (per_sleeve_vol / vol) * size_scale)
            tot_r = sum(raw_weights.values())
            if tot_r > 1.0:
                raw_weights = {s: w / tot_r for s, w in raw_weights.items()}
        for sym in cfg.sleeves:
            raw_weights.setdefault(sym, 0.0)

    # Apply weight deadband on risky sleeves (NEVER suppresses a 0% exit or KillSwitch halt!)
    final_risky: dict[str, float] = {}
    cur_w = dict(current_weights or {})
    if cfg.deadband > 0.0 and not halted:
        for sym in cfg.sleeves:
            tw = raw_weights[sym]
            cw = max(0.0, float(cur_w.get(sym, 0.0)))
            if tw > 0.0 and cw > 0.0 and abs(tw - cw) < cfg.deadband:
                final_risky[sym] = cw
            else:
                final_risky[sym] = tw
        tot_r = sum(final_risky.values())
        if tot_r > 1.0:
            final_risky = {s: w / tot_r for s, w in final_risky.items()}
    else:
        final_risky = dict(raw_weights)

    tot_risky = sum(final_risky.values())
    cash_weight = max(0.0, 1.0 - tot_risky)

    weights: dict[str, float] = {s: w for s, w in final_risky.items() if w > 1e-6}
    if cash_weight > 1e-6:
        weights[cfg.cash_symbol] = cash_weight

    diagnostics: list[SleeveDiagnostics] = []
    for sym in cfg.sleeves:
        ld, lc, rf, rs, vol = sleeve_stats[sym]
        diagnostics.append(SleeveDiagnostics(
            symbol=sym,
            last_bar_date=ld,
            last_close=lc,
            ret_fast=rf,
            ret_slow=rs,
            vol_ann=vol,
            active=active_flags[sym],
            raw_weight=raw_weights[sym],
            final_weight=final_risky[sym],
        ))
    diagnostics.append(SleeveDiagnostics(
        symbol=cfg.cash_symbol,
        last_bar_date=cash_d,
        last_close=cash_c,
        ret_fast=cash_rf,
        ret_slow=cash_rs,
        vol_ann=cash_v,
        active=True,
        raw_weight=max(0.0, 1.0 - sum(raw_weights.values())),
        final_weight=cash_weight,
    ))

    return TargetAllocation(
        as_of_date=as_of_date,
        cash_symbol=cfg.cash_symbol,
        weights=weights,
        diagnostics=diagnostics,
        halted_to_cash=halted,
    )


def build_rebalance_plan(
    *,
    rebal_date: date,
    budget_usd: float,
    allocation: TargetAllocation,
    positions: Mapping[str, AlpacaPosition],
    prices: Mapping[str, float],
    cfg: MacroRiskParityConfig,
    quotes: Mapping[str, AlpacaQuote] | None = None,
    assets: Mapping[str, AlpacaAsset] | None = None,
    order_tag: str = "v1",
) -> RebalancePlan:
    """Turn target weights into an executable sell-first rebalance order plan."""
    if budget_usd <= 0:
        raise ValueError(f"budget_usd must be positive, got {budget_usd}")

    quotes_map = quotes or {}
    assets_map = assets or {}
    sells: list[PlannedOrder] = []
    buys: list[PlannedOrder] = []
    skipped: list[str] = []

    managed_syms = sorted(set(cfg.all_symbols) | (set(positions.keys()) & set(cfg.all_symbols)))

    # Apply conservative 0.5% cash buffer on target buy allocations so 1x cash market orders
    # never fail due to intraminute price ticks.
    investable_usd = budget_usd * (1.0 - cfg.buy_cash_buffer_fraction)

    for sym in managed_syms:
        pos = positions.get(sym)
        cur_val = pos.market_value if pos is not None else 0.0
        cur_qty = pos.qty if pos is not None else 0.0
        cur_w = cur_val / investable_usd if investable_usd > 0 else 0.0
        tgt_w = allocation.weights.get(sym, 0.0)
        tgt_val = investable_usd * tgt_w if tgt_w > 0 else 0.0

        px = prices.get(sym) or (pos.current_price if pos is not None else 0.0)
        if px <= 0:
            skipped.append(f"{sym}: missing positive reference price")
            continue

        asset = assets_map.get(sym)
        if asset is not None and not asset.tradable:
            skipped.append(f"{sym}: asset marked not tradable by broker")
            continue
        is_frac = asset.fractionable if asset is not None else True

        q = quotes_map.get(sym)
        spr_bps = q.spread_bps if q is not None else None

        delta_usd = tgt_val - cur_val
        if abs(delta_usd) < cfg.min_order_usd:
            if tgt_w == 0.0 and cur_qty > 0.0 and cur_val >= 0.01:
                # Full exit of tiny residual position via exact qty (no notional < $1 error)
                pass
            else:
                skipped.append(f"{sym}: delta ${delta_usd:+.2f} < min ${cfg.min_order_usd:.2f} (hold)")
                continue

        # Pre-trade spread guard: refuse wide spreads on buys/trims (never block full KillSwitch exit!)
        if spr_bps is not None and spr_bps > cfg.max_spread_bps and not (allocation.halted_to_cash and tgt_w == 0.0):
            skipped.append(
                f"{sym}: live spread {spr_bps:.1f} bps > guard {cfg.max_spread_bps:.1f} bps (deferred)"
            )
            continue

        side = "sell" if delta_usd < 0 else "buy"
        cid = f"mrp-{cfg.preset}-{rebal_date.strftime('%Y%m%d')}-{sym}-{side}-{order_tag}"

        if side == "sell":
            sell_usd = abs(delta_usd)
            is_full_exit = (tgt_w <= 1e-6) or (cur_val - sell_usd < cfg.min_order_usd)
            if is_full_exit and cur_qty > 0:
                sells.append(PlannedOrder(
                    symbol=sym,
                    side="sell",
                    client_order_id=cid,
                    notional_usd=None,
                    qty=cur_qty,
                    estimated_usd=cur_val,
                    current_weight=cur_w,
                    target_weight=0.0,
                    reference_price=px,
                    spread_bps=spr_bps,
                    reason="full_exit" if tgt_w <= 1e-6 else "exit_residual",
                ))
            elif is_frac:
                sells.append(PlannedOrder(
                    symbol=sym,
                    side="sell",
                    client_order_id=cid,
                    notional_usd=round(sell_usd, 2),
                    qty=None,
                    estimated_usd=round(sell_usd, 2),
                    current_weight=cur_w,
                    target_weight=tgt_w,
                    reference_price=px,
                    spread_bps=spr_bps,
                    reason="trim_weight",
                ))
            else:
                whole_q = math.floor(sell_usd / px)
                if whole_q < 1:
                    skipped.append(f"{sym}: non-fractionable trim < 1 share")
                    continue
                sells.append(PlannedOrder(
                    symbol=sym,
                    side="sell",
                    client_order_id=cid,
                    notional_usd=None,
                    qty=float(whole_q),
                    estimated_usd=whole_q * px,
                    current_weight=cur_w,
                    target_weight=tgt_w,
                    reference_price=px,
                    spread_bps=spr_bps,
                    reason="trim_whole_shares",
                ))
        else:
            buy_usd = delta_usd
            if is_frac:
                buys.append(PlannedOrder(
                    symbol=sym,
                    side="buy",
                    client_order_id=cid,
                    notional_usd=round(buy_usd, 2),
                    qty=None,
                    estimated_usd=round(buy_usd, 2),
                    current_weight=cur_w,
                    target_weight=tgt_w,
                    reference_price=px,
                    spread_bps=spr_bps,
                    reason="entry_or_topup",
                ))
            else:
                whole_q = math.floor(buy_usd / px)
                if whole_q < 1:
                    skipped.append(f"{sym}: non-fractionable buy < 1 share")
                    continue
                buys.append(PlannedOrder(
                    symbol=sym,
                    side="buy",
                    client_order_id=cid,
                    notional_usd=None,
                    qty=float(whole_q),
                    estimated_usd=whole_q * px,
                    current_weight=cur_w,
                    target_weight=tgt_w,
                    reference_price=px,
                    spread_bps=spr_bps,
                    reason="buy_whole_shares",
                ))

    return RebalancePlan(
        rebal_date=rebal_date,
        as_of_date=allocation.as_of_date,
        preset=cfg.preset,
        budget_usd=budget_usd,
        allocation=allocation,
        sells=sells,
        buys=buys,
        skipped=skipped,
    )
