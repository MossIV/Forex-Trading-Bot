"""Strategies: the pluggable signal generators.

A strategy sees candles and its own parameters. It cannot place orders, read the
account, or touch the broker (R-7.1) — that separation is what makes the risk
manager able to veto it.
"""

from strategies.base import Strategy, StrategyContext, StrategyError
from strategies.bollinger_meanrev import BollingerMeanReversion
from strategies.ma_crossover import MaCrossover
from strategies.ml_stub import MlStub
from strategies.registry import StrategyRegistry, build_strategies, load_strategy

__all__ = [
    "Strategy",
    "StrategyContext",
    "StrategyError",
    "StrategyRegistry",
    "load_strategy",
    "build_strategies",
    "MaCrossover",
    "BollingerMeanReversion",
    "MlStub",
]
