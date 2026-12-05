"""Unit tests for M9 cannibalization_watch: same-domain cross-layer protection alerts."""

from __future__ import annotations

import unittest

from coupon_ab_breaker.cannibalization_watch import CannibalizationWatchService
from coupon_ab_breaker.cannibalization_watch.detector import (
    aggregate_user_redemptions,
    build_cohorts,
    detect_cannibalization,
)
from coupon_ab_breaker.core.exp_store import ExperimentStore
from coupon_ab_breaker.layer_topology import (
    LayerTopologyService,
    LayerUpdateRequest,
    VariantWeightSpec,
)
from coupon_ab_breaker.mutex_arbiter import MutexArbiterService, TrafficContext
from coupon_ab_breaker.ortho_hasher import OrthoHasherService

START = 1735689600
DOMAIN = "domain_dining_home"


def build_two_layers(store: ExperimentStore) -> LayerTopologyService:
    topology = LayerTopologyService(store)
    topology.register_or_update_layer(
        LayerUpdateRequest(
            layer_id="layer_upstream",
            layer_name="upstream_recall",
            domain_id=DOMAIN,
            salt="salt_upstream_01",
            experiment_start_ts=START,
            variants=(
                VariantWeightSpec("exp_up", "control", 1.0, is_control=True),
                VariantWeightSpec("exp_up", "aggressive_push", 1.0),
            ),
        )
    )
    topology.register_or_update_layer(
        LayerUpdateRequest(
            layer_id="layer_downstream",
            layer_name="downstream_rank",
            domain_id=DOMAIN,
            salt="salt_downstream_02",
            experiment_start_ts=START,
            variants=(
                VariantWeightSpec("exp_down", "control", 1.0, is_control=True),
                VariantWeightSpec("exp_down", "rerank_v1", 1.0),
            ),
        )
    )
    return topology


def assign_source_users(store: ExperimentStore, topology: LayerTopologyService) -> dict[str, str]:
    """Assign a fixed pool of users on the upstream layer and return user -> variant."""
    arbiter = MutexArbiterService(store, OrthoHasherService(store, topology))
    mapping: dict[str, str] = {}
    for i in range(400):
        uid = f"diner_{i:04d}"
        receipt = arbiter.assign_traffic(
            TrafficContext(
                request_id=f"src_req_{i}",
                user_id=uid,
                layer_id="layer_upstream",
                request_ts=START + 100,
            )
        )
        mapping[uid] = receipt.variant_id
    return mapping


def emit_downstream_events(
    store: ExperimentStore, mapping: dict[str, str], *, exposed_redemption_every: int
) -> None:
    events = []
    for idx, (uid, source_variant) in enumerate(sorted(mapping.items())):
        # Unexposed/control users redeem steadily every 4th event (~25%).
        if source_variant == "control":
            redeemed = idx % 4 == 0
        else:
            # Exposed users suffer cannibalization: far fewer downstream redemptions.
            redeemed = idx % exposed_redemption_every == 0
        events.append(
            {
                "event_id": f"down_{idx}",
                "layer_id": "layer_downstream",
                "experiment_id": "exp_down",
                "user_id": uid,
                "variant_id": "rerank_v1" if source_variant == "aggressive_push" else "control",
                "event_ts": START + 500 + idx,
                "impression_ts": START + 400 + idx,
                "redeemed": redeemed,
                "gmv_cents": 1000.0 if redeemed else 0.0,
                "slot_position": 1,
                "propensity": 0.8,
            }
        )
    store.append_redemption_events(events)


