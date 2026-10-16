"""Phase 4 validation tests, and **G-4**.

**G-4: the harness fails a deliberately overfit control strategy.**

The tests below are written in pairs wherever possible — a control the harness MUST reject
next to a genuine effect it MUST accept. A harness that fails everything is as useless as
one that passes everything, and only the pair together rules out both.
"""

from __future__ import annotations

import random

import pytest

from validation.controls import (
    NoiseStrategy,
    noise_matrix,
    noise_returns,
    planted_overfit_matrix,
)
from validation.harness import (
    ValidationCriteria,
    daily_returns,
    return_matrix,
    validate,
)
from validation.ledger import TrialLedger
from validation.metrics import (
    annualised_sharpe,
    deflated_sharpe_ratio,
    expected_max_sharpe,
    max_drawdown,
    moments,
    probabilistic_sharpe_ratio,
    sharpe_ratio,
)
from validation.montecarlo import bootstrap_metric, shuffle_drawdowns
from validation.pbo import probability_of_backtest_overfitting
from validation.splits import cpcv_folds, purged_walk_forward


# --------------------------------------------------------------------------- #
# Metrics
# --------------------------------------------------------------------------- #

class TestSharpe:
    def test_matches_a_hand_computation(self):
        # returns [1, 2, 3]: mean 2, sample sd = sqrt(((1)^2+(0)^2+(1)^2)/2) = 1
        # SR = 2 / 1 = 2.0
        assert sharpe_ratio([1.0, 2.0, 3.0]) == pytest.approx(2.0)

    def test_zero_variance_is_nan_not_infinity(self):
        # An infinite Sharpe would propagate silently through every later calculation.
        assert sharpe_ratio([1.0, 1.0, 1.0]) != sharpe_ratio([1.0, 1.0, 1.0])

    def test_annualisation_scales_by_root_periods(self):
        assert annualised_sharpe([1.0, 2.0, 3.0], 252) == pytest.approx(2.0 * (252 ** 0.5))

    def test_negative_for_a_losing_series(self):
        assert sharpe_ratio([-1.0, -2.0, -3.0]) == pytest.approx(-2.0)


class TestMoments:
    def test_known_skew_and_kurtosis(self):
        # For [-1, 1, -1, 1]: mean 0, sample sd = sqrt(4/3) = 1.1547
        # kurtosis = mean(((x - 0) / 1.1547)^4) = (1/1.1547)^4 = 0.5625
        _, skew, kurt = moments([-1.0, 1.0, -1.0, 1.0])
        assert skew == pytest.approx(0.0, abs=1e-9)
        assert kurt == pytest.approx(0.5625, abs=1e-9)

    def test_normal_ish_series_has_kurtosis_near_three(self):
        rng = random.Random(3)
        _, _, kurt = moments([rng.gauss(0, 1) for _ in range(20_000)])
        assert kurt == pytest.approx(3.0, abs=0.15)


class TestProbabilisticSharpe:
    def test_a_zero_sharpe_is_about_a_coin_flip(self):
        assert probabilistic_sharpe_ratio(0.0, 1000) == pytest.approx(0.5, abs=1e-9)

    def test_a_high_sharpe_on_many_observations_is_confident(self):
        assert probabilistic_sharpe_ratio(0.2, 1000) > 0.99

    def test_the_same_sharpe_on_few_observations_is_not(self):
        # 0.2 per observation over 20 samples says almost nothing.
        assert probabilistic_sharpe_ratio(0.2, 20) < 0.85

    def test_raises_the_benchmark_required(self):
        assert (probabilistic_sharpe_ratio(0.2, 500, benchmark=0.3)
                < probabilistic_sharpe_ratio(0.2, 500, benchmark=0.0))


