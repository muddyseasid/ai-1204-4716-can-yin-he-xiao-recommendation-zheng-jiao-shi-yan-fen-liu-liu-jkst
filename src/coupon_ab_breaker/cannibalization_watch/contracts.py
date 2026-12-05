"""M9 contracts: same-domain cross-layer cannibalization alerts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CannibalizationCohort:
    """Aggregate redemption behaviour for one exposure cohort on a downstream layer."""

    cohort_label: str
    user_count: int
    redemption_count: int
    redemption_rate: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "cohort_label": self.cohort_label,
            "user_count": self.user_count,
            "redemption_count": self.redemption_count,
            "redemption_rate": self.redemption_rate,
        }


@dataclass(frozen=True)
class CannibalizationAlert:
    """Two-proportion z-test result comparing exposed vs unexposed cohorts across layers."""

    domain_id: str
    source_layer_id: str
    impacted_layer_id: str
    source_variant_id: str
    exposed: CannibalizationCohort
    unexposed: CannibalizationCohort
    relative_rate_change: float | None
    z_score: float
    p_value: float
    alpha: float
    min_relative_drop: float
    significant_negative: bool
    alert: bool
    status_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain_id": self.domain_id,
            "source_layer_id": self.source_layer_id,
            "impacted_layer_id": self.impacted_layer_id,
            "source_variant_id": self.source_variant_id,
            "exposed": self.exposed.to_dict(),
            "unexposed": self.unexposed.to_dict(),
            "relative_rate_change": self.relative_rate_change,
            "z_score": self.z_score,
            "p_value": self.p_value,
            "alpha": self.alpha,
            "min_relative_drop": self.min_relative_drop,
            "significant_negative": self.significant_negative,
            "alert": self.alert,
            "status_code": self.status_code,
        }


@dataclass(frozen=True)
class CannibalizationReport:
    """All cross-layer cannibalization alerts for one business domain."""

    domain_id: str
    alerts: tuple[CannibalizationAlert, ...]

    @property
    def has_protection_alert(self) -> bool:
        return any(item.alert for item in self.alerts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain_id": self.domain_id,
            "has_protection_alert": self.has_protection_alert,
            "alerts": [item.to_dict() for item in self.alerts],
        }
