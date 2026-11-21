"""Scoring a candidate over **two windows**, because one number has now misled twice.

**The problem this exists to fix.** Every candidate in this project has at some point been
judged on a whole-sample figure, and twice that figure was the whole story and the wrong one:

* **D-050** — the compression-pullback pattern's *sign* was set by the era. Twelve of fourteen
  variants were negative in folds 0, 1 and 2, and the two that "passed" had escaped that loss by
  chance rather than by design.
* **D-056** — time-series momentum posted **+895 over twenty-one years**, and was reported as
  the first positive result in the project. Restricted to the last five and a half years, the
  *same configuration* loses **−1,386**. The profit came from the earlier period, and the
  finding had to be withdrawn (D-057).

Both times the split was what exposed it, and both times it was applied *after* the claim had
been made. So it becomes the default: every candidate is scored on the full sample **and** on a
recent window, and **the recent window is the one that decides.**

**Why the recent window decides.** An edge that existed in 2005–2020 and not since is not
tradeable now. FX momentum in particular is documented as having *decayed* — a retail bot
reading the older literature would be trading something that is no longer there. A full-sample
figure is a historical average of that decay, which is precisely the number least useful for
deciding whether to trade today.

The full sample is still reported, because throwing it away would hide the decay rather than
show it. It just does not get a vote.
"""

from __future__ import annotations

import statistics as st
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Sequence

from validation.metrics import (
    deflated_sharpe_ratio,
    moments,
    sharpe_ratio,
)

__all__ = [
    "WindowScore",
    "WorstCase",
    "Economics",
    "EconomicsPolicy",
    "CandidateScore",
    "score_candidate",
    "compute_worst_case",
    "compute_economics",
    "attribute_by_hold",
    "variance_of_trial_sharpes",
    "drawdown_fraction",
    "DEFAULT_RECENT_YEARS",
]

#: How far back the deciding window reaches. Five years is long enough to contain several
#: regimes and short enough to describe the market being traded now.
DEFAULT_RECENT_YEARS = 5.0

#: A candidate must clear this deflated Sharpe on the deciding window.
DEFLATED_SHARPE_BAR = 0.95

#: The soft drawdown halt (D-010). A window that breaches it is a stop-out, not a strategy.
SOFT_HALT = 0.10


def drawdown_fraction(nets: Sequence[float], balance: float) -> float:
    """Worst peak-to-trough of the cumulative equity, as a fraction of starting balance.

    Trade order matters, so ``nets`` must be chronological.
    """
    equity = peak = balance
    worst = 0.0
    for net in nets:
        equity += net
        peak = max(peak, equity)
        if peak > 0:
            worst = max(worst, (peak - equity) / balance)
    return worst


def _months_spanned(start: datetime, end: datetime) -> list[tuple[int, int]]:
    """Every calendar month the interval touches, inclusive."""
    months: list[tuple[int, int]] = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        months.append((year, month))
        month += 1
        if month > 12:
            month, year = 1, year + 1
    return months or [(start.year, start.month)]


def variance_of_trial_sharpes(scores: Sequence["CandidateScore"]) -> float:
    """The variance of the deciding-window Sharpes across the configurations tried.

    **This is the number the deflation needs, and no search script was supplying it.** The
    deflated Sharpe's benchmark is ``E[max SR] = sqrt(Var(SR_trials)) * (...)``, so with
    ``variance_of_sharpe=0`` the benchmark is **exactly zero whatever the trial count** — which
    makes ``n_trials`` decoration. Measured on a realistic series: DSR 0.8919 at *n* = 1, 7, 50
    and 500 alike with variance 0, and 0.8919 / 0.6477 / 0.4322 / 0.2576 with a variance of 0.01.
    So a declared trial count with no variance does not deflate anything, and every DSR produced
    that way is a plain PSR against zero — a much softer statement than it appears.

    Returns 0.0 when there are fewer than two finite Sharpes, which is the honest answer for a
    single configuration: with one trial there is nothing to correct for.
    """
    values = [s.recent.sharpe for s in scores if s.recent.sharpe == s.recent.sharpe]
    if len(values) < 2:
        return 0.0
    return st.variance(values)