class TestExpectedMaxSharpe:
    def test_one_trial_has_no_selection_bias(self):
        assert expected_max_sharpe(1, 0.04) == 0.0

    def test_grows_with_the_number_of_trials(self):
        assert expected_max_sharpe(100, 0.04) > expected_max_sharpe(10, 0.04) > 0

    def test_the_seven_configuration_claim(self):
        """Research doc 04: ~7 configs can manufacture an in-sample Sharpe of 1.0 from nothing.

        Worked through, that claim fixes the implied across-trial Sharpe spread:
        with sd = 0.72 the expected best of 7 configurations is
        ``0.72 x 1.3875 = 0.999``. So the cited figure is not a loose warning — it is a
        specific statement about how much spread in trial results is enough to fake a
        Sharpe of 1.0, and it takes less than people assume.
        """
        assert expected_max_sharpe(7, 0.72 ** 2) == pytest.approx(1.0, abs=0.05)

    def test_a_narrower_spread_needs_more_trials_to_fake_the_same_sharpe(self):
        # The same 1.0 is reachable at a smaller spread, but only with far more trials —
        # which is why the trial count has to be recorded rather than estimated.
        narrow = 0.35
        trials_needed = next(
            n for n in range(2, 5000)
            if expected_max_sharpe(n, narrow ** 2) >= 1.0
        )
        assert trials_needed > 50
        assert expected_max_sharpe(7, narrow ** 2) < 1.0


class TestDeflatedSharpe:
    def test_a_good_sharpe_survives_one_trial(self):
        assert deflated_sharpe_ratio(0.2, 1000, 0.0, 3.0,
                                     n_trials=1, variance_of_sharpe=0.0) > 0.99

    def test_the_same_sharpe_dies_after_many_trials(self):
        # The identical result, but now we know 500 configurations were tried.
        after_many = deflated_sharpe_ratio(0.2, 1000, 0.0, 3.0,
                                           n_trials=500, variance_of_sharpe=0.04)
        assert after_many < 0.95
        assert after_many < deflated_sharpe_ratio(0.2, 1000, 0.0, 3.0,
                                                  n_trials=1, variance_of_sharpe=0.04)

    def test_more_trials_monotonically_worse(self):
        values = [
            deflated_sharpe_ratio(0.15, 800, 0.0, 3.0, n_trials=n, variance_of_sharpe=0.04)
            for n in (1, 5, 20, 100, 500)
        ]
        assert values == sorted(values, reverse=True)


class TestDrawdown:
    def test_measures_peak_to_trough(self):
        # 100 -> 120 -> 90: the fall from 120 to 90 is 25%.
        assert max_drawdown([100, 120, 90]) == pytest.approx(0.25)

    def test_a_monotonic_rise_has_none(self):
        assert max_drawdown([100, 110, 120]) == 0.0


# --------------------------------------------------------------------------- #
# Trial ledger
# --------------------------------------------------------------------------- #

class TestLedger:
    def test_counts_every_trial_including_bad_ones(self, tmp_path):
        ledger = TrialLedger(tmp_path / "l.json")
        for i, sr in enumerate([0.9, -0.4, 0.1, -1.2]):
            ledger.record(strategy="s", params={"n": i}, symbols=["EURUSD"],
                          in_sample_sharpe=sr, in_sample_net=0.0, in_sample_trades=10)
        assert ledger.n_trials == 4

    def test_variance_is_across_trials(self, tmp_path):
        ledger = TrialLedger(tmp_path / "l.json")
        for sr in (0.0, 1.0):
            ledger.record(strategy="s", params={}, symbols=["EURUSD"],
                          in_sample_sharpe=sr, in_sample_net=0.0, in_sample_trades=10)
        # sample variance of [0, 1] is 0.5
        assert ledger.variance_of_sharpe == pytest.approx(0.5)

    def test_persists_across_reopening(self, tmp_path):
        path = tmp_path / "l.json"
        first = TrialLedger(path)
        first.record(strategy="s", params={"a": 1}, symbols=["EURUSD"],
                     in_sample_sharpe=0.5, in_sample_net=1.0, in_sample_trades=5)
        first.save()
        reopened = TrialLedger(path)
        assert reopened.n_trials == 1
        assert reopened.trials[0].params == {"a": 1}

    def test_a_trial_identity_includes_its_params(self, tmp_path):
        # Two configurations differing only in a parameter are DIFFERENT trials; a ledger
        # that collapsed them would under-count and under-deflate.
        ledger = TrialLedger(tmp_path / "l.json")
        a = ledger.record(strategy="s", params={"p": 1}, symbols=["EURUSD"],
                          in_sample_sharpe=0.1, in_sample_net=0, in_sample_trades=1)
        b = ledger.record(strategy="s", params={"p": 2}, symbols=["EURUSD"],
                          in_sample_sharpe=0.2, in_sample_net=0, in_sample_trades=1)
        assert a.key != b.key

    def test_empty_ledger_has_no_variance(self, tmp_path):
        assert TrialLedger(tmp_path / "l.json").variance_of_sharpe == 0.0


