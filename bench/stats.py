"""Distribution-free statistics for comparing two samples of durations, with the standard library only.

Durations are skewed (they can only get slower than the floor) and have outliers, so everything here is based on
medians and ranks instead of means and normality:
- Hodges-Lehmann: the median of all pairwise differences, an estimate of the shift between two samples, with its
  (Moses) confidence interval from the Mann-Whitney distribution
- Mann-Whitney U: whether one sample tends to be larger than the other (normal approximation, tie-corrected)
- bootstrap: a percentile confidence interval of the relative change of the medians
- Benjamini-Hochberg: adjusting the p-values of many tests (one per test case) for the false discovery rate
"""

import math
import random
import statistics
from collections.abc import Sequence

Z_975 = statistics.NormalDist().inv_cdf(0.975)


def percentile(sorted_values: Sequence[float], q: float) -> float:
    """The `q`-th quantile (0...1) of sorted values, linearly interpolated."""
    if not sorted_values:
        raise ValueError("percentile of an empty sample")

    position = q * (len(sorted_values) - 1)
    lower = math.floor(position)
    upper = min(lower + 1, len(sorted_values) - 1)

    return sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * (position - lower)


def describe(values: Sequence[float]) -> dict:
    if not values:
        return {"n": 0}

    ordered = sorted(values)
    mean = statistics.fmean(ordered)
    stdev = statistics.stdev(ordered) if len(ordered) > 1 else 0.0
    q1, q3 = percentile(ordered, 0.25), percentile(ordered, 0.75)

    return {
        "n": len(ordered),
        "median": statistics.median(ordered),
        "mean": mean,
        "stdev": stdev,
        "cv": stdev / mean if mean else None,
        "q1": q1,
        "q3": q3,
        "iqr": q3 - q1,
        "min": ordered[0],
        "max": ordered[-1],
    }


def ranks(values: Sequence[float]) -> list[float]:
    """The ranks (1-based) of the values, where tied values get the average of their ranks."""
    order = sorted(range(len(values)), key=lambda i: values[i])
    result = [0.0] * len(values)

    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1

        for k in range(i, j + 1):
            result[order[k]] = (i + j) / 2 + 1

        i = j + 1

    return result


def mann_whitney(a: Sequence[float], b: Sequence[float]) -> tuple[float, float]:
    """The U statistic of `b` and the two-sided p-value, with the normal approximation, a tie and continuity correction.

    The approximation is good from about 8 values per sample, the benchmark uses 30.
    """
    na, nb = len(a), len(b)
    n = na + nb
    combined_ranks = ranks(list(a) + list(b))

    u = sum(combined_ranks[na:]) - nb * (nb + 1) / 2
    mu = na * nb / 2

    # The groups of ties shrink the variance, by the sum of t³ - t of the size t of each group
    counts: dict[float, int] = {}
    for value in list(a) + list(b):
        counts[value] = counts.get(value, 0) + 1
    ties = sum(t**3 - t for t in counts.values())

    variance = na * nb / 12 * ((n + 1) - ties / (n * (n - 1)))
    if variance <= 0:
        return u, 1.0

    z = max(abs(u - mu) - 0.5, 0) / math.sqrt(variance)

    return u, math.erfc(z / math.sqrt(2))


def hodges_lehmann(a: Sequence[float], b: Sequence[float]) -> tuple[float, tuple[float, float]]:
    """The shift of `b` relative to `a` (positive when `b` is slower) and its 95% confidence interval."""
    differences = sorted(y - x for x in a for y in b)
    m, n = len(a), len(b)
    mn = m * n

    shift = statistics.median(differences)

    # The number of differences to drop at each end, from the normal approximation of the distribution of U, rounded
    # down so the interval is conservative
    c = math.floor(mn / 2 - Z_975 * math.sqrt(mn * (m + n + 1) / 12))
    if c < 1:
        return shift, (differences[0], differences[-1])

    return shift, (differences[c - 1], differences[mn - c])


def bootstrap_change_pct(
    a: Sequence[float], b: Sequence[float], *, iterations: int = 10_000, seed: int = 0
) -> tuple[float, float]:
    """The 95% percentile bootstrap interval of the change of the median of `b` relative to `a`, in percent."""
    rng = random.Random(seed)
    changes = []

    for _ in range(iterations):
        median_a = statistics.median(rng.choices(a, k=len(a)))
        median_b = statistics.median(rng.choices(b, k=len(b)))
        changes.append((median_b / median_a - 1) * 100)

    changes.sort()

    return percentile(changes, 0.025), percentile(changes, 0.975)


def benjamini_hochberg(p_values: Sequence[float]) -> list[float]:
    """The p-values adjusted for the false discovery rate, in the same order."""
    m = len(p_values)
    order = sorted(range(m), key=lambda i: p_values[i])
    adjusted = [0.0] * m

    running = 1.0
    for rank in range(m, 0, -1):
        i = order[rank - 1]
        running = min(running, p_values[i] * m / rank)
        adjusted[i] = running

    return adjusted


def compare(a: Sequence[float], b: Sequence[float], *, iterations: int = 10_000, seed: int = 0) -> dict | None:
    """How `b` (e.g. transformed) differs from `a` (e.g. baseline), or nothing with fewer than 2 values in either.

    With 0 `iterations` there is no bootstrap interval, e.g. for the hundreds of test cases, where it would be slow.
    """
    if len(a) < 2 or len(b) < 2:
        return None

    shift, shift_ci = hodges_lehmann(a, b)
    u, p = mann_whitney(a, b)
    median_a, median_b = statistics.median(a), statistics.median(b)

    return {
        "hl_shift_s": shift,
        "hl_ci95_s": list(shift_ci),
        "median_change_pct": (median_b / median_a - 1) * 100 if median_a else None,
        "ci95_pct": (
            list(bootstrap_change_pct(a, b, iterations=iterations, seed=seed)) if median_a and iterations else None
        ),
        "mann_whitney_u": u,
        "mann_whitney_p": p,
    }
