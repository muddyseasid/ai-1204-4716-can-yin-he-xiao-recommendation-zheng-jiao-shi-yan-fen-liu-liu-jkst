"""M8: Per-arm guardrail with Holm-Bonferroni stop control and single-arm traffic isolation."""

from coupon_ab_breaker.arm_guardrail.contracts import (
    ArmGuardrailReport,
    ArmGuardrailSnapshot,
    ArmMetricSnapshot,
    ArmStopDecision,
)
from coupon_ab_breaker.arm_guardrail.service import ArmGuardrailService

__all__ = [
    "ArmGuardrailReport",
    "ArmGuardrailService",
    "ArmGuardrailSnapshot",
    "ArmMetricSnapshot",
    "ArmStopDecision",
]
