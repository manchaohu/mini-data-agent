"""Statistical building blocks for the Data Diagnosis Agent (MDA-02 C).

Every function calls a real SciPy or ruptures routine; nothing here re-implements a test.
Inputs are small in-memory series that the application read through the governed gateway.
Each result records its parameters, sample sizes and whether the test conditions hold, so a
caller can show the uncertainty and refuse to infer when the data is too thin.
"""

from __future__ import annotations

import math
from typing import Any

from mini_data_agent.pro import components

ALPHA_STRONG = 0.01
ALPHA_WEAK = 0.05
MIN_DAYS = 7  # smallest number of daily points per window for an inferential test
Z_THRESHOLD = 3.5
BOOTSTRAP_RESAMPLES = 2000
BOOTSTRAP_SEED = 20261207
CHANGE_POINT_MIN_SIZE = 3
CHANGE_POINT_PENALTY_FACTORS = (1.0, 2.0, 4.0)


def _f(value: Any) -> float | None:
    if value is None:
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def window_compare(reference: list[float], target: list[float]) -> dict[str, Any]:
    """Compare the daily values of two windows: Welch t, Mann-Whitney U, Cohen's d, bootstrap CI."""

    scipy_stats = components.require("scipy")
    import numpy as np

    info: dict[str, Any] = {
        "method": "scipy.stats.ttest_ind(equal_var=False); scipy.stats.mannwhitneyu(two-sided); scipy.stats.bootstrap(percentile)",
        "n_reference": len(reference),
        "n_target": len(target),
        "min_days_required": MIN_DAYS,
        "alpha_strong": ALPHA_STRONG,
        "alpha_weak": ALPHA_WEAK,
    }
    if len(reference) < MIN_DAYS or len(target) < MIN_DAYS:
        info.update(applicable=False, reason=f"fewer than {MIN_DAYS} daily points in a window; no inference is made")
        return info
    a = np.asarray(reference, dtype=float)
    b = np.asarray(target, dtype=float)
    info.update(
        applicable=True,
        mean_reference=_f(a.mean()),
        mean_target=_f(b.mean()),
        std_reference=_f(a.std(ddof=1)),
        std_target=_f(b.std(ddof=1)),
        mean_difference=_f(b.mean() - a.mean()),
    )
    welch = scipy_stats.ttest_ind(b, a, equal_var=False)
    info["welch_t"] = {"statistic": _f(welch.statistic), "p_value": _f(welch.pvalue), "df": _f(getattr(welch, "df", None))}
    if info["welch_t"]["p_value"] is None:
        info["welch_note"] = "Welch's t is undefined (zero variance in both windows); the rank test alone is used"
    if np.ptp(np.concatenate([a, b])) == 0:
        info["mann_whitney_u"] = {"statistic": None, "p_value": 1.0}
    else:
        mwu = scipy_stats.mannwhitneyu(b, a, alternative="two-sided")
        info["mann_whitney_u"] = {"statistic": _f(mwu.statistic), "p_value": _f(mwu.pvalue)}
    pooled = math.sqrt(((len(a) - 1) * a.var(ddof=1) + (len(b) - 1) * b.var(ddof=1)) / (len(a) + len(b) - 2))
    info["cohens_d"] = _f((b.mean() - a.mean()) / pooled) if pooled > 0 else None
    try:
        result = scipy_stats.bootstrap(
            (a, b),
            lambda x, y, axis=-1: np.mean(y, axis=axis) - np.mean(x, axis=axis),
            vectorized=True,
            n_resamples=BOOTSTRAP_RESAMPLES,
            confidence_level=0.95,
            method="percentile",
            random_state=np.random.default_rng(BOOTSTRAP_SEED),
        )
        info["bootstrap_ci_95_mean_difference"] = [_f(result.confidence_interval.low), _f(result.confidence_interval.high)]
        info["bootstrap"] = {"resamples": BOOTSTRAP_RESAMPLES, "seed": BOOTSTRAP_SEED}
    except Exception as exc:  # noqa: BLE001 - degenerate samples (zero variance) cannot be bootstrapped
        info["bootstrap_ci_95_mean_difference"] = None
        info["bootstrap_note"] = f"not computed: {type(exc).__name__}"
    info["assumptions"] = [
        "days are treated as independent observations (autocorrelation and weekday effects are not modeled)",
        "Welch's t assumes roughly symmetric daily values; Mann-Whitney is the rank-based cross-check",
    ]
    return info


