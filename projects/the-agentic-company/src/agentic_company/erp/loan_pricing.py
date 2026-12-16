"""Turn a lender's quoted price into the rate the facility row has to carry.

A credit committee talks the way credit committees talk: "SOFR plus 750 basis
points", "prime plus four", "10.75% all-in floor". The facility row has one
`interest_rate` column and the engine accrues on it literally, so a ruling that
priced at SOFR plus 7.50% and recorded 0.075 charged the company the spread and
nothing else — the benchmark half of its own price simply went uncollected, and
in one run that understated interest by roughly a million dollars a year.

The rate field is documented as all-in, and the field is believed. What this
module catches is the narrower case where the ruling contradicts itself: the
narrative names a spread and the field holds exactly that spread, which is a
counterparty describing a component and filing it as the whole price.
"""

from __future__ import annotations

import math
import re

# The sim's short-term reference rate: what "SOFR" means when a counterparty
# prices off it. Nothing in `engine.params` carries a base rate — `macro
# .interest_rate_delta` is a shock applied on top of whatever a facility already
# charges — so the anchor is the world's own credit pricing. An unrated
# mid-market revolver sits at `finance.revolver_rate` (9.5%), which is a
# benchmark plus something on the order of four points for a borrower of this
# quality; that puts the benchmark here.
BENCHMARK_RATE = 0.055

# The schema bound on every rate field the counterparties can set. Resolution
# must not produce a number the facility row would refuse.
MAX_RATE = 0.5

_BENCHMARK_NAMES = "sofr|libor|prime|base rate|benchmark"

# The spread the prose itself names, in either order: "SOFR plus 7.50%", "prime
# plus 625 basis points", "a 750bp spread over SOFR". Only a figure with a unit
# counts, because the arithmetic is the whole point — "prime plus four" names a
# spread this cannot check the field against, and an unverifiable claim about the
# field is not grounds for overriding it.
_QUOTED_SPREAD = re.compile(
    rf"(?:{_BENCHMARK_NAMES})\s*(?:\+|plus|over)\s*"
    r"(\d{1,4}(?:\.\d+)?)\s*(%|bps|bp|basis points)"
    rf"|(\d{{1,4}}(?:\.\d+)?)\s*(%|bps|bp|basis points)\s*"
    rf"(?:spread\s*)?(?:over|above)\s*(?:{_BENCHMARK_NAMES})",
    re.IGNORECASE,
)

# How close the field has to sit to a spread the prose named before the two are
# read as the same number. Tighter than a basis point.
_SAME_RATE = 0.00005

# A number the counterparty named as the whole price rather than a component:
# "10.75% all-in", "an all-in rate of 10.75%", "with a 10.75% floor".
# The trailing form is deliberately tight: only a figure the keyword sits
# directly against qualifies, or "SOFR plus 7.50%, an all-in rate of 13.00%"
# would read its spread as the whole price.
_STATED_ALL_IN = re.compile(
    r"(?:all[-\s]?in|floor)[^0-9%]{0,24}(\d{1,2}(?:\.\d+)?)\s*%"
    r"|(\d{1,2}(?:\.\d+)?)\s*%[-\s]{0,3}(?:all[-\s]?in|floor)",
    re.IGNORECASE,
)


def all_in_rate(quoted_rate: float, *texts: str | None) -> float:
    """The annual rate the borrower actually pays, given the quote and its prose.

    ``quoted_rate`` is whatever the counterparty put in its rate field, as a
    decimal fraction. ``texts`` are the narrative, covenant, and condition
    strings from the same ruling — the only place the pricing convention appears.

    The field is taken at its word — it is specified as the all-in rate, and a
    committee that writes 13.00% next to a narrative reading "SOFR plus 7.50%"
    priced the loan at 13%. The benchmark is added only when the field repeats a
    spread the prose named, because then the field demonstrably holds the
    component rather than the price. Prose naming no checkable spread changes
    nothing. A figure named as the whole price — an all-in rate or a floor —
    binds as a minimum on top of that, because a floor is a floor.
    """
    quoted = float(quoted_rate)
    if not math.isfinite(quoted) or quoted <= 0:
        return 0.0
    prose = " ".join(text for text in texts if text).lower()

    resolved = (
        BENCHMARK_RATE + quoted if _field_holds_a_spread(prose, quoted) else quoted
    )
    stated = _stated_all_in_rate(prose)
    if stated is not None:
        resolved = max(resolved, stated)
    return round(min(MAX_RATE, resolved), 6)


def _field_holds_a_spread(prose: str, quoted: float) -> bool:
    """Whether the prose names a spread the rate field has merely repeated."""
    return any(
        abs(spread - quoted) < _SAME_RATE for spread in _quoted_spreads(prose)
    )


def _quoted_spreads(prose: str) -> list[float]:
    spreads = []
    for match in _QUOTED_SPREAD.finditer(prose):
        figure = match.group(1) or match.group(3)
        unit = (match.group(2) or match.group(4) or "%").lower()
        divisor = 100.0 if unit == "%" else 10_000.0
        spreads.append(float(figure) / divisor)
    return spreads


def _stated_all_in_rate(prose: str) -> float | None:
    figures = [
        float(match.group(1) or match.group(2)) / 100.0
        for match in _STATED_ALL_IN.finditer(prose)
    ]
    return max(figures) if figures else None


__all__ = ["BENCHMARK_RATE", "MAX_RATE", "all_in_rate"]
