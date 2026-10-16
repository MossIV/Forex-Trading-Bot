"""Strategy contract, registry, and the reference strategies.

The invariant under test throughout is **G-2**: every directional signal carries a
stop and a target, on the correct side of entry. That failure is silent in
production — in the prior project it produced a bot that ran happily and never
traded — so it is asserted here for every strategy rather than once for the base
class.
"""

from __future__ import annotations

import pytest

from core.contracts import Candle, Direction, Signal, Timeframe, utcnow
from data.feed import SyntheticFeed
from strategies.base import Strategy, StrategyContext, StrategyError
from strategies.bollinger_meanrev import BollingerMeanReversion
from strategies.ma_crossover import MaCrossover
from strategies.ml_stub import MlStub, default_model
from strategies.registry import StrategyRegistry, build_strategies, load_strategy
from strategies.signal_log import SignalLog, summarise

UNIVERSE = ["EURUSD"]


def series(symbol="EURUSD", bars=400, timeframe=Timeframe.H4, seed=7) -> list[Candle]:
    return SyntheticFeed(seed=seed).fetch(symbol, timeframe, bars=bars)


def collect(strategy: Strategy, candles: list[Candle]) -> list[tuple[int, Candle, Signal]]:
    """Run a strategy the way the engine will, returning (index, bar, signal)."""
    required = strategy.get_required_history_length()
    out = []
    for index in range(len(candles)):
        history = candles[: index + 1]
        if len(history) < required:
            continue
        for signal in strategy.on_bar(candles[index], history):
            out.append((index, candles[index], signal))
    return out


ALL_STRATEGIES = [MaCrossover, BollingerMeanReversion, MlStub]


# --------------------------------------------------------------------------- #
# The ABC
# --------------------------------------------------------------------------- #

class TestStrategyAbc:
    def test_abc_cannot_be_instantiated(self):
        with pytest.raises(TypeError):
            Strategy(symbols=["EURUSD"])           # type: ignore[abstract]

    def test_requires_at_least_one_symbol(self):
        with pytest.raises(StrategyError, match="at least one symbol"):
            MaCrossover(symbols=[])

    def test_symbols_are_normalised(self):
        assert MaCrossover(symbols=["eurusd"]).symbols == ["EURUSD"]

    def test_unknown_parameter_is_rejected_loudly(self):
        with pytest.raises(StrategyError, match="unknown parameter"):
            MaCrossover(symbols=UNIVERSE, params={"fast_period": 5, "typo_period": 9})

    def test_defaults_are_applied_when_no_params_given(self):
        strategy = MaCrossover(symbols=UNIVERSE)
        assert strategy.fast_period == 12 and strategy.slow_period == 26

    def test_A_supplied_parameter_overrides_the_default(self):
        assert MaCrossover(symbols=UNIVERSE, params={"fast_period": 5}).fast_period == 5

    def test_declared_params_lists_the_tunables(self):
        params = MaCrossover.declared_params()
        assert {"fast_period", "slow_period", "atr_period"} <= params
        assert "name" not in params

    def test_ma_crossover_rejects_inverted_periods(self):
        with pytest.raises(ValueError, match="must be <"):
            MaCrossover(symbols=UNIVERSE, params={"fast_period": 30, "slow_period": 10})

    def test_bollinger_rejects_nonpositive_std(self):
        with pytest.raises(ValueError, match="num_std"):
            BollingerMeanReversion(symbols=UNIVERSE, params={"num_std": 0})

    def test_signal_helper_stamps_identity(self):
        strategy = MaCrossover(symbols=UNIVERSE)
        candle = series(bars=1)[0]
        signal = strategy.signal(symbol="EURUSD", direction=Direction.FLAT,
                                 timestamp=candle.timestamp)
        assert signal.strategy_id == strategy.name
        assert signal.timeframe is strategy.timeframe
        assert signal.timestamp == candle.timestamp

    def test_signal_helper_clamps_strength(self):
        strategy = MaCrossover(symbols=UNIVERSE)
        assert strategy.signal(symbol="EURUSD", direction=Direction.FLAT, strength=5.0).strength == 1.0
        assert strategy.signal(symbol="EURUSD", direction=Direction.FLAT, strength=-3.0).strength == 0.0

    def test_on_init_receives_a_context(self):
        strategy = MaCrossover(symbols=UNIVERSE)
        strategy.on_init(StrategyContext("EURUSD", Timeframe.H4))
        assert strategy.timeframe is Timeframe.H4


