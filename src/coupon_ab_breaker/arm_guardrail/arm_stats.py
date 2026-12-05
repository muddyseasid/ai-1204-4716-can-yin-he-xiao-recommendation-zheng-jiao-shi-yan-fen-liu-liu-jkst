"""Pure per-arm statistics: two-proportion z-test, Holm-Bonferroni, and stop policy (TRAP-56)."""

from __future__ import annotations

import math
from typing import Iterable

from coupon_ab_breaker.arm_guardrail.contracts import (
    ArmMetricSnapshot,
    ArmStopDecision,
)
from coupon_ab_breaker.cuped_estimator.contracts import RedemptionEventRecord

_EPS = 1e-12


def normal_cdf(z: float) -> float:
    """Standard normal cumulative distribution via stdlib erf."""
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def two_proportion_left_tail_p(
    control_trials: int,
    control_successes: int,
    arm_trials: int,
    arm_successes: int,
) -> tuple[float, float]:
    """One-sided pooled two-proportion z-test for H1: arm_rate < control_rate.

    Returns (z_score, p_value). Degenerate zero-variance cases report p=1.0 so they
    can never produce a silent NaN-driven false stop (TRAP-43 style guard).
    """
    if control_trials <= 0 or arm_trials <= 0:
        return 0.0, 1.0
    p_control = control_successes / control_trials
    p_arm = arm_successes / arm_trials
    pooled = (control_successes + arm_successes) / (control_trials + arm_trials)
    variance = pooled * (1.0 - pooled) * (1.0 / control_trials + 1.0 / arm_trials)
    if variance <= _EPS:
        # All Bernoulli trials share the same outcome: nothing statistically distinguishable.
        return 0.0, 1.0
    z_score = (p_arm - p_control) / math.sqrt(variance)
    p_value = normal_cdf(z_score)
    return round(z_score, 8), round(min(1.0, max(0.0, p_value)), 10)


def holm_bonferroni(raw_p_values: Iterable[float]) -> list[float]:
    """Return Holm-Bonferroni adjusted p-values aligned with the input ordering.

    Adjusted p for the k-th smallest p (1-based rank k among m tests) is the
    monotone envelope of (m - k + 1) * p_(k), capped at 1.0. This controls the
    family-wise error rate while being strictly more powerful than a plain
    Bonferroni correction.
    """
    pvals = list(raw_p_values)
    m = len(pvals)
    if m == 0:
        return []
    order = sorted(range(m), key=lambda idx: (pvals[idx], idx))
    adjusted_sorted: list[float] = [0.0] * m
    running_max = 0.0
    for rank, original_idx in enumerate(order, start=1):
        candidate = min(1.0, (m - rank + 1) * pvals[original_idx])
        running_max = max(running_max, candidate)
        adjusted_sorted[rank - 1] = running_max
    adjusted = [0.0] * m
    for rank, original_idx in enumerate(order):
        adjusted[original_idx] = round(adjusted_sorted[rank], 10)
    return adjusted


def _relative_uplift(arm_rate: float, control_rate: float) -> float | None:
    if abs(control_rate) <= _EPS:
        return None
    return round((arm_rate - control_rate) / abs(control_rate), 8)