def attribute_by_hold(trades: Sequence) -> dict[tuple[int, int], float]:
    """Spread each trade's net across the months it was **open**, not lumped at its exit.

    **Why this matters for a hold-heavy family.** Bucketing by exit month puts a six-month
    hold's entire P&L into the single month it closed. "Months positive" then measures *exit
    clustering* rather than monthly returns — and carry holds for months, so its exit months
    are sparse by construction. That is why ``tight stop`` read as positive in only 7 of 21
    recent months while earning +1,688 over that window.

    The spread is **equal per month**, not day-weighted. A hold touching one day of March and
    thirty of April gets half in each, which overstates March. Day-weighting would be more
    exact; this is an approximation and is labelled as one.
    """
    buckets: dict[tuple[int, int], float] = {}
    for trade in trades:
        months = _months_spanned(trade.entry_time, trade.exit_time)
        share = trade.net / len(months)
        for key in months:
            buckets[key] = buckets.get(key, 0.0) + share
    return buckets


@dataclass(frozen=True)
class EconomicsPolicy:
    """What a return must beat to be worth the capital, the drawdown and the effort.

    **Why a separate gate exists at all.** The other gates test whether a result is *statistically
    real*: is it better than its history, has it survived its worst case, does it clear
    multiple-testing. None of them asks whether it is worth *doing*. Carry passed four gates and
    returned under 1% a year against a term deposit's 3.5–4% with no drawdown and no work
    (D-064). A harness that cannot say "this is real and pointless" is incomplete.

    **DD-matched hurdle (D-070).** Prior to D-070 this compared a strategy capped at the 10%
    soft halt (D-010) against the raw 9%/yr NZX 50 total return, which carries a 30–50% peak-
    to-trough drawdown (D-064) — implicitly demanding a Calmar ratio ≥ 0.90, 3–5× higher than
    the passive equity alternative (D-069). The honest apples-to-apples passive alternative at
    a 10% drawdown ceiling is a **drawdown-matched blend** of risk-free cash (3.5%, 0% DD) and
    the equity index (9.0% at ``equity_drawdown = 35%``, conservative lower-mid of the 30–50%
    band):

        w_eq   = min(1.0, target_drawdown / equity_drawdown)   = 10% / 35% = 28.6%
        hurdle = risk_free + w_eq * (equity_benchmark - risk_free)
               = 3.5% + (10% / 35%) * (9.0% - 3.5%) = 5.07%/yr (~5.1%/yr at 10% DD)

    Set ``equity_drawdown=None`` to recover the unadjusted raw equity benchmark (9.0%/yr), or
    ``equity_benchmark=None`` to compare against ``risk_free * hurdle_multiple`` alone.
    """

    risk_free: float = 0.035           # NZ 6-month term deposit, ~Sept 2026 (0% DD)
    hurdle_multiple: float = 1.0       # floor multiplier on risk_free (>= 1.0)
    #: Passive equity total return alternative (NZX 50 10y, ~9%/yr in NZD, D-064).
    equity_benchmark: float | None = 0.09
    #: Typical peak-to-trough drawdown of ``equity_benchmark`` (35% = conservative lower-mid of
    #: NZX 50's 30–50% range). ``None`` disables DD-matching and uses ``equity_benchmark`` raw.
    equity_drawdown: float | None = 0.35
    #: Drawdown ceiling the strategy is held to (D-010 10% soft halt).
    target_drawdown: float = SOFT_HALT

    @property
    def dd_matched_equity(self) -> float | None:
        """Return of the passive cash + equity blend matched to ``target_drawdown``."""
        if self.equity_benchmark is None:
            return None
        if self.equity_drawdown is None:
            return self.equity_benchmark
        weight = min(1.0, self.target_drawdown / self.equity_drawdown)
        return self.risk_free + weight * (self.equity_benchmark - self.risk_free)

    @property
    def hurdle(self) -> float:
        """The **higher** of the risk-free floor and the (DD-matched) equity alternative."""
        base = self.risk_free * self.hurdle_multiple
        eq = self.dd_matched_equity
        if eq is None:
            return base
        return max(base, eq)

    def __post_init__(self) -> None:
        if self.risk_free < 0:
            raise ValueError("risk_free cannot be negative")
        if self.hurdle_multiple < 1:
            raise ValueError(
                f"hurdle_multiple {self.hurdle_multiple} < 1 would accept a return below the "
                f"risk-free rate — a strategy that cannot beat a term deposit is not a strategy"
            )
        if self.equity_benchmark is not None and self.equity_benchmark < 0:
            raise ValueError("equity_benchmark cannot be negative")
        if self.equity_drawdown is not None and self.equity_drawdown <= 0:
            raise ValueError("equity_drawdown must be positive")
        if self.target_drawdown <= 0:
            raise ValueError("target_drawdown must be positive")