# --------------------------------------------------------------------------- #
# Registry — R-8.3
# --------------------------------------------------------------------------- #

class TestRegistry:
    @pytest.mark.parametrize("module,expected", [
        ("strategies.ma_crossover", MaCrossover),
        ("strategies.bollinger_meanrev", BollingerMeanReversion),
        ("strategies.ml_stub", MlStub),
    ])
    def test_loads_by_module_path(self, module, expected):
        assert load_strategy(module) is expected

    def test_discovery_finds_classes_defined_in_the_module(self):
        assert MaCrossover in StrategyRegistry.discover("strategies.ma_crossover")

    def test_imported_base_classes_are_not_mistaken_for_strategies(self):
        # `Strategy` is imported into every strategy module; it must not be offered.
        assert Strategy not in StrategyRegistry.discover("strategies.ma_crossover")

    def test_the_package_itself_is_ambiguous_and_says_so(self):
        # Guards the D-001 lesson: a path must point at the strategy's own module,
        # not a package that happens to contain several.
        with pytest.raises(StrategyError, match="several strategies|no concrete"):
            StrategyRegistry.load("strategies")

    def test_bad_module_path_names_the_path(self):
        with pytest.raises(StrategyError, match="cannot import"):
            load_strategy("strategies.does_not_exist")

    def test_module_without_a_strategy_is_a_clear_error(self):
        with pytest.raises(StrategyError, match="no concrete Strategy"):
            load_strategy("strategies.indicators")

    def test_instantiate_builds_a_configured_instance(self):
        strategy = StrategyRegistry.instantiate(
            "strategies.ma_crossover", symbols=["eurusd"], timeframe=Timeframe.H4,
            params={"fast_period": 5},
        )
        assert isinstance(strategy, MaCrossover)
        assert strategy.fast_period == 5
        assert strategy.symbols == ["EURUSD"]


class TestBuildFromConfig:
    def test_builds_each_entry(self):
        built = build_strategies([
            {"module": "strategies.ma_crossover", "symbols": ["EURUSD"], "timeframe": "H4"},
            {"module": "strategies.bollinger_meanrev", "symbols": ["GBPUSD"], "timeframe": "D1"},
        ])
        assert len(built) == 2
        assert isinstance(built[0], MaCrossover)
        assert built[1].timeframe is Timeframe.D1

    def test_missing_module_is_rejected(self):
        with pytest.raises(StrategyError, match="no 'module'"):
            build_strategies([{"symbols": ["EURUSD"]}])

    def test_missing_symbols_is_rejected(self):
        # A silently missing strategy is a silently missing edge.
        with pytest.raises(StrategyError, match="no 'symbols'"):
            build_strategies([{"module": "strategies.ma_crossover"}])

    def test_unknown_timeframe_is_rejected(self):
        with pytest.raises(StrategyError, match="unknown timeframe"):
            build_strategies([{"module": "strategies.ma_crossover", "symbols": ["EURUSD"],
                               "timeframe": "H7"}])


# --------------------------------------------------------------------------- #
# G-2 applied to every strategy
# --------------------------------------------------------------------------- #

