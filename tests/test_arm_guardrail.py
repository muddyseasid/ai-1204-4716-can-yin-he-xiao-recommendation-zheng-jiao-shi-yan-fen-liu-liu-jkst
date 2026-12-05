"""Unit tests for M8 arm_guardrail: Holm correction, single-arm isolation, ratio conservation."""

from __future__ import annotations

import unittest

from coupon_ab_breaker.arm_guardrail import ArmGuardrailService
from coupon_ab_breaker.arm_guardrail.arm_stats import (
    holm_bonferroni,
    two_proportion_left_tail_p,
)
from coupon_ab_breaker.core.exp_store import ExperimentStore, OptimisticLockError
from coupon_ab_breaker.layer_topology import (
    LayerTopologyService,
    LayerUpdateRequest,
    VariantWeightSpec,
)
from coupon_ab_breaker.mutex_arbiter import MutexArbiterService, TrafficContext
from coupon_ab_breaker.ortho_hasher import OrthoHasherService

START = 1735689600


def build_three_arm_layer(store: ExperimentStore) -> LayerTopologyService:
    topology = LayerTopologyService(store)
    topology.register_or_update_layer(
        LayerUpdateRequest(
            layer_id="layer_multi_arm",
            layer_name="multi_arm_dining",
            domain_id="domain_dining_home",
            salt="salt_multi_arm_01",
            experiment_start_ts=START,
            variants=(
                VariantWeightSpec("exp_multi", "control", 1.0, is_control=True),
                VariantWeightSpec("exp_multi", "arm_good", 1.0),
                VariantWeightSpec("exp_multi", "arm_bad", 1.0),
            ),
        )
    )
    return topology


def ingest_arm_events(store: ExperimentStore, *, arm_bad_rate: int, arm_good_rate: int) -> None:
    events = []
    # 200 users per arm -> comfortably above min_sample_per_arm.
    for i in range(200):
        events.append(
            {
                "event_id": f"ctrl_{i}",
                "layer_id": "layer_multi_arm",
                "experiment_id": "exp_multi",
                "user_id": f"ctrl_u_{i}",
                "variant_id": "control",
                "event_ts": START + 100 + i,
                "impression_ts": START + i,
                "redeemed": i % 4 == 0,  # 25% baseline redemption
                "gmv_cents": 1000.0 if i % 4 == 0 else 0.0,
                "slot_position": 1,
                "propensity": 0.8,
            }
        )
        events.append(
            {
                "event_id": f"good_{i}",
                "layer_id": "layer_multi_arm",
                "experiment_id": "exp_multi",
                "user_id": f"good_u_{i}",
                "variant_id": "arm_good",
                "event_ts": START + 100 + i,
                "impression_ts": START + i,
                "redeemed": i % arm_good_rate == 0,
                "gmv_cents": 1000.0 if i % arm_good_rate == 0 else 0.0,
                "slot_position": 1,
                "propensity": 0.8,
            }
        )
        events.append(
            {
                "event_id": f"bad_{i}",
                "layer_id": "layer_multi_arm",
                "experiment_id": "exp_multi",
                "user_id": f"bad_u_{i}",
                "variant_id": "arm_bad",
                "event_ts": START + 100 + i,
                "impression_ts": START + i,
                "redeemed": i % arm_bad_rate == 0,
                "gmv_cents": 1000.0 if i % arm_bad_rate == 0 else 0.0,
                "slot_position": 1,
                "propensity": 0.8,
            }
        )
    store.append_redemption_events(events)


