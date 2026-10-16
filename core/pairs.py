"""Splitting a currency pair into its two legs.

One implementation, used by both the broker adapter and the cost model. This rule
previously existed in two places and disagreed — the adapter read the quote currency
from the pair name, while the cost model read ``measurementUnits`` from the symbol
record. ``measurementUnits`` is the **base** currency (EUR for EURUSD, USD for USDJPY),
so the cost model would have priced EURUSD's swap and spread in EUR.

That mismatch is the dangerous kind: both readings are internally consistent, so nothing
crashes — the costs are simply denominated in the wrong currency.
"""

from __future__ import annotations

__all__ = ["split_pair", "PairError"]


class PairError(ValueError):
    """A symbol that cannot be split into two currency legs."""


def split_pair(symbol: str) -> tuple[str, str]:
    """``'EURUSD'`` -> ``('EUR', 'USD')``.

    Only handles the plain 6-letter form, which is what our universe uses. Anything else
    raises rather than being guessed at: a wrong currency makes every cost wrong.
    """
    name = str(symbol).strip().upper()
    # Tolerate Yahoo's suffix so the same helper works on either naming convention.
    if name.endswith("=X"):
        name = name[:-2]
    if len(name) != 6 or not name.isalpha():
        raise PairError(
            f"cannot split {symbol!r} into base/quote legs; expected a 6-letter pair "
            f"such as 'EURUSD'. Refusing to guess — the currency decides how costs are "
            f"denominated."
        )
    return name[:3], name[3:]