class TestGateG2AcrossStrategies:
    @pytest.mark.parametrize("strategy_class", ALL_STRATEGIES)
    def test_required_history_is_positive(self, strategy_class):
        assert strategy_class(symbols=UNIVERSE).get_required_history_length() > 0

    @pytest.mark.parametrize("strategy_class", ALL_STRATEGIES)
    def test_no_signals_before_warmup(self, strategy_class):
        strategy = strategy_class(symbols=UNIVERSE)
        required = strategy.get_required_history_length()
        candles = series(bars=required + 5)
        for index in range(required - 1):
            assert strategy.on_bar(candles[index], candles[: index + 1]) == []

    @pytest.mark.parametrize("strategy_class", ALL_STRATEGIES)
    def test_every_signal_carries_sl_and_tp(self, strategy_class):
        strategy = strategy_class(symbols=UNIVERSE)
        emitted = collect(strategy, series())
        assert emitted, f"{strategy_class.__name__} emitted nothing to check"
        for _, _, signal in emitted:
            assert signal.suggested_sl is not None, f"{strategy_class.__name__} signal without SL"
            assert signal.suggested_tp is not None, f"{strategy_class.__name__} signal without TP"

    @pytest.mark.parametrize("strategy_class", ALL_STRATEGIES)
    def test_stops_are_on_the_correct_side_of_entry(self, strategy_class):
        strategy = strategy_class(symbols=UNIVERSE)
        emitted = collect(strategy, series())
        assert emitted
        for _, bar, signal in emitted:
            if signal.direction is Direction.LONG:
                assert signal.suggested_sl < bar.close < signal.suggested_tp
            elif signal.direction is Direction.SHORT:
                assert signal.suggested_sl > bar.close > signal.suggested_tp

    @pytest.mark.parametrize("strategy_class", ALL_STRATEGIES)
    def test_signals_are_never_flat(self, strategy_class):
        # Strategies propose entries; exits are the risk manager's business.
        for _, _, signal in collect(strategy_class(symbols=UNIVERSE), series()):
            assert signal.direction in (Direction.LONG, Direction.SHORT)

    @pytest.mark.parametrize("strategy_class", ALL_STRATEGIES)
    def test_strength_is_bounded(self, strategy_class):
        for _, _, signal in collect(strategy_class(symbols=UNIVERSE), series()):
            assert 0.0 <= signal.strength <= 1.0

    @pytest.mark.parametrize("strategy_class", ALL_STRATEGIES)
    def test_timestamps_come_from_the_bar_not_the_clock(self, strategy_class):
        for _, bar, signal in collect(strategy_class(symbols=UNIVERSE), series()):
            assert signal.timestamp == bar.timestamp


# --------------------------------------------------------------------------- #
# Strategy-specific behaviour
# --------------------------------------------------------------------------- #

class TestMaCrossover:
    def test_direction_agrees_with_the_average_gap(self):
        for _, _, signal in collect(MaCrossover(symbols=UNIVERSE), series()):
            gap = signal.metadata["fast"] - signal.metadata["slow"]
            if signal.direction is Direction.LONG:
                assert gap > 0
            else:
                assert gap < 0

    def test_stops_are_atr_scaled(self):
        strategy = MaCrossover(symbols=UNIVERSE)
        for _, bar, signal in collect(strategy, series()):
            atr_value = signal.metadata["atr"]
            if signal.direction is Direction.LONG:
                expected = bar.close - strategy.atr_stop_multiple * atr_value
                assert signal.suggested_sl == pytest.approx(expected)

    def test_emits_both_directions_on_a_long_series(self):
        directions = {s.direction for _, _, s in collect(MaCrossover(symbols=UNIVERSE), series(bars=900))}
        assert Direction.LONG in directions and Direction.SHORT in directions


class TestBollingerMeanReversion:
    def test_long_signals_are_below_the_lower_band(self):
        # The inversion rule: oversold -> LONG. Reading it the other way is the
        # classic mean-reversion bug.
        for _, bar, signal in collect(BollingerMeanReversion(symbols=UNIVERSE), series(bars=900)):
            if signal.direction is Direction.LONG:
                assert bar.close < signal.metadata["lower"]

    def test_short_signals_are_above_the_upper_band(self):
        for _, bar, signal in collect(BollingerMeanReversion(symbols=UNIVERSE), series(bars=900)):
            if signal.direction is Direction.SHORT:
                assert bar.close > signal.metadata["upper"]

    def test_reports_the_bands_it_used(self):
        emitted = collect(BollingerMeanReversion(symbols=UNIVERSE), series(bars=900))
        assert emitted
        _, _, signal = emitted[0]
        assert signal.metadata["upper"] > signal.metadata["middle"] > signal.metadata["lower"]

    def test_extension_filter_can_silence_it(self):
        # A zero tolerance should reject everything rather than trade extremes.
        strict = BollingerMeanReversion(symbols=UNIVERSE,
                                        params={"max_extension_fraction": 0.0})
        assert collect(strict, series(bars=600)) == []