@dataclass
class Economics:
    """Whether the return justifies the capital it needs.

    ``capital`` is what the strategy *requires*, not what happens to be in the account: if its
    worst historical episode breaches the halt at the tested size, the capital is the larger
    figure the worst-case gate computed (D-062). Judging the return against a smaller balance
    would flatter it.
    """

    net: float
    years: float
    capital: float
    policy: EconomicsPolicy

    @property
    def annual_return(self) -> float:
        """Compounded, so a long window cannot be made to look good by summing."""
        if self.years <= 0 or self.capital <= 0:
            return float("nan")
        return (1.0 + self.net / self.capital) ** (1.0 / self.years) - 1.0

    @property
    def excess(self) -> float:
        return self.annual_return - self.policy.risk_free

    @property
    def hurdle(self) -> float:
        """The policy's hurdle, so a caller need not reach through to it."""
        return self.policy.hurdle

    @property
    def worth_it(self) -> bool:
        return self.annual_return == self.annual_return \
            and self.annual_return >= self.policy.hurdle

    def describe(self) -> str:
        if self.annual_return != self.annual_return:
            return "economics: undefined (no net, no capital, or no span)"
        verdict = "worth it" if self.worth_it else "NOT worth it"
        return (f"economics: {self.annual_return:+.2%}/yr on {self.capital:,.0f} over "
                f"{self.years:.1f}y vs a {self.hurdle:.2%} hurdle — {verdict}")


def compute_economics(net: float, years: float, capital: float,
                      policy: EconomicsPolicy | None = None) -> Economics:
    return Economics(net=net, years=years, capital=capital,
                     policy=policy or EconomicsPolicy())


@dataclass
class WorstCase:
    """What a strategy's own worst historical episode implies about position size.

    **Why this exists alongside the recent-window rule.** That rule was introduced (D-058) to
    catch **decay** — an edge that existed historically and no longer does. It works because
    decay shows up as the recent window being *worse*.

    **Crash risk is the opposite shape.** A crash-prone family looks *better* recently, because
    no crash has occurred, so deciding on the recent window is structurally biased in its
    favour. Carry passed on a five-year period that, by its own history, has not yet contained
    the event that defines its risk (D-061).

    So this asks the other question: **has the strategy survived its own worst case, at a size
    that still earns?** A 49.8% drawdown is not noise to be outweighed by a good recent period —
    it is the most informative number a crash-prone strategy has.
    """

    worst_drawdown: float        # fraction of balance, at the sizing actually tested
    scaling: float               # position-size multiplier that brings it inside the halt
    scaled_net: float            # the deciding window's net, at that scaling
    account_needed: float        # balance at which the tested lot size would be safe

    @property
    def already_inside(self) -> bool:
        return self.worst_drawdown <= SOFT_HALT

    @property
    def survivable(self) -> bool:
        """The worst historical episode must stay inside the halt **at the size tested**.

        Scaling the position down *would* fix it — and that is precisely why this must not be
        treated as a pass. A strategy sized at 0.2× is **not the configuration that was
        measured**: its trades, its fill prices and its costs are those of the tested size, and
        the scaled return is an extrapolation rather than a result. Admitting it here would be
        the same error as reading a whole-sample figure as a live expectation.

        So the gate is binary on the tested size, and the scaling is reported as the **next
        step**: re-run at that size and let it be judged on its own evidence.

        The first version of this property was ``scaling > 0 and scaled_net > 0``, which is
        vacuously true whenever the deciding window passes — a positive net stays positive when
        multiplied by a positive factor. A check that cannot fail is worse than none, because it
        implies a protection that is not there.
        """
        return self.worst_drawdown <= SOFT_HALT

    def describe(self) -> str:
        if self.already_inside:
            return (f"worst case {self.worst_drawdown:.1%} — inside the {SOFT_HALT:.0%} halt "
                    f"at the tested size")
        return (f"worst case {self.worst_drawdown:.1%} at the tested size, which BREACHES the "
                f"{SOFT_HALT:.0%} halt; re-test at {self.scaling:.2f}x "
                f"(account ~{self.account_needed:,.0f}) — extrapolated net there "
                f"{self.scaled_net:+.2f}")


