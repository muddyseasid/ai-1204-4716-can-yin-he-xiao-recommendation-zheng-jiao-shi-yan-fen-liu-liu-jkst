"""M8 contracts: per-arm guardrail evaluation, Holm-adjusted stop decisions, and snapshots."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

VALID_ARM_GUARD_STATES = ("ACTIVE", "STOPPED")


@dataclass(frozen=True)
class ArmMetricSnapshot:
    """Redemption and SNIPS position-debiased metrics for one arm relative to control."""

    variant_id: str
    experiment_id: str
    sample_size: int
    redemption_count: int
    control_redemption_rate: float
    arm_redemption_rate: float
    redemption_relative_uplift: float | None
    control_ips_rate: float
    arm_ips_rate: float
    ips_relative_uplift: float | None
    raw_p_value: float
    status_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "variant_id": self.variant_id,
            "experiment_id": self.experiment_id,
            "sample_size": self.sample_size,
            "redemption_count": self.redemption_count,
            "control_redemption_rate": self.control_redemption_rate,
            "arm_redemption_rate": self.arm_redemption_rate,
            "redemption_relative_uplift": self.redemption_relative_uplift,
            "control_ips_rate": self.control_ips_rate,
            "arm_ips_rate": self.arm_ips_rate,
            "ips_relative_uplift": self.ips_relative_uplift,
            "raw_p_value": self.raw_p_value,
            "status_code": self.status_code,
        }


@dataclass(frozen=True)
class ArmStopDecision:
    """Guardrail verdict for a single arm after Holm-Bonferroni multiple-testing control."""

    variant_id: str
    experiment_id: str
    state: str
    reason_code: str
    reason_detail: str
    raw_p_value: float
    adjusted_p_value: float
    redemption_relative_uplift: float | None
    ips_relative_uplift: float | None
    effective_sample_size: int
    should_stop: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "variant_id": self.variant_id,
            "experiment_id": self.experiment_id,
            "state": self.state,
            "reason_code": self.reason_code,
            "reason_detail": self.reason_detail,
            "raw_p_value": self.raw_p_value,
            "adjusted_p_value": self.adjusted_p_value,
            "redemption_relative_uplift": self.redemption_relative_uplift,
            "ips_relative_uplift": self.ips_relative_uplift,
            "effective_sample_size": self.effective_sample_size,
            "should_stop": self.should_stop,
        }


@dataclass(frozen=True)
class ArmGuardrailReport:
    """Layer-wide per-arm guardrail evaluation bundle consumed by breaker routing and verdicts."""

    layer_id: str
    control_variant: str
    alpha: float
    max_redemption_drop_relative: float
    min_sample_per_arm: int
    arm_metrics: tuple[ArmMetricSnapshot, ...]
    stop_decisions: tuple[ArmStopDecision, ...]
    stopped_variants: tuple[str, ...]
    multiple_testing_method: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "control_variant": self.control_variant,
            "alpha": self.alpha,
            "max_redemption_drop_relative": self.max_redemption_drop_relative,
            "min_sample_per_arm": self.min_sample_per_arm,
            "arm_metrics": [item.to_dict() for item in self.arm_metrics],
            "stop_decisions": [item.to_dict() for item in self.stop_decisions],
            "stopped_variants": list(self.stopped_variants),
            "multiple_testing_method": self.multiple_testing_method,
        }


@dataclass(frozen=True)
class ArmGuardrailSnapshot:
    """Persisted per-arm guardrail state row."""

    layer_id: str
    experiment_id: str
    variant_id: str
    state: str
    reason_code: str
    reason_detail: str
    redemption_relative_uplift: float | None
    ips_relative_uplift: float | None
    raw_p_value: float | None
    adjusted_p_value: float | None
    effective_sample_size: int
    version: int
    stopped_at: str | None
    updated_at: str

    @classmethod
    def from_store_row(cls, row: dict[str, Any]) -> "ArmGuardrailSnapshot":
        return cls(
            layer_id=str(row["layer_id"]),
            experiment_id=str(row["experiment_id"]),
            variant_id=str(row["variant_id"]),
            state=str(row["state"]),
            reason_code=str(row["reason_code"]),
            reason_detail=str(row["reason_detail"]),
            redemption_relative_uplift=row.get("redemption_relative_uplift"),
            ips_relative_uplift=row.get("ips_relative_uplift"),
            raw_p_value=row.get("raw_p_value"),
            adjusted_p_value=row.get("adjusted_p_value"),
            effective_sample_size=int(row.get("effective_sample_size", 0)),
            version=int(row["version"]),
            stopped_at=row.get("stopped_at"),
            updated_at=str(row.get("updated_at", "")),
        )

    def is_stopped(self) -> bool:
        return self.state == "STOPPED"

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "experiment_id": self.experiment_id,
            "variant_id": self.variant_id,
            "state": self.state,
            "reason_code": self.reason_code,
            "reason_detail": self.reason_detail,
            "redemption_relative_uplift": self.redemption_relative_uplift,
            "ips_relative_uplift": self.ips_relative_uplift,
            "raw_p_value": self.raw_p_value,
            "adjusted_p_value": self.adjusted_p_value,
            "effective_sample_size": self.effective_sample_size,
            "version": self.version,
            "stopped_at": self.stopped_at,
            "updated_at": self.updated_at,
        }
