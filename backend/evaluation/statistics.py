"""Statistical significance, bootstrap confidence intervals, and inter-judge agreement helpers."""

import math
import random
from typing import Any, Dict, List, Sequence, Tuple


def paired_bootstrap_ci(
    values: Sequence[float],
    n_resamples: int = 2000,
    ci: float = 0.95,
    seed: int = 42,
) -> Dict[str, float]:
    """Compute mean and percentile bootstrap confidence interval for a metric vector."""
    vals = [float(v) for v in values]
    n = len(vals)
    if n == 0:
        return {"mean": 0.0, "ci_low": 0.0, "ci_high": 0.0, "std": 0.0}

    mean_val = sum(vals) / n
    var = sum((x - mean_val) ** 2 for x in vals) / max(1, n - 1) if n > 1 else 0.0
    std_val = math.sqrt(var)

    if n == 1:
        return {
            "mean": round(mean_val, 4),
            "ci_low": round(mean_val, 4),
            "ci_high": round(mean_val, 4),
            "std": 0.0,
        }

    rng = random.Random(seed)
    boot_means: List[float] = []
    for _ in range(max(100, int(n_resamples))):
        sample_sum = 0.0
        for _ in range(n):
            sample_sum += vals[rng.randrange(n)]
        boot_means.append(sample_sum / n)
    boot_means.sort()

    alpha = (1.0 - ci) / 2.0
    low_idx = max(0, min(len(boot_means) - 1, int(math.floor(alpha * len(boot_means)))))
    high_idx = max(0, min(len(boot_means) - 1, int(math.ceil((1.0 - alpha) * len(boot_means))) - 1))

    return {
        "mean": round(mean_val, 4),
        "ci_low": round(boot_means[low_idx], 4),
        "ci_high": round(boot_means[high_idx], 4),
        "std": round(std_val, 4),
    }


def paired_bootstrap_delta(
    baseline_values: Sequence[float],
    treatment_values: Sequence[float],
    n_resamples: int = 2000,
    ci: float = 0.95,
    seed: int = 42,
) -> Dict[str, Any]:
    """Paired two-sided bootstrap test on treatment - baseline per-query differences."""
    base = [float(v) for v in baseline_values]
    treat = [float(v) for v in treatment_values]
    n = min(len(base), len(treat))
    if n == 0:
        return {
            "delta_mean": 0.0,
            "ci_low": 0.0,
            "ci_high": 0.0,
            "p_value": 1.0,
            "significant_95": False,
        }

    diffs = [treat[i] - base[i] for i in range(n)]
    delta_mean = sum(diffs) / n
    if all(abs(d) < 1e-12 for d in diffs):
        return {
            "delta_mean": 0.0,
            "ci_low": 0.0,
            "ci_high": 0.0,
            "p_value": 1.0,
            "significant_95": False,
        }

    rng = random.Random(seed)
    boot_deltas: List[float] = []
    for _ in range(max(200, int(n_resamples))):
        total = 0.0
        for _ in range(n):
            total += diffs[rng.randrange(n)]
        boot_deltas.append(total / n)
    boot_deltas.sort()

    alpha = (1.0 - ci) / 2.0
    low_idx = max(0, min(len(boot_deltas) - 1, int(math.floor(alpha * len(boot_deltas)))))
    high_idx = max(0, min(len(boot_deltas) - 1, int(math.ceil((1.0 - alpha) * len(boot_deltas))) - 1))

    # Two-sided bootstrap p-value relative to zero difference
    le_zero = sum(1 for d in boot_deltas if d <= 0.0) / len(boot_deltas)
    ge_zero = sum(1 for d in boot_deltas if d >= 0.0) / len(boot_deltas)
    p_value = min(1.0, 2.0 * min(le_zero, ge_zero))

    return {
        "delta_mean": round(delta_mean, 4),
        "ci_low": round(boot_deltas[low_idx], 4),
        "ci_high": round(boot_deltas[high_idx], 4),
        "p_value": round(p_value, 4),
        "significant_95": bool(p_value < 0.05),
    }


def mcnemar_test(
    baseline_binary: Sequence[bool | int | float],
    treatment_binary: Sequence[bool | int | float],
) -> Dict[str, Any]:
    """Exact binomial McNemar test on discordant paired binary outcomes (Hit@K, Pass@1)."""
    base = [bool(x >= 0.5) if isinstance(x, float) else bool(x) for x in baseline_binary]
    treat = [bool(x >= 0.5) if isinstance(x, float) else bool(x) for x in treatment_binary]
    n = min(len(base), len(treat))
    only_base = sum(1 for i in range(n) if base[i] and not treat[i])
    only_treat = sum(1 for i in range(n) if not base[i] and treat[i])
    discordant = only_base + only_treat

    if discordant == 0:
        return {
            "only_baseline": 0,
            "only_treatment": 0,
            "discordant": 0,
            "p_value": 1.0,
            "significant_95": False,
        }

    try:
        from scipy.stats import binomtest
        p_val = float(binomtest(min(only_base, only_treat), n=discordant, p=0.5, alternative="two-sided").pvalue)
    except Exception:
        # Exact binomial two-sided tail fallback
        k = min(only_base, only_treat)
        tail = sum(math.comb(discordant, j) * (0.5 ** discordant) for j in range(0, k + 1))
        p_val = min(1.0, 2.0 * tail)

    return {
        "only_baseline": only_base,
        "only_treatment": only_treat,
        "discordant": discordant,
        "p_value": round(p_val, 4),
        "significant_95": bool(p_val < 0.05),
    }


def cohens_kappa(labels_a: Sequence[Any], labels_b: Sequence[Any]) -> Dict[str, float]:
    """Compute Cohen's kappa and raw percent agreement for paired categorical labels."""
    n = min(len(labels_a), len(labels_b))
    if n == 0:
        return {"kappa": 0.0, "agreement": 0.0, "n": 0}

    a = [labels_a[i] for i in range(n)]
    b = [labels_b[i] for i in range(n)]
    observed = sum(1 for x, y in zip(a, b) if x == y) / n

    categories = list(dict.fromkeys(a + b))
    expected = 0.0
    for cat in categories:
        expected += (a.count(cat) / n) * (b.count(cat) / n)

    if abs(1.0 - expected) < 1e-12:
        kappa = 1.0 if abs(observed - 1.0) < 1e-12 else 0.0
    else:
        kappa = (observed - expected) / (1.0 - expected)

    return {
        "kappa": round(float(kappa), 4),
        "agreement": round(float(observed), 4),
        "n": n,
    }