@dataclass
class WindowScore:
    """One window's worth of evidence."""

    label: str
    trades: int = 0
    net: float = 0.0
    periods: int = 0
    periods_positive: int = 0
    worst_drawdown: float = 0.0
    sharpe: float = float("nan")
    deflated_sharpe: float = float("nan")
    _nets: list[float] = field(default_factory=list, repr=False)

    @property
    def majority_positive(self) -> bool:
        return self.periods > 0 and self.periods_positive > self.periods / 2

    @property
    def inside_halt(self) -> bool:
        return self.worst_drawdown < SOFT_HALT

    @property
    def clears_deflation(self) -> bool:
        return self.deflated_sharpe == self.deflated_sharpe \
            and self.deflated_sharpe >= DEFLATED_SHARPE_BAR

    def failures(self) -> list[str]:
        """Every reason this window would not be traded. Empty means it passes."""
        reasons: list[str] = []
        if self.trades == 0:
            reasons.append("no trades")
        if not self.majority_positive:
            reasons.append(
                f"positive in only {self.periods_positive}/{self.periods} periods")
        if not self.inside_halt:
            reasons.append(f"drawdown {self.worst_drawdown:.1%} breaches the "
                           f"{SOFT_HALT:.0%} halt")
        if self.deflated_sharpe != self.deflated_sharpe:
            reasons.append("deflated Sharpe undefined")
        elif not self.clears_deflation:
            reasons.append(f"deflated Sharpe {self.deflated_sharpe:.3f} < {DEFLATED_SHARPE_BAR}")
        return reasons

    @property
    def passes(self) -> bool:
        return not self.failures()

    def describe(self) -> str:
        mark = "PASS" if self.passes else "fail"
        return (f"{self.label:<10} {mark}  trades {self.trades:>5}  net {self.net:>9.2f}  "
                f"months+ {self.periods_positive:>3}/{self.periods:<3}  "
                f"DD {self.worst_drawdown:>6.1%}  DSR {self.deflated_sharpe:>6.3f}")


def compute_worst_case(full_drawdown: float, deciding_net: float, balance: float,
                       *, soft_halt: float = SOFT_HALT) -> WorstCase:
    """Scale the strategy so its worst historical drawdown sits inside the halt, and ask
    whether the edge survives that scaling.

    ``account_needed`` is the balance at which the *tested* lot size would be safe — the
    concrete form of the answer, because 0.01 lots is the broker's minimum and a smaller
    position is not available.
    """
    if full_drawdown <= soft_halt or full_drawdown <= 0:
        scaling = 1.0
    else:
        scaling = soft_halt / full_drawdown
    return WorstCase(
        worst_drawdown=full_drawdown,
        scaling=scaling,
        scaled_net=deciding_net * scaling,
        account_needed=(balance / scaling) if scaling > 0 else float("inf"),
    )


@dataclass
class CandidateScore:
    """A candidate's evidence, split by window. The **deciding** window is not the full sample."""

    label: str
    full: WindowScore
    recent: WindowScore
    worst_case: WorstCase | None = None
    economics: Economics | None = None
    deciding: str = "recent"
    #: The deflation's own inputs, kept so the report can say whether it did anything. Defaults
    #: preserve every existing construction.
    n_trials: int = 1
    variance_of_sharpe: float = 0.0

    @property
    def deflation_inert(self) -> bool:
        """True when a trial count was declared but the arithmetic cancels it.

        `E[max SR]` is proportional to `sqrt(variance_of_sharpe)`, so a zero variance makes the
        benchmark zero for **any** trial count. The declared number then changes no verdict while
        looking like a correction — the "a parameter accepted and ignored" failure, which is why
        this is reported rather than left to the reader to infer.
        """
        return self.n_trials > 1 and self.variance_of_sharpe <= 0

    @property
    def passes(self) -> bool:
        """**Three** questions have to be answered now.

        The deciding window answers *"is this better than its history?"* — which catches decay.
        The worst case answers *"has this survived its own worst episode at a size that still
        earns?"* — which catches crash risk, the shape the recent-window rule is blind to. The
        economics answer *"is the return worth the capital?"* — which the other two never ask,
        and without which a strategy can pass everything and still be pointless (D-064).

        A candidate must satisfy all three. Carry satisfied the first two on some configurations
        and failed the third by a wide margin.
        """
        if not self.recent.passes:
            return False
        if self.worst_case is not None and not self.worst_case.survivable:
            return False
        return self.economics is None or self.economics.worth_it

    @property
    def decay(self) -> float | None:
        """Recent net minus full-sample net.

        Negative means the edge is weaker now than its own history — the D-056 signature. None
        when the full sample made nothing, because the ratio would be meaningless.
        """
        return self.recent.net - self.full.net

    def report(self) -> str:
        lines = [
            f"  {self.label}",
            f"    {self.full.describe()}",
            f"    {self.recent.describe()}   <- decides",
        ]
        if self.worst_case is not None:
            lines.append(f"    {self.worst_case.describe()}")
        if self.economics is not None:
            lines.append(f"    {self.economics.describe()}")
        if not self.recent.passes:
            for reason in self.recent.failures():
                lines.append(f"    rejected: {reason}")
        if self.worst_case is not None and not self.worst_case.survivable:
            lines.append(f"    rejected: the worst historical episode breaches the halt at the "
                         f"size tested; re-run at {self.worst_case.scaling:.2f}x and judge it "
                         f"on its own evidence")
        if self.economics is not None and not self.economics.worth_it:
            lines.append(f"    rejected: {self.economics.annual_return:+.2%}/yr does not clear "
                         f"the {self.economics.policy.hurdle:.2%} hurdle — a term deposit pays "
                         f"{self.economics.policy.risk_free:.2%} with no drawdown and no work")
        if self.decay is not None and self.decay < 0 and self.full.net > 0 > self.recent.net:
            lines.append("    NOTE: profitable over the full sample and losing recently — "
                         "the D-056 signature")
        if self.deflation_inert:
            lines.append(
                f"    NOTE: {self.n_trials} trials declared but variance_of_sharpe=0, so the "
                f"deflation is INERT — the figure above is a plain PSR against zero, not a "
                f"selection-corrected Sharpe. Either no variance was supplied, or fewer than two "
                f"variants produced a finite Sharpe to take it from.")
        return "\n".join(lines)


