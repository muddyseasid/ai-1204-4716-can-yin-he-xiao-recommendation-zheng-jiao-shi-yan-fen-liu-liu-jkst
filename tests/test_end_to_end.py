"""End-to-end integration tests: CLI, HTTP dispatch, WAL propagation, and anti-naive checks."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from coupon_ab_breaker.arm_guardrail import ArmGuardrailService
from coupon_ab_breaker.cli import main as cli_main
from coupon_ab_breaker.core.exp_store import ExperimentStore
from coupon_ab_breaker.layer_topology import LayerTopologyService
from coupon_ab_breaker.mutex_arbiter import MutexArbiterService, TrafficContext
from coupon_ab_breaker.ortho_hasher import OrthoHasherService
from coupon_ab_breaker.server import AppContainer, dispatch_request


class TestEndToEnd(unittest.TestCase):
    def test_cli_demo_runs_all_scenarios_and_trips_srm_and_ips_breakers(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["demo"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "demo")
        self.assertTrue(payload["topology_audit"]["conservation_ok"])
        self.assertEqual(payload["topology_audit"]["salt_conflicts"], [])
        self.assertTrue(payload["orthogonality_audit"]["is_orthogonal"])

        verdicts = payload["verdicts"]
        self.assertEqual(verdicts["baseline_rank"]["decision"], "RELEASE_APPROVED")
        self.assertEqual(verdicts["baseline_rank"]["breaker_state"], "CLOSED")
        self.assertEqual(verdicts["srm_breaker_trip"]["decision"], "CIRCUIT_TRIPPED_FALLBACK")
        self.assertEqual(verdicts["srm_breaker_trip"]["breaker_state"], "OPEN")
        self.assertTrue(verdicts["srm_breaker_trip"]["reconciliation_ok"])

        # Anti-naive IPS check: naive lift > 0 but IPS lift < 0 -> circuit trips!
        ips_v = verdicts["ips_position_bias"]
        self.assertEqual(ips_v["decision"], "CIRCUIT_TRIPPED_FALLBACK")
        self.assertEqual(ips_v["breaker_state"], "OPEN")
        self.assertLess(ips_v["ips_uplift"], 0.0)
        self.assertGreater(ips_v["position_bias_delta"], 0.05)

    def test_cli_degraded_handles_zero_conversion_empty_shard_and_conflicts(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli_main(["degraded"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "degraded")
        self.assertEqual(payload["conflict_arbitration"]["matched_rule_id"], "conflict_black")
        self.assertEqual(payload["conflict_arbitration"]["variant_id"], "control")
        self.assertFalse(payload["boundary_attribution"]["attributed"])
        self.assertEqual(
            payload["boundary_attribution"]["status_code"],
            "BOUNDARY_EXCLUDED_HALF_OPEN",
        )
        cold_v = payload["verdicts"]["coldstart_zero_conversion"]
        self.assertEqual(cold_v["cuped_status"], "ZERO_VARIANCE_FALLBACK")
        self.assertEqual(cold_v["srm_status"], "SRM_OK_ZERO_CONVERSION")
        self.assertEqual(cold_v["decision"], "HOLD_FOR_REVIEW")
        empty_v = payload["verdicts"]["empty_traffic_shard"]
        self.assertEqual(empty_v["decision"], "DEGRADED_EMPTY_STATE")
        self.assertEqual(empty_v["srm_status"], "EMPTY_TRAFFIC")

    def test_sqlite_wal_file_persistence_and_cross_module_breaker_propagation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = Path(tmpdir) / "state.sqlite3"
            store = ExperimentStore(db_file)
            self.assertEqual(store.journal_mode(), "wal")
            store.close()

            container = AppContainer(db_path=str(db_file))
            try:
                status, body = dispatch_request(
                    container,
                    "POST",
                    "/api/layers",
                    json.dumps(
                        {
                            "layer_id": "layer_wal_e2e",
                            "layer_name": "wal_e2e",
                            "domain_id": "dining_home",
                            "salt": "salt_wal_01",
                            "experiment_start_ts": 1735689600,
                            "variants": [
                                {"experiment_id": "exp_wal", "variant_id": "control", "weight": 0.5, "is_control": True},
                                {"experiment_id": "exp_wal", "variant_id": "treat_wal", "weight": 0.5},
                            ],
                        }
                    ).encode("utf-8"),
                )
                self.assertEqual(status, 200)
                self.assertEqual(body["layer"]["version"], 1)

                # Find a user assigned to treat_wal before trip
                treat_user = None
                for i in range(100):
                    uid = f"wal_diner_{i}"
                    st, res = dispatch_request(
                        container,
                        "POST",
                        "/api/assign",
                        json.dumps({"request_id": f"r_{i}", "user_id": uid, "layer_id": "layer_wal_e2e"}).encode("utf-8"),
                    )
                    self.assertEqual(st, 200)
                    if res["receipt"]["variant_id"] == "treat_wal":
                        treat_user = uid
                        break
                self.assertIsNotNone(treat_user)

                # Trip breaker via HTTP API
                st_trip, trip_body = dispatch_request(
                    container,
                    "POST",
                    "/api/breaker/transition",
                    json.dumps(
                        {
                            "layer_id": "layer_wal_e2e",
                            "target_state": "OPEN",
                            "expected_version": 1,
                            "reason_code": "E2E_TRIP",
                        }
                    ).encode("utf-8"),
                )
                self.assertEqual(st_trip, 200)
                self.assertEqual(trip_body["transition"]["new_state"], "OPEN")

                # Subsequent assignment for the same user MUST fall back to control immediately
                st_after, after_body = dispatch_request(
                    container,
                    "POST",
                    "/api/assign",
                    json.dumps(
                        {"request_id": "r_after", "user_id": treat_user, "layer_id": "layer_wal_e2e"}
                    ).encode("utf-8"),
                )
                self.assertEqual(st_after, 200)
                self.assertEqual(after_body["receipt"]["variant_id"], "control")
                self.assertTrue(after_body["receipt"]["forced_control_fallback"])
                self.assertGreater(after_body["cache_stats"]["invalidations"], 0)
            finally:
                container.close()

    def test_http_dispatch_healthz_routes_and_optimistic_lock_409(self) -> None:
        container = AppContainer(":memory:")
        try:
            st_h, health = dispatch_request(container, "GET", "/healthz")
            self.assertEqual(st_h, 200)
            self.assertEqual(health["status"], "ok")

            st_r, routes = dispatch_request(container, "GET", "/routes")
            self.assertEqual(st_r, 200)
            self.assertGreaterEqual(len(routes["routes"]), 10)

            layer_payload = {
                "layer_id": "layer_http_lock",
                "layer_name": "http_lock",
                "domain_id": "dining_home",
                "salt": "salt_http_1",
                "experiment_start_ts": 1735689600,
                "variants": [
                    {"experiment_id": "exp_hl", "variant_id": "control", "weight": 0.5, "is_control": True},
                    {"experiment_id": "exp_hl", "variant_id": "treat_hl", "weight": 0.5},
                ],
            }
            st1, _ = dispatch_request(
                container, "POST", "/api/layers", json.dumps(layer_payload).encode("utf-8")
            )
            self.assertEqual(st1, 200)

            # Updating with stale expected_version=0 must return HTTP 409 Conflict
            layer_payload["expected_version"] = 0
            st_conflict, err = dispatch_request(
                container, "POST", "/api/layers", json.dumps(layer_payload).encode("utf-8")
            )
            self.assertEqual(st_conflict, 409)
            self.assertEqual(err["code"], "OPTIMISTIC_LOCK_CONFLICT")
        finally:
            container.close()

    def test_http_full_pipeline_events_evaluate_verdict_and_list_verdicts(self) -> None:
        container = AppContainer(":memory:")
        try:
            start = 1735689600
            dispatch_request(
                container,
                "POST",
                "/api/layers",
                json.dumps(
                    {
                        "layer_id": "layer_api_pipe",
                        "layer_name": "api_pipe",
                        "domain_id": "dining_home",
                        "salt": "salt_api_pipe",
                        "experiment_start_ts": start,
                        "variants": [
                            {"experiment_id": "exp_ap", "variant_id": "control", "weight": 0.5, "is_control": True},
                            {"experiment_id": "exp_ap", "variant_id": "treat_ap", "weight": 0.5},
                        ],
                    }
                ).encode("utf-8"),
            )
            # Ingest imbalanced events (130 control vs 20 treatment) to trigger SRM trip
            events = [
                {
                    "event_id": f"ap_{i}",
                    "layer_id": "layer_api_pipe",
                    "experiment_id": "exp_ap",
                    "user_id": f"ap_u_{i}",
                    "variant_id": "control" if i < 130 else "treat_ap",
                    "event_ts": start + 600 + i,
                    "redeemed": (i % 3 == 0),
                    "gmv_cents": 1200.0 if (i % 3 == 0) else 0.0,
                    "slot_position": 1,
                    "propensity": 0.8,
                }
                for i in range(150)
            ]
            st_ev, ev_res = dispatch_request(
                container, "POST", "/api/events", json.dumps({"events": events}).encode("utf-8")
            )
            self.assertEqual(st_ev, 200)
            self.assertEqual(ev_res["ingested"], 150)

            st_eval, eval_res = dispatch_request(
                container,
                "POST",
                "/api/evaluate",
                json.dumps({"layer_id": "layer_api_pipe"}).encode("utf-8"),
            )
            self.assertEqual(st_eval, 200)
            self.assertTrue(eval_res["srm"]["srm_detected"])

            st_v, v_res = dispatch_request(
                container,
                "POST",
                "/api/verdict",
                json.dumps(
                    {"layer_id": "layer_api_pipe", "probe_user_ids": ["p1", "p2", "p3"]}
                ).encode("utf-8"),
            )
            self.assertEqual(st_v, 200)
            self.assertEqual(v_res["verdict"]["decision"], "CIRCUIT_TRIPPED_FALLBACK")
            self.assertEqual(v_res["verdict"]["breaker_state"], "OPEN")

            st_list, list_res = dispatch_request(
                container, "GET", "/api/verdicts?layer_id=layer_api_pipe"
            )
            self.assertEqual(st_list, 200)
            self.assertEqual(len(list_res["verdicts"]), 1)

            st_brk, brk_res = dispatch_request(container, "GET", "/api/breaker/layer_api_pipe")
            self.assertEqual(st_brk, 200)
            self.assertEqual(brk_res["breaker"]["state"], "OPEN")
        finally:
            container.close()

    def test_cli_stateful_assign_trip_and_verdict_roundtrip(self) -> None:
        sample_path = Path(__file__).resolve().parents[1] / "sample_data" / "baseline_ortho_exp.json"
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "cli_roundtrip.sqlite3")

            out1 = io.StringIO()
            with redirect_stdout(out1):
                c1 = cli_main(
                    [
                        "--db", db_path, "assign",
                        "--layer", "layer_rank_coupon",
                        "--user", "qa_auditor_01",
                        "--seed-scenario", str(sample_path),
                    ]
                )
            self.assertEqual(c1, 0)
            r1 = json.loads(out1.getvalue())
            self.assertEqual(r1["variant_id"], "treatment_rerank")
            self.assertEqual(r1["matched_rule_id"], "rule_qa_whitelist")

            out2 = io.StringIO()
            with redirect_stdout(out2):
                c2 = cli_main(
                    [
                        "--db", db_path, "trip-breaker",
                        "--layer", "layer_rank_coupon",
                        "--state", "OPEN",
                        "--expected-version", "1",
                    ]
                )
            self.assertEqual(c2, 0)
            r2 = json.loads(out2.getvalue())
            self.assertEqual(r2["new_state"], "OPEN")

            out3 = io.StringIO()
            with redirect_stdout(out3):
                c3 = cli_main(
                    [
                        "--db", db_path, "assign",
                        "--layer", "layer_rank_coupon",
                        "--user", "qa_auditor_01",
                    ]
                )
            self.assertEqual(c3, 0)
            r3 = json.loads(out3.getvalue())
            self.assertEqual(r3["variant_id"], "control")
            self.assertTrue(r3["forced_control_fallback"])


class TestArmGuardrailAndCannibalizationE2E(unittest.TestCase):
    """Verdict-entry acceptance for single-arm stops and cross-layer cannibalization."""

    def setUp(self) -> None:
        self.container = AppContainer(":memory:")
        self.sample = (
            Path(__file__).resolve().parents[1]
            / "sample_data"
            / "multi_arm_guardrail.json"
        )
        # Load the scenario through the CLI loader against the shared store.
        from coupon_ab_breaker.cli import _load_scenario_into_store
        from coupon_ab_breaker.core.exp_store import load_policy

        self.meta = _load_scenario_into_store(
            self.container.store, self.sample, load_policy()
        )

    def tearDown(self) -> None:
        self.container.close()

    def test_verdict_isolates_bad_arm_while_layer_breaker_stays_closed(self) -> None:
        status, body = dispatch_request(
            self.container,
            "POST",
            "/api/verdict",
            json.dumps(
                {
                    "layer_id": "layer_multi_recall",
                    "probe_user_ids": self.meta["probe_users"],
                }
            ).encode("utf-8"),
        )
        self.assertEqual(status, 200)
        verdict = body["verdict"]
        self.assertEqual(verdict["decision"], "ARM_STOP_ISOLATED_FALLBACK")
        self.assertEqual(verdict["stopped_arms"], ["recall_v3_bad"])
        self.assertEqual(verdict["breaker_state"], "CLOSED")
        self.assertTrue(verdict["reconciliation_ok"])
        self.assertEqual(verdict["reconciliation"]["arm_stop_violations"], 0)
        self.assertEqual(
            verdict["arm_guardrail"]["multiple_testing_method"], "HOLM_BONFERRONI"
        )

        # Probe receipts for users hashed onto the stopped arm must fall back to control.
        receipts = self.container.store.list_assignment_receipts("layer_multi_recall")
        stopped_probes = [r for r in receipts if r["arm_guard_state"] == "STOPPED"]
        self.assertTrue(stopped_probes)
        for receipt in stopped_probes:
            self.assertEqual(receipt["variant_id"], "control")
            self.assertTrue(receipt["forced_control_fallback"])

        # Healthy arm still routes normally.
        guard = ArmGuardrailService(self.container.store)
        self.assertNotIn("recall_v2", guard.stopped_variants("layer_multi_recall"))

    def test_arm_guardrail_http_endpoints_and_optimistic_reactivation(self) -> None:
        st_eval, eval_body = dispatch_request(
            self.container,
            "POST",
            "/api/arm-guardrail/evaluate",
            json.dumps({"layer_id": "layer_multi_recall"}).encode("utf-8"),
        )
        self.assertEqual(st_eval, 200)
        self.assertEqual(eval_body["report"]["stopped_variants"], ["recall_v3_bad"])

        st_get, get_body = dispatch_request(
            self.container, "GET", "/api/arm-guardrail/layer_multi_recall"
        )
        self.assertEqual(st_get, 200)
        self.assertEqual(get_body["stopped_variants"], ["recall_v3_bad"])
        bad_row = next(a for a in get_body["arms"] if a["variant_id"] == "recall_v3_bad")

        # Stale reactivation version -> 409; correct version -> ACTIVE.
        st_conflict, conflict = dispatch_request(
            self.container,
            "POST",
            "/api/arm-guardrail/reactivate",
            json.dumps(
                {
                    "layer_id": "layer_multi_recall",
                    "variant_id": "recall_v3_bad",
                    "expected_version": bad_row["version"] - 1,
                }
            ).encode("utf-8"),
        )
        self.assertEqual(st_conflict, 409)
        self.assertEqual(conflict["code"], "OPTIMISTIC_LOCK_CONFLICT")

        st_react, react = dispatch_request(
            self.container,
            "POST",
            "/api/arm-guardrail/reactivate",
            json.dumps(
                {
                    "layer_id": "layer_multi_recall",
                    "variant_id": "recall_v3_bad",
                    "expected_version": bad_row["version"],
                }
            ).encode("utf-8"),
        )
        self.assertEqual(st_react, 200)
        self.assertEqual(react["arm"]["state"], "ACTIVE")

    def test_cannibalization_endpoint_flags_same_domain_negative_impact(self) -> None:
        # Assign users on the upstream multi-arm layer to build exposure cohorts.
        topology = LayerTopologyService(self.container.store)
        hasher = OrthoHasherService(self.container.store, topology)
        arbiter = MutexArbiterService(self.container.store, hasher)
        start = self.meta["experiment_start_ts"]
        user_source: dict[str, str] = {}
        for i in range(300):
            uid = f"canni_diner_{i:04d}"
            receipt = arbiter.assign_traffic(
                TrafficContext(
                    request_id=f"canni_req_{i}",
                    user_id=uid,
                    layer_id="layer_multi_recall",
                    request_ts=start + 100,
                )
            )
            user_source[uid] = receipt.variant_id

        # Downstream events: control cohort redeems ~25%, exposed cohorts far less.
        events = []
        for idx, (uid, variant) in enumerate(sorted(user_source.items())):
            redeemed = idx % 4 == 0 if variant == "control" else idx % 25 == 0
            events.append(
                {
                    "event_id": f"ds_{idx}",
                    "layer_id": "layer_rank_downstream",
                    "experiment_id": "exp_rank_ds",
                    "user_id": uid,
                    "variant_id": "rank_v1" if variant != "control" else "control",
                    "event_ts": start + 600 + idx,
                    "impression_ts": start + 500 + idx,
                    "redeemed": redeemed,
                    "gmv_cents": 1000.0 if redeemed else 0.0,
                    "slot_position": 1,
                    "propensity": 0.8,
                }
            )
        self.container.store.append_redemption_events(events)

        st, body = dispatch_request(
            self.container,
            "POST",
            "/api/cannibalization/evaluate",
            json.dumps({"domain_id": "domain_dining_home"}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        report = body["cannibalization"]
        self.assertTrue(report["has_protection_alert"])
        flagged = [a for a in report["alerts"] if a["alert"]]
        self.assertTrue(
            any(a["source_variant_id"] == "recall_v3_bad" for a in flagged)
        )

        # The verdict for the downstream layer carries the protection alert marker.
        st_v, v_body = dispatch_request(
            self.container,
            "POST",
            "/api/verdict",
            json.dumps(
                {
                    "layer_id": "layer_rank_downstream",
                    "include_cannibalization": True,
                }
            ).encode("utf-8"),
        )
        self.assertEqual(st_v, 200)
        self.assertTrue(v_body["verdict"]["cannibalization_alert"])


if __name__ == "__main__":
    unittest.main()