class TestCannibalizationDetector(unittest.TestCase):
    def test_cohort_split_and_aggregation(self) -> None:
        mapping = {"u1": "control", "u2": "control", "u3": "treat", "u4": "treat"}
        redemptions = {"u1": (1, 1), "u2": (1, 0), "u3": (1, 0), "u4": (1, 0)}
        exposed, unexposed = build_cohorts(
            user_source_variant=mapping,
            user_redemptions=redemptions,
            source_variant_id="treat",
            control_variant_id="control",
        )
        self.assertEqual(exposed.user_count, 2)
        self.assertEqual(exposed.redemption_count, 0)
        self.assertEqual(unexposed.user_count, 2)
        self.assertEqual(unexposed.redemption_count, 1)

    def test_alert_requires_significance_and_material_drop(self) -> None:
        alert = detect_cannibalization(
            domain_id=DOMAIN,
            source_layer_id="s",
            impacted_layer_id="d",
            source_variant_id="t",
            control_variant_id="c",
            user_source_variant={
                **{f"c_{i}": "c" for i in range(100)},
                **{f"t_{i}": "t" for i in range(100)},
            },
            user_redemptions={
                **{f"c_{i}": (1, 1 if i % 4 == 0 else 0) for i in range(100)},
                **{f"t_{i}": (1, 1 if i % 25 == 0 else 0) for i in range(100)},
            },
            alpha=0.05,
            min_relative_drop=0.03,
            min_sample_per_cohort=50,
        )
        self.assertTrue(alert.alert)
        self.assertEqual(alert.status_code, "CANNIBALIZATION_ALERT")
        self.assertLess(alert.p_value, 0.05)
        self.assertIsNotNone(alert.relative_rate_change)
        self.assertLess(alert.relative_rate_change, -0.03)

    def test_empty_cohort_returns_explicit_code_no_alert(self) -> None:
        alert = detect_cannibalization(
            domain_id=DOMAIN,
            source_layer_id="s",
            impacted_layer_id="d",
            source_variant_id="t",
            control_variant_id="c",
            user_source_variant={"u1": "c"},
            user_redemptions={"u1": (1, 1)},
            alpha=0.05,
            min_relative_drop=0.03,
            min_sample_per_cohort=50,
        )
        self.assertFalse(alert.alert)
        self.assertEqual(alert.status_code, "EMPTY_COHORT")

    def test_aggregation_ignores_other_layers_and_pre_start_events(self) -> None:
        rows = [
            {"layer_id": "keep", "user_id": "u1", "event_ts": 100, "redeemed": True},
            {"layer_id": "keep", "user_id": "u1", "event_ts": 101, "redeemed": False},
            {"layer_id": "drop", "user_id": "u1", "event_ts": 102, "redeemed": True},
            {"layer_id": "keep", "user_id": "u2", "event_ts": 50, "redeemed": True},
        ]
        agg = aggregate_user_redemptions(rows, layer_id="keep", since_ts=90)
        self.assertEqual(agg, {"u1": (2, 1)})


class TestCannibalizationWatchService(unittest.TestCase):
    def setUp(self) -> None:
        self.store = ExperimentStore(":memory:")
        self.topology = build_two_layers(self.store)
        self.watch = CannibalizationWatchService(self.store)

    def tearDown(self) -> None:
        self.store.close()

    def test_trap57_significant_negative_cross_layer_cannibalization_alerts(self) -> None:
        mapping = assign_source_users(self.store, self.topology)
        # Exposed cohort redeems downstream far less (every 25th vs every 4th).
        emit_downstream_events(
            self.store, mapping, exposed_redemption_every=25
        )
        report = self.watch.evaluate_domain(DOMAIN)
        self.assertTrue(report.has_protection_alert)
        alert = next(a for a in report.alerts if a.alert)
        self.assertEqual(alert.source_layer_id, "layer_upstream")
        self.assertEqual(alert.impacted_layer_id, "layer_downstream")
        self.assertEqual(alert.source_variant_id, "aggressive_push")
        self.assertGreaterEqual(alert.exposed.user_count, 50)
        self.assertGreaterEqual(alert.unexposed.user_count, 50)

    def test_healthy_downstream_does_not_alert(self) -> None:
        mapping = assign_source_users(self.store, self.topology)
        # Same redemption cadence in both cohorts -> no material cannibalization.
        emit_downstream_events(self.store, mapping, exposed_redemption_every=4)
        report = self.watch.evaluate_domain(DOMAIN)
        self.assertFalse(report.has_protection_alert)
        self.assertTrue(
            all(a.status_code in {"NO_CANNIBALIZATION", "INSUFFICIENT_COHORT_SAMPLE"}
                for a in report.alerts)
        )

    def test_evaluate_all_domains_partitions_by_domain(self) -> None:
        # An isolated third layer in a different domain produces an empty-alert report.
        self.topology.register_or_update_layer(
            LayerUpdateRequest(
                layer_id="layer_other_domain",
                layer_name="other",
                domain_id="domain_other",
                salt="salt_other_03",
                experiment_start_ts=START,
                variants=(
                    VariantWeightSpec("exp_other", "control", 1.0, is_control=True),
                    VariantWeightSpec("exp_other", "treat", 1.0),
                ),
            )
        )
        reports = {r.domain_id: r for r in self.watch.evaluate_all_domains()}
        self.assertEqual(set(reports), {DOMAIN, "domain_other"})
        self.assertEqual(reports["domain_other"].alerts, ())


if __name__ == "__main__":
    unittest.main()
