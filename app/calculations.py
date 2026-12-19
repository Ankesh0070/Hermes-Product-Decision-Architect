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
