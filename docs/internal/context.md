# Project context

A running record of what this project is, what was decided, what was built, and what went
wrong along the way. Written to be readable on its own, and deliberately free of personal
detail: no names, no balances, no account identifiers, no tokens, no hostnames. Where a number
mattered to a decision it is described rather than quoted.

It is also kept current: the sections below describe the state of the project at the time of the
last commit, not only how it began.

The other documents are:

| File | What it is |
|---|---|
| `SPECIFICATIONS.md` | The design: scope, requirements, constraints. |
| `DECISIONS.md` | Every decision, numbered D-001 onward, each with the evidence that produced it. **The authoritative record.** |
| `research/` | Six research passes with citations, written before any code. |
| `analysis/` | Raw run outputs — one file per recorded result, kept so a number can be re-checked. |
| `DEV_STATE.md` | The phase tracker. **Stale**: last updated at D-049. `DECISIONS.md` is current. |
| `QUESTIONS.md` | The questions asked before the build. **Closed** — all 20 answered, with the four answers since superseded flagged at the top. |
| `../handoff.md` | Read before editing: the decisions not to reopen, and the traps. |
| This file | The story: what happened, in order, and why. |

---

## 1. What it is

A forex trading bot for a single New Zealand retail account, built from a clean slate rather
than migrated from an earlier prototype. Scope was fixed early and deliberately narrow: **six
liquid majors and crosses, own account only, H4 and D1.** No sub-M15, no martingale, no uncapped
grids, and no metals, oil or indices.

The broker is a New Zealand-licensed one reachable through the **cTrader Open API** over
hand-rolled JSON. Getting there took two dead ends worth recording: the first broker refused New
Zealand residents outright, and the FIX interface at the second one turned out to be a retail
exclusion. Both were settled against primary sources — the regulator's register and the broker's
own restricted-country pages — rather than aggregators, after an earlier claim built on a search
snippet proved wrong.

## 2. The question it was trying to answer

Not "can a bot trade" — that was never in doubt. The question was **whether any strategy
survives retail costs at a retail account size.**

That framing matters because it is the one that produces unwelcome answers. A backtest that
ignores costs will always look good; one that charges them honestly will usually not.

## 3. What was built

The durable output is a **validation harness**, not a strategy. It has five gates, and each was
added because a candidate got past the previous set for a reason that turned out not to be
evidence:

1. **Fold and monthly consistency** — positive in a *majority* of periods, not on average.
2. **Two windows, the recent one deciding** — because a whole-sample figure hid a family whose
   sign was set by the era.
3. **Worst case at the size tested** — because a rule that decides on the recent window is
   structurally blind to crash risk: a crash-prone strategy looks *better* recently, having not
   yet crashed.
4. **Deflated Sharpe, with the trials and their variance declared** — because trying enough
   configurations makes the best of them look good by selection alone.
5. **Economics** — because a result can be statistically real and still not worth doing. The
   return on the capital the strategy *requires* must clear the better of two alternatives: a
   term deposit (no drawdown, no work) or an equity index (risky, no work).

Underneath them: a cost model using **measured** spreads keyed on the broker's own session
anchor, commission and swap taken from the broker's symbol records, a risk layer that sizes each
position to a fixed fraction of equity, and an engine that can execute on a shorter bar than it
signals on.

## 4. The families, and how each ended

Five were tested. Four are closed.

**Compression-pullback** — chop, then a volume-backed expansion candle, then enter on the
correction. On H4 it produced 81 trades in five and a half years, which is too few to judge; on
M15 it produced 1,192, which is enough, and the answer was negative with a deflated Sharpe of
0.003. The instructive part was the *reason* it looked promising for a while: twelve of fourteen
variants were negative in the same three early folds, and the two that "passed" had escaped that
loss by chance. **A strategy whose sign is set by the era rather than by the setup is not a
strategy.**

**A higher-timeframe trend filter** on that pattern. It improved per-trade quality and halved
the drawdown, and it removed good trades faster than it improved them. It was not adopted. What
it established is that the pattern was under-powered rather than mis-directed.

