"""M9: Same-domain cross-layer cannibalization watch with protection alerts."""

from coupon_ab_breaker.cannibalization_watch.contracts import (
    CannibalizationAlert,
    CannibalizationCohort,
    CannibalizationReport,
)
from coupon_ab_breaker.cannibalization_watch.service import CannibalizationWatchService

__all__ = [
    "CannibalizationAlert",
    "CannibalizationCohort",
    "CannibalizationReport",
    "CannibalizationWatchService",
]
