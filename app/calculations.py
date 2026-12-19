"""All numbers come from here. Claude never does arithmetic.

Proportion metrics only (numerator / denominator). Two-sided two-proportion z-test
(pooled for the test, unpooled for the 95% CI of the difference).
"""
import math

Z95 = 1.959964


def compute_change(b_num: int, b_den: int, e_num: int, e_den: int, min_n: int, alpha: float = 0.05) -> dict:
    if b_den <= 0 or e_den <= 0:
        raise ValueError("denominator must be > 0")
    if not (0 <= b_num <= b_den and 0 <= e_num <= e_den):
        raise ValueError("numerator must be between 0 and denominator")

    p1, p2 = b_num / b_den, e_num / e_den
    diff = p2 - p1

    pooled = (b_num + e_num) / (b_den + e_den)
    se_pooled = math.sqrt(pooled * (1 - pooled) * (1 / b_den + 1 / e_den))
    if se_pooled == 0:
        z, p_value = None, (1.0 if diff == 0 else 0.0)
    else:
        z = diff / se_pooled
        p_value = math.erfc(abs(z) / math.sqrt(2))

    se_unpooled = math.sqrt(p1 * (1 - p1) / b_den + p2 * (1 - p2) / e_den)
    ci = (diff - Z95 * se_unpooled, diff + Z95 * se_unpooled)

    return {
        "baseline_rate": p1,
        "evidence_rate": p2,
        "baseline_n": b_den,
        "evidence_n": e_den,
        "absolute_change_pp": diff * 100,
        "relative_change_pct": (diff / p1 * 100) if p1 > 0 else None,
        "ci95_diff_pp": [ci[0] * 100, ci[1] * 100],
        "z": z,
        "p_value": p_value,
        "significant": p_value < alpha,
        "direction": "up" if diff > 0 else "down" if diff < 0 else "flat",
        "small_sample": min(b_den, e_den) < min_n,
        "min_n": min_n,
    }


def wilson_interval(k: int, n: int, z: float = Z95) -> tuple[float, float]:
    """Wilson score interval for a proportion k/n (better than the normal interval for small n or extreme p)."""
    if n <= 0 or not (0 <= k <= n):
        raise ValueError("need n > 0 and 0 <= k <= n")
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def trend_test(counts: list[tuple[int, int]], alpha: float = 0.05) -> dict:
    """Cochran-Armitage test for a linear trend in proportions across ordered groups.
    counts = [(numerator, denominator), ...] in time order, scores 0,1,2,... z < 0 means the rate falls over time."""
    k = len(counts)
    if k < 3 or any(d <= 0 or not (0 <= x <= d) for x, d in counts):
        raise ValueError("need >= 3 groups with 0 <= numerator <= denominator, denominator > 0")
    big_n = sum(d for _, d in counts)
    p_bar = sum(x for x, _ in counts) / big_n
    t = sum(i * (x - d * p_bar) for i, (x, d) in enumerate(counts))
    s1 = sum(d * i for i, (_, d) in enumerate(counts))
    s2 = sum(d * i * i for i, (_, d) in enumerate(counts))
    var = p_bar * (1 - p_bar) * (s2 - s1 * s1 / big_n)
    if var <= 0:
        return {"z": None, "p_value": 1.0, "significant": False}
    z = t / math.sqrt(var)
    p = math.erfc(abs(z) / math.sqrt(2))
    return {"z": z, "p_value": p, "significant": p < alpha}