def score_candidate(
    label: str,
    trades: Sequence,
    balance: float,
    *,
    recent_years: float = DEFAULT_RECENT_YEARS,
    n_trials: int = 1,
    variance_of_sharpe: float = 0.0,
    now: datetime | None = None,
    economics_policy: EconomicsPolicy | None = None,
) -> CandidateScore:
    """Score ``trades`` over the full sample and the recent window.

    ``n_trials`` and ``variance_of_sharpe`` feed the deflated Sharpe, which is the whole point
    of the correction: a parameter chosen from N attempts looks better than it is, and the
    caller is expected to declare how many attempts there were.
    """
    ordered = sorted(trades, key=lambda t: t.exit_time)
    if not ordered:
        empty = WindowScore(label="empty")
        return CandidateScore(label=label, full=empty, recent=empty,
                              n_trials=int(n_trials),
                              variance_of_sharpe=float(variance_of_sharpe))

    latest = now or ordered[-1].exit_time
    cutoff = latest - timedelta(days=int(recent_years * 365.25))

    def build(window_label: str, subset: Sequence) -> WindowScore:
        score = WindowScore(label=window_label)
        if not subset:
            return score
        score.trades = len(subset)
        score.net = sum(t.net for t in subset)
        # **Attribute by holding period, not by exit month.** A six-month hold exits once, so
        # exit-bucketing piles its whole P&L into one month and turns "months positive" into a
        # measure of exit clustering. See `attribute_by_hold`.
        by_month = attribute_by_hold(subset)
        series = [by_month[k] for k in sorted(by_month)]
        score.periods = len(series)
        score.periods_positive = sum(1 for v in series if v > 0)
        score._nets = [t.net for t in subset]
        score.worst_drawdown = drawdown_fraction(score._nets, balance)
        score.sharpe = sharpe_ratio(series)
        if score.sharpe == score.sharpe and score.periods > 2:
            _, skew, kurt = moments(series)
            score.deflated_sharpe = deflated_sharpe_ratio(
                score.sharpe, score.periods, skew, kurt,
                n_trials=max(1, n_trials), variance_of_sharpe=variance_of_sharpe)
        return score

    worst = compute_worst_case(
        drawdown_fraction([t.net for t in ordered], balance),
        sum(t.net for t in ordered if t.exit_time >= cutoff),
        balance)

    # The capital is what the strategy NEEDS, not what is in the account: if its worst episode
    # breaches the halt at the tested size, the required figure is larger. Judging the return
    # against the smaller balance would flatter it.
    window_trades = [t for t in ordered if t.exit_time >= cutoff]
    capital = max(balance, worst.account_needed)
    years = recent_years
    if window_trades:
        span = (window_trades[-1].exit_time - window_trades[0].entry_time).days
        years = max(span / 365.25, 1.0 / 12.0)     # never annualise over less than a month
    economics = compute_economics(
        net=sum(t.net for t in window_trades), years=years, capital=capital,
        policy=economics_policy)

    return CandidateScore(
        label=label,
        full=build("full", ordered),
        recent=build(f"recent {recent_years:g}y", window_trades),
        worst_case=worst,
        economics=economics,
        n_trials=int(n_trials),
        variance_of_sharpe=float(variance_of_sharpe),
    )
