"""Backtesting: bar replay, cost application, and the trade record.

Phase 3's engine proves the **arithmetic**. It is not a validation harness — purged
walk-forward, CPCV, PBO and deflated Sharpe are Phase 4 — so nothing this package
produces is evidence of edge.
"""

from backtest.engine import (
    BacktestConfig,
    BacktestResult,
    FixedLotSizing,
    Trade,
    run_backtest,
)

__all__ = [
    "BacktestConfig",
    "BacktestResult",
    "Trade",
    "run_backtest",
    "FixedLotSizing",
]