def robust_anomalies(days: list[str], values: list[float], baseline: list[float]) -> dict[str, Any]:
    """Flag days whose robust z-score against the baseline window exceeds the threshold."""

    scipy_stats = components.require("scipy")
    import numpy as np

    info: dict[str, Any] = {
        "method": "scipy.stats.median_abs_deviation(scale='normal'); robust z = (x - median) / MAD",
        "threshold_abs_z": Z_THRESHOLD,
        "baseline_days": len(baseline),
    }
    if len(baseline) < MIN_DAYS:
        info.update(applicable=False, reason=f"fewer than {MIN_DAYS} baseline days", flagged=[])
        return info
    base = np.asarray(baseline, dtype=float)
    median = float(np.median(base))
    mad = float(scipy_stats.median_abs_deviation(base, scale="normal"))
    info.update(applicable=True, baseline_median=_f(median), baseline_mad=_f(mad))
    if mad == 0:
        info.update(flagged=[], note="the baseline has zero spread; z-scores are undefined")
        return info
    flagged = []
    for day, value in zip(days, values):
        z = (value - median) / mad
        if abs(z) >= Z_THRESHOLD:
            flagged.append({"day": day, "value": _f(value), "robust_z": _f(z)})
    info["flagged"] = flagged
    return info


def change_points(days: list[str], values: list[float]) -> dict[str, Any]:
    """Offline change points with ruptures PELT (l2 cost) at three penalties, with a stability check."""

    ruptures = components.require("ruptures")
    import numpy as np

    info: dict[str, Any] = {
        "method": "ruptures.Pelt(model='l2', min_size=%d, jump=1)" % CHANGE_POINT_MIN_SIZE,
        "penalty_rule": "pen = factor * sigma2 * ln(n), sigma2 = var(diff(x)) / 2, factors %s" % (list(CHANGE_POINT_PENALTY_FACTORS),),
        "n": len(values),
    }
    if len(values) < 2 * CHANGE_POINT_MIN_SIZE + 1:
        info.update(applicable=False, reason="the series is too short for change-point detection", runs=[], stable=[])
        return info
    x = np.asarray(values, dtype=float)
    sigma2 = float(np.var(np.diff(x)) / 2)
    if sigma2 <= 0:
        info.update(applicable=True, runs=[], stable=[], note="the series has no variation; no change point")
        return info
    runs = []
    for factor in CHANGE_POINT_PENALTY_FACTORS:
        penalty = factor * sigma2 * math.log(len(x))
        algo = ruptures.Pelt(model="l2", min_size=CHANGE_POINT_MIN_SIZE, jump=1).fit(x.reshape(-1, 1))
        ends = algo.predict(pen=penalty)
        points = [int(i) for i in ends[:-1]]
        runs.append({"factor": factor, "penalty": _f(penalty), "indices": points, "days": [days[i] for i in points if i < len(days)]})
    stable = []
    for index in sorted({i for run in runs for i in run["indices"]}):
        hits = sum(1 for run in runs if any(abs(index - j) <= 1 for j in run["indices"]))
        if hits >= 2:
            if not any(abs(index - s["index"]) <= 1 for s in stable):
                stable.append({"index": index, "day": days[index] if index < len(days) else None, "found_in_runs": hits, "of_runs": len(runs)})
    info.update(applicable=True, sigma2=_f(sigma2), runs=runs, stable=stable)
    return info


def rate_change(bad_ref: int, n_ref: int, bad_tgt: int, n_tgt: int) -> dict[str, Any]:
    """Fisher's exact test on the share of problem rows in two windows."""

    scipy_stats = components.require("scipy")
    info: dict[str, Any] = {"method": "scipy.stats.fisher_exact(two-sided)", "reference": [bad_ref, n_ref], "target": [bad_tgt, n_tgt]}
    if n_ref <= 0 or n_tgt <= 0:
        info.update(applicable=False, reason="a window has no rows")
        return info
    table = [[bad_tgt, n_tgt - bad_tgt], [bad_ref, n_ref - bad_ref]]
    result = scipy_stats.fisher_exact(table, alternative="two-sided")
    info.update(
        applicable=True,
        rate_reference=bad_ref / n_ref,
        rate_target=bad_tgt / n_tgt,
        odds_ratio=_f(result.statistic) if hasattr(result, "statistic") else _f(result[0]),
        p_value=_f(result.pvalue) if hasattr(result, "pvalue") else _f(result[1]),
    )
    return info


def mix_change(counts: list[list[int]]) -> dict[str, Any]:
    """Chi-square test of independence on member volumes (reference vs target); the p value, or None if SciPy refuses the table."""

    scipy_stats = components.require("scipy")
    try:
        p_value = _f(scipy_stats.chi2_contingency(counts).pvalue)
    except ValueError:
        p_value = None
    return {"p_value": p_value}