# --------------------------------------------------------------------------- #
# Splits — no leakage
# --------------------------------------------------------------------------- #

class TestPurgedWalkForward:
    def test_produces_the_requested_fold_count(self):
        folds = purged_walk_forward(1000, n_folds=5)
        assert len(folds) == 5

    def test_test_blocks_never_overlap(self):
        folds = purged_walk_forward(1000, n_folds=5)
        seen: set[int] = set()
        for fold in folds:
            assert not (set(fold.test) & seen), "test blocks must be disjoint"
            seen |= set(fold.test)

    def test_training_always_precedes_testing(self):
        # Deployment only ever has the past. A fold where train follows test would be
        # reporting skill that could not have been acted on.
        for fold in purged_walk_forward(1000, n_folds=5):
            assert max(fold.train) < min(fold.test)

    def test_purging_removes_the_observations_next_to_the_test_set(self):
        folds = purged_walk_forward(1000, n_folds=5, purge=20)
        for fold in folds:
            assert len(fold.purged) == 20
            assert not (set(fold.train) & set(fold.purged))
            assert max(fold.purged) == min(fold.test) - 1

    def test_no_purge_means_no_gap(self):
        folds = purged_walk_forward(1000, n_folds=5, purge=0)
        assert all(fold.purged == () for fold in folds)

    def test_training_grows_with_each_fold(self):
        folds = purged_walk_forward(1000, n_folds=5)
        sizes = [len(f.train) for f in folds]
        assert sizes == sorted(sizes)