**Time-series momentum** — follow each pair's own trend over a long look-back. This produced the
project's only positive twenty-one-year figure, and it was withdrawn twice: once because the
profit came from the early period and not the recent one, and again because the cost model had
never actually been charging the rollover spread. Its one lasting finding is that the look-back
peak sits at six months, exactly where the literature puts it — chosen from the research before
the run, so it is a confirmation rather than a fit.

**Carry** — hold the side of each pair that is paid to hold. The first family with a genuine
edge: positive over twenty-one years *and* in the recent window, which nothing else managed. It
passes the statistical gates and returns **under 1% a year** on the capital it requires, against
a term deposit's 3.5–4% with no drawdown and no work. It also needs roughly five to seven times
the account it was tested on.

**Cross-sectional momentum** — rank the pairs against each other, hold the strongest long and the
weakest short, so a market-wide move is held on both sides and cancels. It is the only family that
reads data the engine never handed it — a market snapshot queried with a bisect — which makes it
the family most able to fabricate an edge, so the look-ahead property is asserted directly: rebuild
every series with the future replaced by a crash and require the ranking at a past moment to be
unchanged. Seven variants, seven losses, no variant close, deflated Sharpe 0.000. **A failure here
says the pairs do not diverge predictably, not that they do not diverge.**

## 5. What went wrong

Seven bugs were found in code written during this project, and later three more in what the code
was *wired to*. **None was a computational error.** They share one shape: **a check that looked
like it was asking a question it was structurally unable to ask.**

- A silent `except` swallowed a schema mismatch, so three backtest runs were labelled "measured"
  while quietly using flat spreads — the more optimistic model.
- The swap sign was inverted, so the carry strategy held the *charged* side of every pair. The
  test named "the sign convention" asserted the same inverted reading and passed.
- A diagnostic probe unpacked a function's return values in the same wrong order as the code, so
  it **confirmed** the bug it was written to find.
- `moments` was unpacked with its first two values swapped, feeding a *mean* in as a *skewness*.
  That drove the multiple-testing correction's denominator negative and returned `nan` — which
  invalidated every such figure computed outside the harness.
- A gate written to check "does the edge survive being resized?" was **vacuously true** whenever
  the deciding window passed. It would have changed no verdict while looking like protection.
- A performance guard measured the *harness's* own quadratic slicing rather than the strategy's,
  then measured wall-clock time and failed intermittently under load.
- And a commit message claimed "verified by running it three times" from output that showed
  three **failures**.

The three later ones were not in a strategy but in what surrounded it:

- **The whole risk layer was built, tested, and called by nothing.** Every veto had a unit test;
  the engine took a `sizing` callable and one script injected one, so the halts, the margin
  ceiling, the spread rule and the R-4.4 windows were **described but not in force**. Every
  published drawdown had been produced with no halt running — one family moved from 79.2% to 42.0%
  on identical bars once it was wired in. A limit exercised only by its own test is a description,
  not a limit.
- **The multiple-testing correction corrected for nothing.** The trial count was declared by every
  search script while the variance that scales the benchmark was left at its default of zero, and
  the benchmark is proportional to its square root — so `n_trials` changed no verdict while reading
  as a correction, and every "deflated" figure outside the harness was an undeflated one.
- **The rebalance schedule was a property of the data window.** Counting bars from wherever the
  cached series began meant re-fetching history silently moved every rebalance date, so results
  were reproducible for one cache and not in principle.

Every fix came from one question: **what input would make this fail?** — and finding none.

## 6. Where it stands

**No strategy found is worth trading.** That is the answer the harness produced, and it is a
measured answer rather than an absence of one: five families, dozens of configurations, and the
deflated Sharpe computed with the trials declared.

The constraint is no longer methodology. It is that **no edge found at retail costs and retail
account sizes is large enough to matter.** On a small account the binding constraint is the
**account size itself**: a D1 stop on a cross needs an account of ~18,500 NZD for the minimum lot
to sit inside a 0.5% risk budget, and ~10,900 for a 300-pip one — so the levers are a different
family, tighter-spread instruments, or a broker with finer lot granularity than 0.01.

What is genuinely reusable is the harness. It has killed every candidate it has examined —
including the author's own claims, several times over — and it did so for stated, checkable
reasons. A future candidate that survives all five gates will have earned the description.
