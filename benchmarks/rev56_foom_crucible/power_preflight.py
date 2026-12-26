"""Exact design power for one preregistered candidate and paired contrast.

The five-arm null is conditional mean difference <= 0, with differences
bounded by one. Each bet uses only previous clusters. Its nonnegative wealth
factor therefore has conditional expectation <= 1 under the null. Ville's
inequality bounds the chance of ever reaching 20 by 1/20.

Power assumes independent +1/-1 differences. Smaller effects, ties, and
requiring multiple contrasts can reduce the chance of confirmation. The
24-cluster calculation is a design comparison only. Train wealth is never
used to initialize a Holdout test.
"""

from collections.abc import Mapping
from fractions import Fraction
from functools import cache
from math import comb

from fractalpus.epistemic.gen_crucible.five_arm_runner import compute_sequential_e_value

E_THRESHOLD = 20
_CAP = Fraction(19, 20)
_PRIOR = Fraction(1, 20)


def cluster_e_value(diffs: Mapping[str, float]) -> float:
    """Start fresh for each candidate/contrast, one mean per independent ID."""
    return compute_sequential_e_value([diffs[key] for key in sorted(diffs)])


@cache
def _path_counts(n: int) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Count ordered sign sequences by total wins, retaining path dependence."""
    factors = {}
    needed = {(n, w): Fraction(E_THRESHOLD) for w in range(n + 1)}
    for t in reversed(range(n)):
        for w in range(t + 1):
            # For t signs, sum = 2w-t and centered sum of squares = 4w(t-w)/t.
            bet = Fraction(0)
            if 2 * w > t:
                variance_sum = Fraction(4 * w * (t - w), t)
                bet = min(_CAP, (2 * w - t) / (_PRIOR + variance_sum))
            factors[t, w] = 1 + bet, 1 - bet
            # At fixed t the bet increases with w above t/2. An all-win
            # suffix maximizes every future factor, so this pruning is exact.
            needed[t, w] = needed[t + 1, w + 1] / (1 + bet)

    anytime = [0] * (n + 1)
    terminal = [0] * (n + 1)

    def visit(t: int, w: int, wealth: Fraction, crossed: bool) -> None:
        if wealth < needed[t, w]:
            return
        if not crossed and wealth >= E_THRESHOLD:
            # Every completion of this first crossing counts once.
            crossed = True
            for k in range(n - t + 1):
                anytime[w + k] += comb(n - t, k)
        if t == n:
            terminal[w] += 1
            return
        up, down = factors[t, w]
        visit(t + 1, w + 1, wealth * up, crossed)
        visit(t + 1, w, wealth * down, crossed)

    visit(0, 0, Fraction(1), False)
    return tuple(anytime), tuple(terminal)


def preflight(n_clusters: int) -> dict:
    """Check reachability and compute exact power, rounding only for JSON."""
    if type(n_clusters) is not int or not 0 <= n_clusters <= 24:
        raise ValueError("Expected an independent cluster count from 0 through 24")
    # First bet is zero. All subsequent bets attain the cap on all wins.
    maximum = (1 + _CAP) ** max(0, n_clusters - 1)
    anytime, terminal = _path_counts(n_clusters)
    power = {}
    for percent in (80, 85, 90, 95):
        p = Fraction(percent, 100)
        weights = [p**w * (1 - p) ** (n_clusters - w) for w in range(n_clusters + 1)]
        power[f"{float(p):.2f}"] = {
            name: float(sum(c * weight for c, weight in zip(counts, weights)))
            for name, counts in (("anytime", anytime), ("terminal", terminal))
        }
    return {
        "n_clusters": n_clusters,
        "threshold": E_THRESHOLD,
        "max_e": float(maximum),
        "passed": maximum >= E_THRESHOLD and any(terminal),
        "model": "One contrast, independent +1 wins and -1 losses, zero margin",
        "power": power,
    }