class TestCpcv:
    def test_gives_the_expected_number_of_combinations(self):
        # C(6, 2) = 15
        assert len(cpcv_folds(600, n_blocks=6, n_test_blocks=2)) == 15

    def test_every_block_is_tested_equally_often(self):
        folds = cpcv_folds(600, n_blocks=6, n_test_blocks=2)
        counts = [0] * 6
        for fold in folds:
            for index in fold.test:
                counts[index // 100] += 1
        assert len(set(counts)) == 1, "blocks must be symmetric"

    def test_train_and_test_are_disjoint(self):
        for fold in cpcv_folds(600, n_blocks=6, n_test_blocks=2, purge=10, embargo=5):
            assert not (set(fold.train) & set(fold.test))

    def test_purge_and_embargo_remove_adjacent_observations(self):
        folds = cpcv_folds(600, n_blocks=6, n_test_blocks=2, purge=10, embargo=5)
        fold = folds[0]
        test = set(fold.test)
        excluded = set(fold.purged) | set(fold.embargoed)
        # every purged/embargoed position sits near a test block and out of training
        assert not (excluded & set(fold.train))
        for index in fold.purged:
            assert index + 10 in test or any(index + k in test for k in range(1, 11))

    def test_odd_block_counts_are_refused(self):
        with pytest.raises(ValueError, match="even"):
            cpcv_folds(600, n_blocks=5, n_test_blocks=2)


# --------------------------------------------------------------------------- #
# PBO — does selection carry information?
# --------------------------------------------------------------------------- #

def edge_matrix(n_obs: int, n_configs: int, *, seed: int = 5, edge: float = 0.35):
    """A matrix where the LAST column has a genuine, persistent edge."""
    rng = random.Random(seed)
    matrix = [[rng.gauss(0, 1.0) for _ in range(n_configs)] for _ in range(n_obs)]
    for t in range(n_obs):
        matrix[t][-1] = rng.gauss(edge, 0.4)
    return matrix


class TestPbo:
    def test_pure_noise_is_near_a_coin_flip(self):
        # Nothing to select, so the in-sample winner's out-of-sample rank is arbitrary.
        pbo = probability_of_backtest_overfitting(noise_matrix(600, 12, seed=2), n_blocks=10)
        assert 0.15 <= pbo.pbo <= 0.85

    def test_a_planted_overfit_is_flagged(self):
        """The control: a column fitted to the in-sample half must be caught."""
        pbo = probability_of_backtest_overfitting(
            planted_overfit_matrix(600, 12, seed=2), n_blocks=10)
        assert pbo.pbo > 0.5, f"planted overfit slipped through at PBO={pbo.pbo:.3f}"

    def test_a_genuine_edge_is_not_flagged(self):
        """The contrast: the harness must be able to PASS something, not just fail things."""
        pbo = probability_of_backtest_overfitting(edge_matrix(600, 12), n_blocks=10)
        assert pbo.pbo < 0.35, f"a real edge was rejected at PBO={pbo.pbo:.3f}"

    def test_degradation_is_reported(self):
        pbo = probability_of_backtest_overfitting(
            planted_overfit_matrix(600, 12, seed=2), n_blocks=10)
        assert pbo.degradation < 0, "a planted overfit should give back its in-sample gain"

    def test_a_single_configuration_is_refused(self):
        with pytest.raises(ValueError, match="at least 2 configurations"):
            probability_of_backtest_overfitting(noise_matrix(100, 1))


# --------------------------------------------------------------------------- #
# Monte Carlo
# --------------------------------------------------------------------------- #

class TestMonteCarlo:
    def test_bootstrap_brackets_the_observed_value(self):
        rng = random.Random(11)
        returns = [rng.gauss(0.1, 1.0) for _ in range(400)]
        result = bootstrap_metric(returns, iterations=500, seed=3)
        assert result.p05 <= result.p50 <= result.p95
        assert result.worst <= result.observed <= result.best

    def test_sequence_matters_for_drawdown(self):
        """Net P&L is order-independent; DRAWDOWN IS NOT — which is the whole point."""
        returns = [-1.0] * 5 + [2.0] * 5
        assert sum(returns) == pytest.approx(sum(reversed(returns)))
        result = shuffle_drawdowns(returns, iterations=800, seed=1)
        assert result.best < result.observed or result.observed > result.p05

    def test_a_clean_rise_needs_no_shuffling(self):
        result = shuffle_drawdowns([1.0] * 20, iterations=200, seed=1)
        assert result.observed == 0.0 and result.worst == 0.0


# --------------------------------------------------------------------------- #
# G-4 — the gate
# --------------------------------------------------------------------------- #

class FakeTrade:
    """Minimal stand-in for a Trade, for matrix construction."""

    def __init__(self, day, net):
        self.exit_time = day
        self.net = net


class TestGateG4HarnessRejectsOverfit:
    def _ledger(self, tmp_path, sharpes):
        ledger = TrialLedger(tmp_path / "ledger.json")
        for i, sr in enumerate(sharpes):
            ledger.record(strategy="control", params={"seed": i}, symbols=["EURUSD"],
                          in_sample_sharpe=sr, in_sample_net=0.0, in_sample_trades=200)
        return ledger

    def test_control_a_planted_overfit_matrix_is_rejected_by_pbo(self):
        """The overfit is built by construction, with no strategy machinery involved, so
        this tests the STATISTICS rather than the engine."""
        matrix = planted_overfit_matrix(800, 15, seed=4)
        pbo = probability_of_backtest_overfitting(matrix, n_blocks=10)
        assert pbo.pbo > 0.5

    def test_control_b_the_best_of_many_noise_configs_is_rejected_by_deflation(self):
        """The null made explicit: N pure-noise configurations, and the best of them must
        not clear the deflated bar."""
        matrix = noise_matrix(1200, 40, seed=9)
        # score each configuration by its Sharpe over the whole period — i.e. what a
        # naive search would rank on
        sharpes = [sharpe_ratio([row[n] for row in matrix]) for n in range(40)]
        best = max(s for s in sharpes if s == s)

        import statistics
        dsr = deflated_sharpe_ratio(
            best, len(matrix), 0.0, 3.0,
            n_trials=40, variance_of_sharpe=statistics.variance(sharpes),
        )
        assert dsr < 0.95, (
            f"the best of 40 pure-noise configurations cleared the 0.95 deflated bar "
            f"(DSR={dsr:.4f}) — the harness is measuring something other than skill"
        )

    def test_control_c_a_real_strategy_rejects_noise_end_to_end(self, tmp_path):
        """End-to-end through the harness: a noise series must not produce a PASS."""
        from datetime import date, timedelta

        rng = random.Random(21)
        days = [date(2024, 1, 1) + timedelta(days=i) for i in range(300)]
        trades_by_config = {
            f"noise_{n}": [FakeTrade(days[i], rng.gauss(0.0, 1.0)) for i in range(300)]
            for n in range(12)
        }
        # plant one overfit column so there is a spuriously attractive winner
        for i, day in enumerate(days[:150]):
            trades_by_config["noise_0"][i] = FakeTrade(day, rng.gauss(3.0, 0.2))
        trades_by_config["noise_0"] = [
            t if i < 150 else FakeTrade(days[i], rng.gauss(-3.0, 0.2))
            for i, t in enumerate(trades_by_config["noise_0"])
        ]

        selected = [rng.gauss(0.0, 1.0) for _ in range(400)]
        ledger = self._ledger(tmp_path, [rng.gauss(0, 1) for _ in range(12)])

        verdict = validate(
            selected_returns=selected,
            oos_returns=[rng.gauss(0.0, 1.0) for _ in range(200)],
            trades_by_config=trades_by_config,
            ledger=ledger,
            initial_equity=1700.0,
        )
        assert not verdict.passed, "the harness passed a pure-noise control"
        names = {c.name for c in verdict.failures}
        assert "deflated_sharpe" in names
        assert verdict.pbo is not None and verdict.pbo.pbo > 0.5

    def test_the_harness_can_also_pass_a_genuine_edge(self, tmp_path):
        """Stated as a test because a harness that only ever fails is not a filter."""
        from datetime import date, timedelta

        rng = random.Random(31)
        days = [date(2024, 1, 1) + timedelta(days=i) for i in range(400)]
        trades_by_config = {
            "real": [FakeTrade(day, rng.gauss(0.5, 1.0)) for day in days],
            **{f"noise_{n}": [FakeTrade(day, rng.gauss(0.0, 1.0)) for day in days]
               for n in range(8)},
        }
        # the real configuration's own returns, with a consistent positive drift
        selected = [rng.gauss(0.5, 1.0) for _ in range(1200)]
        ledger = TrialLedger(tmp_path / "l.json")
        for i in range(9):
            ledger.record(strategy="s", params={"n": i}, symbols=["EURUSD"],
                          in_sample_sharpe=0.5 if i == 0 else 0.0,
                          in_sample_net=0.0, in_sample_trades=400)

        verdict = validate(
            selected_returns=selected,
            oos_returns=[rng.gauss(0.5, 1.0) for _ in range(500)],
            trades_by_config=trades_by_config,
            ledger=ledger,
            initial_equity=1700.0,
        )
        assert verdict.passed, (
            "the harness rejected a strong, persistent edge:\n" + verdict.describe()
        )


class TestNoiseStrategy:
    def test_it_is_a_real_strategy_with_parameters(self):
        from core.contracts import Timeframe
        strategy = NoiseStrategy(symbols=["EURUSD"], timeframe=Timeframe.H4,
                                 params={"seed": 3, "probability": 0.5})
        assert strategy.seed == 3
        assert strategy.get_required_history_length() > 0

    def test_different_seeds_produce_a_grid(self):
        from core.contracts import Timeframe
        a = NoiseStrategy(symbols=["EURUSD"], timeframe=Timeframe.H4, params={"seed": 1})
        b = NoiseStrategy(symbols=["EURUSD"], timeframe=Timeframe.H4, params={"seed": 2})
        assert a.seed != b.seed and a.name == b.name