def build_arm_metric_snapshots(
    *,
    experiment_id: str,
    control_variant: str,
    treatment_variants: Iterable[str],
    events: Iterable[RedemptionEventRecord],
    experiment_start_ts: int,
    min_propensity: float,
    max_weight: float,
    min_sample_per_arm: int,
) -> tuple[ArmMetricSnapshot, ...]:
    """Aggregate per-arm redemption counts, SNIPS debiased rates, and left-tail p-values."""
    # Local import keeps the DAG edge explicit (M8 -> M5 contracts/estimator only).
    from coupon_ab_breaker.cuped_estimator.estimator import estimate_ips_debiased_uplift

    event_list = [ev for ev in events if ev.event_ts >= experiment_start_ts]
    trials: dict[str, int] = {}
    successes: dict[str, int] = {}
    for ev in event_list:
        trials[ev.variant_id] = trials.get(ev.variant_id, 0) + 1
        if ev.redeemed:
            successes[ev.variant_id] = successes.get(ev.variant_id, 0) + 1

    ctrl_n = trials.get(control_variant, 0)
    ctrl_red = successes.get(control_variant, 0)
    ctrl_rate = (ctrl_red / ctrl_n) if ctrl_n > 0 else 0.0

    snapshots: list[ArmMetricSnapshot] = []
    for variant in treatment_variants:
        arm_n = trials.get(variant, 0)
        arm_red = successes.get(variant, 0)
        arm_rate = (arm_red / arm_n) if arm_n > 0 else 0.0
        _, raw_p = two_proportion_left_tail_p(ctrl_n, ctrl_red, arm_n, arm_red)

        ips = estimate_ips_debiased_uplift(
            events=event_list,
            experiment_start_ts=experiment_start_ts,
            control_variant=control_variant,
            treatment_variant=variant,
            min_propensity=min_propensity,
            max_weight=max_weight,
        )
        ctrl_ips = ips.control_ips_rate
        arm_ips = ips.treatment_ips_rate
        ips_rel = _relative_uplift(arm_ips, ctrl_ips)
        red_rel = _relative_uplift(arm_rate, ctrl_rate)

        if arm_n < min_sample_per_arm or ctrl_n < min_sample_per_arm:
            status = "INSUFFICIENT_ARM_SAMPLE"
            raw_p = 1.0
        elif ips.status_code != "IPS_OK":
            status = ips.status_code
        else:
            status = "ARM_METRIC_OK"

        snapshots.append(
            ArmMetricSnapshot(
                variant_id=variant,
                experiment_id=experiment_id,
                sample_size=arm_n,
                redemption_count=arm_red,
                control_redemption_rate=round(ctrl_rate, 8),
                arm_redemption_rate=round(arm_rate, 8),
                redemption_relative_uplift=red_rel,
                control_ips_rate=ctrl_ips,
                arm_ips_rate=arm_ips,
                ips_relative_uplift=ips_rel,
                raw_p_value=raw_p,
                status_code=status,
            )
        )
    return tuple(snapshots)


def decide_arm_stops(
    *,
    metrics: Iterable[ArmMetricSnapshot],
    alpha: float,
    max_redemption_drop_relative: float,
) -> tuple[ArmStopDecision, ...]:
    """Apply Holm-Bonferroni and the dual effect-size + significance gate (TRAP-55, TRAP-56)."""
    metric_list = list(metrics)
    adjusted = holm_bonferroni(item.raw_p_value for item in metric_list)
    drop_limit = abs(max_redemption_drop_relative)

    decisions: list[ArmStopDecision] = []
    for metric, adj_p in zip(metric_list, adjusted):
        red_breach = (
            metric.redemption_relative_uplift is not None
            and metric.redemption_relative_uplift < -drop_limit
        )
        ips_breach = (
            metric.ips_relative_uplift is not None
            and metric.ips_relative_uplift < -drop_limit
        )
        significant = adj_p < alpha and metric.status_code not in {
            "INSUFFICIENT_ARM_SAMPLE",
            "INSUFFICIENT_ARM_EVENTS",
        }
        should_stop = significant and (red_breach or ips_breach)

        if not should_stop:
            state = "ACTIVE"
            if metric.status_code == "INSUFFICIENT_ARM_SAMPLE":
                reason_code = "ARM_SAMPLE_PENDING"
                detail = (
                    f"arm {metric.variant_id} below minimum sample guard "
                    f"(n={metric.sample_size}); stop decision withheld"
                )
            else:
                reason_code = "ARM_HEALTHY"
                detail = (
                    f"arm {metric.variant_id} within guardrails "
                    f"(adj_p={adj_p}, red_rel={metric.redemption_relative_uplift}, "
                    f"ips_rel={metric.ips_relative_uplift})"
                )
        elif ips_breach:
            state = "STOPPED"
            reason_code = "IPS_ARM_DEGRADATION_TRIP"
            detail = (
                f"SNIPS position-debiased uplift regressed on arm {metric.variant_id}: "
                f"ips_rel={metric.ips_relative_uplift} < -{drop_limit}, adj_p={adj_p}"
            )
        else:
            state = "STOPPED"
            reason_code = "REDEMPTION_ARM_DEGRADATION_TRIP"
            detail = (
                f"redemption uplift regressed on arm {metric.variant_id}: "
                f"red_rel={metric.redemption_relative_uplift} < -{drop_limit}, adj_p={adj_p}"
            )

        decisions.append(
            ArmStopDecision(
                variant_id=metric.variant_id,
                experiment_id=metric.experiment_id,
                state=state,
                reason_code=reason_code,
                reason_detail=detail,
                raw_p_value=metric.raw_p_value,
                adjusted_p_value=adj_p,
                redemption_relative_uplift=metric.redemption_relative_uplift,
                ips_relative_uplift=metric.ips_relative_uplift,
                effective_sample_size=metric.sample_size,
                should_stop=should_stop,
            )
        )
    return tuple(decisions)
