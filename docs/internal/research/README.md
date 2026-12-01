# Research Index

This directory holds the research that feeds `docs/SPECIFICATIONS.md`. Each file was
produced by a dedicated research pass and is kept as evidence for the spec's claims.

| # | File | Question it answers |
|---|------|---------------------|
| 01 | [01-edge-and-strategy.md](01-edge-and-strategy.md) | What demonstrably produces positive expectancy, net of costs? |
| 02 | [02-costs-execution-microstructure.md](02-costs-execution-microstructure.md) | What does a trade actually cost, and where will we execute? |
| 03 | [03-risk-and-capital-math.md](03-risk-and-capital-math.md) | How do we size positions and survive long enough for the edge to show? |
| 04 | [04-validation-and-overfitting.md](04-validation-and-overfitting.md) | How do we prove an edge is real and not curve-fit? |
| 05 | [05-nz-regulatory-tax-legal.md](05-nz-regulatory-tax-legal.md) | Is this legal for a NZ resident, and what does the account/broker reality look like? |
| 06 | [06-operational-infrastructure.md](06-operational-infrastructure.md) | What does running it 24/5 unattended actually require? |

## Status

**Complete.** All six documents written and verified: ~22,300 words, ~240 citations.
Four high-stakes claims were independently spot-checked against primary sources
(IC Markets excluding NZ; Oracle's free ARM reduction to 2 OCPU/12GB; IBKR IDEALPRO
minimum order sizes; the FMA leverage condition being proposed rather than in force) —
all corroborated.

Synthesis landed in `docs/SPECIFICATIONS.md` (draft v0.1, awaiting review).

**Known gap:** `03-risk-and-capital-math.md` cites sources at domain level rather than as
resolvable deep links — the weakest citation practice of the six. Its maths is derived and
self-consistent and its leverage claims were spot-checked, but re-verify any number from
it before that number becomes load-bearing.

## Ground rules for this research

- Every substantive claim carries a source URL.
- Estimates are labelled as estimates; nothing is presented as fact without a source.
- Where the evidence is weak or contested, that is stated explicitly rather than smoothed over.
- These documents inform the spec; they are not the spec.