class TestHolmBonferroni(unittest.TestCase):
    def test_trap56_holm_is_less_conservative_than_plain_bonferroni_and_monotone(self) -> None:
        raw = [0.01, 0.02, 0.03, 0.5]
        adjusted = holm_bonferroni(raw)
        # Sorted p: 0.01,0.02,0.03,0.5 (m=4) -> envelope of 4p,3p,2p,1p.
        self.assertEqual(adjusted, [0.04, 0.06, 0.06, 0.5])
        # Adjusted p must never be smaller than raw p and stays in [0, 1].
        for r, a in zip(raw, adjusted):
            self.assertGreaterEqual(a, r)
            self.assertLessEqual(a, 1.0)

    def test_holm_empty_and_single(self) -> None:
        self.assertEqual(holm_bonferroni([]), [])
        self.assertEqual(holm_bonferroni([0.12]), [0.12])

    def test_two_proportion_left_tail_p_detects_degradation(self) -> None:
        z, p = two_proportion_left_tail_p(200, 50, 200, 10)
        self.assertLess(z, 0.0)
        self.assertLess(p, 0.001)

    def test_two_proportion_zero_variance_is_safe(self) -> None:
        z, p = two_proportion_left_tail_p(100, 0, 100, 0)
        self.assertEqual(p, 1.0)
        self.assertEqual(z, 0.0)


