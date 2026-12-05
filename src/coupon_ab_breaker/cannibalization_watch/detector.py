"""Pure cross-layer cannibalization detector using a one-sided two-proportion z-test (TRAP-57)."""

from __future__ import annotations

from collections import defaultdict
from typing import Iterable, Mapping

from coupon_ab_breaker.arm_guardrail.arm_stats import two_proportion_left_tail_p
from coupon_ab_breaker.cannibalization_watch.contracts import (
    CannibalizationAlert,
    CannibalizationCohort,
)

_EPS = 1e-12


def aggregate_user_redemptions(
    events: Iterable[Mapping[str, object]],
    *,
    layer_id: str,
    since_ts: int | None = None,
) -> dict[str, tuple[int, int]]:
    """Aggregate impacted-layer events into user_id -> (event_count, redemption_count)."""
    counters: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for ev in events:
        if str(ev.get("layer_id", "")) != layer_id:
            continue
        event_ts = int(ev.get("event_ts", 0))
        if since_ts is not None and event_ts < since_ts:
            continue
        uid = str(ev["user_id"])
        counters[uid][0] += 1
        if bool(ev.get("redeemed", False)):
            counters[uid][1] += 1
    return {uid: (pair[0], pair[1]) for uid, pair in counters.items()}


def build_cohorts(
    *,
    user_source_variant: Mapping[str, str],
    user_redemptions: Mapping[str, tuple[int, int]],
    source_variant_id: str,
    control_variant_id: str,
) -> tuple[CannibalizationCohort, CannibalizationCohort]:
    """Split impacted-layer users into an exposed cohort and an unexposed control cohort."""
    exposed_users = {
        uid for uid, variant in user_source_variant.items() if variant == source_variant_id
    }
    unexposed_users = {
        uid for uid, variant in user_source_variant.items() if variant == control_variant_id
    }

    def _cohort(label: str, users: set[str]) -> CannibalizationCohort:
        redemptions = 0
        active = 0
        for uid in users:
            pair = user_redemptions.get(uid)
            if pair is None:
                continue
            active += 1
            redemptions += pair[1]
        rate = redemptions / active if active > 0 else 0.0
        return CannibalizationCohort(
            cohort_label=label,
            user_count=active,
            redemption_count=redemptions,
            redemption_rate=round(rate, 8),
        )

    exposed = _cohort(f"exposed:{source_variant_id}", exposed_users)
    unexposed = _cohort(f"unexposed:{control_variant_id}", unexposed_users)
    return exposed, unexposed


def detect_cannibalization(
    *,
    domain_id: str,
    source_layer_id: str,
    impacted_layer_id: str,
    source_variant_id: str,
    control_variant_id: str,
    user_source_variant: Mapping[str, str],
    user_redemptions: Mapping[str, tuple[int, int]],
    alpha: float,
    min_relative_drop: float,
    min_sample_per_cohort: int,
) -> CannibalizationAlert:
    """Flag significant negative cross-layer cannibalization with explicit empty-state codes."""
    exposed, unexposed = build_cohorts(
        user_source_variant=user_source_variant,
        user_redemptions=user_redemptions,
        source_variant_id=source_variant_id,
        control_variant_id=control_variant_id,
    )

    if exposed.user_count == 0 or unexposed.user_count == 0:
        status = "EMPTY_COHORT"
        z_score, p_value = 0.0, 1.0
    elif (
        exposed.user_count < min_sample_per_cohort
        or unexposed.user_count < min_sample_per_cohort
    ):
        status = "INSUFFICIENT_COHORT_SAMPLE"
        z_score, p_value = two_proportion_left_tail_p(
            unexposed.user_count,
            unexposed.redemption_count,
            exposed.user_count,
            exposed.redemption_count,
        )
    else:
        z_score, p_value = two_proportion_left_tail_p(
            unexposed.user_count,
            unexposed.redemption_count,
            exposed.user_count,
            exposed.redemption_count,
        )
        status = "CANNI_TEST_OK"

    relative_change: float | None = None
    if abs(unexposed.redemption_rate) > _EPS:
        relative_change = round(
            (exposed.redemption_rate - unexposed.redemption_rate)
            / abs(unexposed.redemption_rate),
            8,
        )

    significant_negative = p_value < alpha and z_score < 0.0
    material_drop = (
        relative_change is not None and relative_change < -abs(min_relative_drop)
    )
    alert = significant_negative and material_drop and status == "CANNI_TEST_OK"
    if alert:
        status = "CANNIBALIZATION_ALERT"
    elif status == "CANNI_TEST_OK":
        status = "NO_CANNIBALIZATION"

    return CannibalizationAlert(
        domain_id=domain_id,
        source_layer_id=source_layer_id,
        impacted_layer_id=impacted_layer_id,
        source_variant_id=source_variant_id,
        exposed=exposed,
        unexposed=unexposed,
        relative_rate_change=relative_change,
        z_score=z_score,
        p_value=p_value,
        alpha=alpha,
        min_relative_drop=abs(min_relative_drop),
        significant_negative=significant_negative,
        alert=alert,
        status_code=status,
    )