class TestMlStub:
    def test_default_model_is_bounded(self):
        assert -1.0 <= default_model([0.0, 0.5]) <= 1.0

    def test_a_bullish_model_produces_long_signals(self):
        strategy = MlStub(symbols=UNIVERSE, model=lambda features: 0.9)
        emitted = collect(strategy, series())
        assert emitted and all(s.direction is Direction.LONG for _, _, s in emitted)

    def test_a_bearish_model_produces_short_signals(self):
        strategy = MlStub(symbols=UNIVERSE, model=lambda features: -0.9)
        emitted = collect(strategy, series())
        assert emitted and all(s.direction is Direction.SHORT for _, _, s in emitted)

    def test_an_undecided_model_emits_nothing(self):
        strategy = MlStub(symbols=UNIVERSE, model=lambda features: 0.01)
        assert collect(strategy, series()) == []

    def test_the_model_is_named_in_metadata(self):
        strategy = MlStub(symbols=UNIVERSE, model=lambda features: 0.9)
        _, _, signal = collect(strategy, series())[0]
        assert signal.metadata["model"] == "<lambda>"

    def test_features_are_returns_not_prices(self):
        strategy = MlStub(symbols=UNIVERSE)
        features = strategy.build_features(series(bars=5))
        assert all(abs(f) < 1.0 for f in features), "returns should be small, not price levels"


# --------------------------------------------------------------------------- #
# Signal logging
# --------------------------------------------------------------------------- #

class TestSignalLog:
    def test_records_and_counts(self, tmp_path):
        log_path = tmp_path / "signals.jsonl"
        with SignalLog(log_path) as log:
            for _, _, signal in collect(MaCrossover(symbols=UNIVERSE), series()):
                log.record(signal)
            log.close()
            summary = log.summary
            rows = log.read_back()
        assert summary.signals_emitted == len(rows) > 0
        assert summary.by_strategy["ma_crossover"] == summary.signals_emitted

    def test_contract_rejects_a_directional_signal_without_stops(self):
        """G-2 is enforced at construction, not merely checked afterwards.

        This is stronger than a validation pass: a strategy *cannot* emit a
        directional signal lacking SL/TP, so the failure mode that produced a
        silently-never-trading bot in the prior project is unreachable.
        """
        with pytest.raises(ValueError, match="must carry suggested_sl and suggested_tp"):
            Signal(
                symbol="EURUSD", direction=Direction.LONG, strength=1.0,
                timeframe=Timeframe.H4, strategy_id="bad", timestamp=utcnow(),
            )

    def test_log_still_flags_one_if_it_ever_slipped_through(self, tmp_path):
        # Defence in depth. The contract makes this unreachable today, so forge a
        # signal by bypassing the frozen dataclass, purely to prove the log's own
        # check has not rotted.
        forged = Signal(
            symbol="EURUSD", direction=Direction.LONG, strength=1.0,
            timeframe=Timeframe.H4, strategy_id="bad", timestamp=utcnow(),
            suggested_sl=1.09, suggested_tp=1.11,
        )
        object.__setattr__(forged, "suggested_sl", None)
        with SignalLog(tmp_path / "s.jsonl") as log:
            log.record(forged)
            assert log.summary.missing_stops
            assert log.summary.ok is False

    def test_written_rows_carry_sl_and_tp(self, tmp_path):
        with SignalLog(tmp_path / "s.jsonl") as log:
            for _, _, signal in collect(MaCrossover(symbols=UNIVERSE), series()):
                log.record(signal)
            log.close()
            rows = log.read_back()
        assert rows
        assert all(row["suggested_sl"] is not None and row["suggested_tp"] is not None
                   for row in rows)

    def test_summarise_matches_the_log(self):
        signals = [s for _, _, s in collect(MaCrossover(symbols=UNIVERSE), series())]
        summary = summarise(signals)
        assert summary.signals_emitted == len(signals)
        assert summary.ok