class TestArmGuardrailService(unittest.TestCase):
    def setUp(self) -> None:
        self.store = ExperimentStore(":memory:")
        self.topology = build_three_arm_layer(self.store)
        self.guard = ArmGuardrailService(self.store)
        self.hasher = OrthoHasherService(self.store, self.topology)
        self.arbiter = MutexArbiterService(self.store, self.hasher)

    def tearDown(self) -> None:
        self.store.close()

    def test_trap55_only_bad_arm_is_stopped_healthy_arm_and_layer_breaker_unaffected(self) -> None:
        # control 25%, good arm 25%, bad arm 5% -> large significant degradation on bad only.
        ingest_arm_events(self.store, arm_bad_rate=20, arm_good_rate=4)
        report = self.guard.evaluate_and_enforce("layer_multi_arm")

        self.assertEqual(report.stopped_variants, ("arm_bad",))
        decisions = {d.variant_id: d for d in report.stop_decisions}
        self.assertEqual(decisions["arm_bad"].state, "STOPPED")
        self.assertEqual(decisions["arm_good"].state, "ACTIVE")
        # Layer-wide breaker must remain CLOSED: no collective punishment.
        self.assertEqual(self.store.get_breaker_state("layer_multi_arm")["state"], "CLOSED")
        self.assertLess(decisions["arm_bad"].adjusted_p_value, report.alpha)

    def test_trap55_stopped_arm_traffic_reroutes_to_control_but_healthy_arm_keeps_share(self) -> None:
        ingest_arm_events(self.store, arm_bad_rate=20, arm_good_rate=4)
        self.guard.evaluate_and_enforce("layer_multi_arm")

        # Find users hashing into the bad arm and confirm they now get control.
        bad_arm_users = []
        good_arm_users = []
        for i in range(600):
            uid = f"probe_{i:04d}"
            route = self.hasher.route_user(uid, "layer_multi_arm")
            if route.reason_code == "ARM_GUARDRAIL_STOP_FALLBACK":
                bad_arm_users.append(uid)
            elif route.arm_guard_state == "ACTIVE" and route.variant_id == "arm_good":
                good_arm_users.append(uid)
        self.assertTrue(bad_arm_users, "expected at least one user hashed into the stopped arm")
        self.assertTrue(good_arm_users, "healthy arm must still receive traffic")

        for uid in bad_arm_users:
            receipt = self.arbiter.assign_traffic(
                TrafficContext(request_id=f"r_{uid}", user_id=uid, layer_id="layer_multi_arm",
                                request_ts=START + 4000)
            )
            self.assertEqual(receipt.variant_id, "control")
            self.assertTrue(receipt.forced_control_fallback)
            self.assertEqual(receipt.arm_guard_state, "STOPPED")
        for uid in good_arm_users[:10]:
            receipt = self.arbiter.assign_traffic(
                TrafficContext(request_id=f"g_{uid}", user_id=uid, layer_id="layer_multi_arm",
                                request_ts=START + 4000)
            )
            self.assertEqual(receipt.variant_id, "arm_good")
            self.assertFalse(receipt.forced_control_fallback)

    def test_control_allocation_ratio_unchanged_after_single_arm_stop(self) -> None:
        layer_before = self.topology.get_layer("layer_multi_arm")
        ratios_before = layer_before.expected_ratios("exp_multi")
        ingest_arm_events(self.store, arm_bad_rate=20, arm_good_rate=4)
        self.guard.evaluate_and_enforce("layer_multi_arm")
        layer_after = self.topology.get_layer("layer_multi_arm")

        # Topology/allocations are never rewritten by an arm stop.
        self.assertEqual(layer_after.version, layer_before.version)
        self.assertEqual(layer_after.topology_hash, layer_before.topology_hash)
        self.assertEqual(layer_after.expected_ratios("exp_multi"), ratios_before)

    def test_trap58_arm_stop_invalidates_stale_route_cache_immediately(self) -> None:
        # Prime the cache with a healthy routing decision for a bad-arm user.
        target_uid = None
        for i in range(600):
            uid = f"cache_{i:04d}"
            route = self.hasher.route_user(uid, "layer_multi_arm")
            if route.variant_id == "arm_bad":
                target_uid = uid
                break
        self.assertIsNotNone(target_uid)
        stats_before = self.hasher.cache_stats()

        ingest_arm_events(self.store, arm_bad_rate=20, arm_good_rate=4)
        self.guard.evaluate_and_enforce("layer_multi_arm")

        rerouted = self.hasher.route_user(target_uid, "layer_multi_arm")
        self.assertEqual(rerouted.variant_id, "control")
        self.assertEqual(rerouted.reason_code, "ARM_GUARDRAIL_STOP_FALLBACK")
        self.assertGreater(
            self.hasher.cache_stats().invalidations, stats_before.invalidations
        )

    def test_insufficient_sample_withholds_stop_to_avoid_false_positive(self) -> None:
        # Only a handful of events per arm -> below min_sample_per_arm.
        few_events = [
            {
                "event_id": f"few_{i}",
                "layer_id": "layer_multi_arm",
                "experiment_id": "exp_multi",
                "user_id": f"few_u_{i}",
                "variant_id": ["control", "arm_bad"][i % 2],
                "event_ts": START + 100 + i,
                "impression_ts": START + i,
                "redeemed": i % 2 == 0,
                "gmv_cents": 1000.0 if i % 2 == 0 else 0.0,
                "slot_position": 1,
                "propensity": 0.8,
            }
            for i in range(20)
        ]
        self.store.append_redemption_events(few_events)
        report = self.guard.evaluate_layer_from_store("layer_multi_arm")
        self.assertEqual(report.stopped_variants, ())
        statuses = {m.variant_id: m.status_code for m in report.arm_metrics}
        self.assertEqual(statuses["arm_bad"], "INSUFFICIENT_ARM_SAMPLE")

    def test_trap26_arm_guardrail_optimistic_lock_rejects_stale_reactivation(self) -> None:
        ingest_arm_events(self.store, arm_bad_rate=20, arm_good_rate=4)
        self.guard.evaluate_and_enforce("layer_multi_arm")
        snap = self.guard.get_snapshot("layer_multi_arm", "arm_bad")
        self.assertEqual(snap.state, "STOPPED")

        with self.assertRaises(OptimisticLockError):
            self.guard.reactivate_arm(
                layer_id="layer_multi_arm",
                variant_id="arm_bad",
                expected_version=snap.version - 1,
            )
        restored = self.guard.reactivate_arm(
            layer_id="layer_multi_arm",
            variant_id="arm_bad",
            expected_version=snap.version,
        )
        self.assertEqual(restored.state, "ACTIVE")
        self.assertEqual(restored.version, snap.version + 1)

    def test_healthy_arms_do_not_get_spurious_version_bumps_on_re_evaluation(self) -> None:
        ingest_arm_events(self.store, arm_bad_rate=20, arm_good_rate=4)
        self.guard.evaluate_and_enforce("layer_multi_arm")
        good_first = self.guard.get_snapshot("layer_multi_arm", "arm_good")
        self.guard.evaluate_and_enforce("layer_multi_arm")
        good_second = self.guard.get_snapshot("layer_multi_arm", "arm_good")
        self.assertEqual(good_first.version, good_second.version)


if __name__ == "__main__":
    unittest.main()
