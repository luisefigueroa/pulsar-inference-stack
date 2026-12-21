"""Service verification against synthetic launch plans and the inventory classifier."""
import copy
import json
import os
import subprocess
from unittest import mock

from release_spec import serving
from scripts import container_runtime, service_state, service_verification as verify
from tests.test_serve_menu import build_root, root_environment
from tests.test_stop_default_order import Scenario


def observation(plan):
    spec = plan["spec"]
    ranks = [{"rank": index, "spec_id": plan["spec_id"], "running": True, "owned": True,
              "boot_witness": str(index) * 64, "files_verified": True,
              "image_digest": spec["recipe"]["image_digest"],
              "snapshot_manifest_id": spec["recipe"]["model"]["snapshot_manifest"]["manifest_id"]}
             for index in range(len(plan["ranks"]))]
    return {"schema_version": spec["schema_version"], "kind": "pulsar-serving-observation",
            "selected_spec_id": plan["selected_spec_id"], "spec_id": plan["spec_id"],
            "matches_selected_spec": plan["matches_selected_spec"], "effective_spec": spec,
            "served_name": plan["served_name"], "service_id": plan["service_id"],
            "api_url": "http://127.0.0.1:8000", "ranks": ranks}


def inventory(cluster):
    return cluster.inventory({**cluster.snapshot(), "service_records": service_state.recorded_bindings(cluster.store)})


class RecordedLaunch(Scenario):
    def setUp(self):
        super().setUp()
        c = self.cluster
        topology = c.root / "saved.json"
        topology.write_text(json.dumps(c.topology))
        self.enterContext(mock.patch.dict(os.environ, CLUSTER_TOPOLOGY_FILE=str(topology),
                                          PULSAR_MODEL_LIBRARY_DIR=str(c.store.root)))
        self.menu_root("menu")

    def menu_root(self, name):
        self.root = self.cluster.root / name
        self.root.mkdir()
        build_root(self.root, ())
        (self.root / "topology.json").write_text(json.dumps(self.cluster.topology))

    def check(self, plan, before, after, *, observed=None):
        conf = plan["selected_spec_id"]
        current = verify.identify(self.cluster.root, conf, before)
        verify.confirm_observation(current[0], {"schema_version": 1, "ok": True, "result": observed or observation(plan)})
        verify.same_launch(verify.identify(self.cluster.root, conf, after), current)
        return current[0]

    def run_check(self, plan, selected, live, *, fail="", rc=0):
        files = self.root / "fixtures"
        (self.root / "selected").write_text(json.dumps(selected))
        (files / "inventory.json").write_text(json.dumps(live))
        (files / "other.json").write_text(json.dumps({"schema_version": 1, "ok": True, "result": observation(plan)}))
        if fail:
            (files / f"{fail}.rc").write_text(str(rc))
        env = {**os.environ, **root_environment(self.root), "PULSAR_MODEL_LIBRARY_DIR": str(self.cluster.store.root)}
        return subprocess.run([self.root / "scripts/service-check.sh", "verify", plan["selected_spec_id"], "selected"],
                              env=env, cwd=self.root, capture_output=True, text=True, timeout=30)

    def commands(self):
        log = self.root / "pulsar.log"
        return log.read_text().splitlines() if log.exists() else []

    def assert_no_probe(self, plan, doc):
        result = self.run_check(plan, doc, doc)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("Verified the recipe", result.stdout)
        self.assertEqual(self.commands(), [])

    def test_uses_the_ordered_record_not_the_inventory_group_id(self):
        _, plan, _ = self.service(2, [2, 1])
        doc = inventory(self.cluster)
        doc["services"][0]["ranks"].reverse()
        self.assertNotEqual(doc["services"][0]["service_id"], plan["service_id"])
        self.assertEqual(self.check(plan, doc, doc), plan)
        result = self.run_check(plan, doc, doc)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Verified the recipe", result.stdout)
        self.assertEqual(self.commands(), ["inventory --json", f"observe --service-id {plan['service_id']} --json",
                                           "inventory --json"])

    def test_started_requires_a_current_launch_with_the_exact_plan_and_placement(self):
        spec, plan, _ = self.service(2, [2, 1])
        doc = inventory(self.cluster)
        ids = [r["container_id"] for r in sorted(doc["services"][0]["ranks"], key=lambda r: r["rank"])]
        verify.started(self.cluster.root, spec["spec_id"], plan["plan_id"], doc, ids)
        for wrong in ([], ids[:1], ids[::-1], [ids[0], "f" * 64]):
            with self.subTest(ids=wrong), self.assertRaisesRegex(verify.Unverified, "differs from this Start"):
                verify.started(self.cluster.root, spec["spec_id"], plan["plan_id"], doc, wrong)
        with self.assertRaisesRegex(verify.Unverified, "differs from this Start"):
            verify.started(self.cluster.root, spec["spec_id"], "e" * 64, doc, ids)
        with self.assertRaises(verify.Unverified):
            verify.started(self.cluster.root, "a" * 64, plan["plan_id"], doc, ids)
        self.assertEqual(self.commands(), [])

    def test_checks_the_effective_spec_and_refuses_the_unmodified_recipe(self):
        def override(spec, selected_id, facts, prepared):
            effective = serving.apply_overrides(spec, {"container": {"network_mode": "host"}})
            return container_runtime.build_plan(effective, selected_id, facts, prepared, selected_spec=spec)

        with mock.patch("support.service_cluster.build_plan", side_effect=override):
            spec, plan, _ = self.service(1, [1])
        doc = inventory(self.cluster)
        self.assertNotEqual(plan["spec_id"], spec["spec_id"])
        self.assertEqual(self.check(plan, doc, doc), plan)
        with self.assertRaises(verify.Unverified):
            self.check(plan, doc, doc, observed={**observation(plan), "effective_spec": spec})

    def test_a_history_file_without_an_active_record_does_not_authorize_a_guess(self):
        _, plan, _ = self.service(1, [1], record=False)
        self.cluster.store.put("service-plans", plan["plan_id"], plan)
        doc = inventory(self.cluster)
        with self.assertRaisesRegex(verify.Unverified, "No valid launch record"):
            self.check(plan, doc, doc)
        self.assert_no_probe(plan, doc)

    def test_a_conflicting_active_record_cannot_select_another_recipe(self):
        _, plan, _ = self.service(1, [1])
        doc = inventory(self.cluster)
        store = self.cluster.store
        row = store.get("services", plan["service_id"])
        store.put("services", plan["service_id"], dict(row, selected_spec_id="a" * 64))
        with self.assertRaisesRegex(verify.Unverified, "active service record conflicts"):
            self.check(plan, doc, doc)
        self.assert_no_probe(plan, doc)

    def test_incomplete_and_conflicting_inventory_refuse_verification_before_observation(self):
        _, plan, _ = self.service(2, [1, 2])
        for change in ("duplicate", "missing", "plan", "spec", "placement"):
            with self.subTest(change=change):
                doc = inventory(self.cluster)
                service = doc["services"][0]
                first, second = service["ranks"]
                if change == "duplicate":
                    doc["services"].append(service)
                elif change == "missing":
                    service["ranks"].pop()
                elif change == "plan":
                    first["labels"][container_runtime.PLAN_LABEL] = "b" * 64
                elif change == "spec":
                    service["spec_id"] = "d" * 64
                else:
                    first["node"], second["node"] = second["node"], first["node"]
                with self.assertRaises(ValueError):
                    self.check(plan, doc, doc)
                self.assert_no_probe(plan, doc)

    def test_inconsistent_inventory_cannot_select_the_recorded_service(self):
        _, plan, _ = self.service(2, [2, 1])
        for change in ("version", "worker", "count", "roles", "owner", "container", "duplicate"):
            with self.subTest(change=change):
                doc = inventory(self.cluster)
                service = doc["services"][0]
                first, second = service["ranks"]
                container = doc["nodes"][second["node"]]["containers"][0]
                if change == "version":
                    doc["schema_version"] = 2
                elif change == "worker":
                    doc["worker"]["status"] = "unreachable"
                elif change == "count":
                    service["expected_nodes"] = 1
                elif change == "roles":
                    service["observed_ranks"] = ["0"]
                elif change == "owner":
                    second["ownership"] = "unknown"
                elif change == "container":
                    container["service"] = False
                else:
                    container["id"] = second["container_id"] = first["container_id"]
                with self.assertRaises(verify.Unverified):
                    self.check(plan, doc, doc)
                self.assert_no_probe(plan, doc)

    def test_unknown_active_record_version_cannot_select_the_launch(self):
        _, plan, _ = self.service(2, [2, 1])
        doc = inventory(self.cluster)
        store = self.cluster.store
        row = store.get("services", plan["service_id"])
        store.put("services", plan["service_id"], dict(row, schema_version=2))
        with self.assertRaisesRegex(verify.Unverified, "active service record conflicts"):
            self.check(plan, doc, doc)
        self.assert_no_probe(plan, doc)

    def test_replacement_before_or_during_verification_invalidates_the_result(self):
        _, plan, _ = self.service(1, [1])
        before = inventory(self.cluster)
        after = copy.deepcopy(before)
        rank = after["services"][0]["ranks"][0]
        rank["container_id"] = "f" * 64
        after["nodes"][rank["node"]]["containers"][0]["id"] = rank["container_id"]
        with self.assertRaisesRegex(verify.Unverified, "service changed"):
            self.check(plan, before, after)
        result = self.run_check(plan, before, after)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("service changed", result.stdout)
        self.assertEqual(self.commands(), ["inventory --json"])

    def test_failed_or_interrupted_commands_cannot_verify_even_with_valid_output(self):
        _, plan, _ = self.service(1, [1])
        doc = inventory(self.cluster)
        commands = ["inventory --json", f"observe --service-id {plan['service_id']} --json", "inventory --json"]
        for index, phase in enumerate(("inventory.1", "other", "inventory.2")):
            for rc in (2, 130):
                with self.subTest(phase=phase, rc=rc):
                    self.menu_root(f"menu-{index}-{rc}")
                    result = self.run_check(plan, doc, doc, fail=phase, rc=rc)
                    self.assertEqual(result.returncode, 130 if rc == 130 else 1, result.stdout + result.stderr)
                    self.assertNotIn("Verified the recipe", result.stdout)
                    self.assertNotIn("boot_witness", result.stdout + result.stderr)
                    self.assertEqual(self.commands(), commands[:index + 1])

    def test_the_observation_and_its_envelope_need_integer_versions(self):
        _, plan, _ = self.service(2, [0, 1])
        for outer, inner in ((True, 2), (1.0, 2), (1, 2.0)):
            with self.subTest(outer=outer, inner=inner):
                result = dict(observation(plan), schema_version=inner)
                with self.assertRaises(verify.Unverified):
                    verify.confirm_observation(plan, {"schema_version": outer, "ok": True, "result": result})

    def test_no_success_if_the_observation_lacks_any_rank_or_its_files(self):
        _, plan, _ = self.service(2, [0, 1])
        doc = inventory(self.cluster)
        for field, value in (("rank", 0), ("spec_id", "b" * 64), ("snapshot_manifest_id", "b" * 64),
                             ("files_verified", False), ("image_digest", "other"), ("boot_witness", "0" * 64)):
            with self.subTest(field=field):
                result = observation(plan)
                result["ranks"][1][field] = value
                with self.assertRaises(verify.Unverified):
                    self.check(plan, doc, doc, observed=result)
        result = observation(plan)
        result["ranks"].pop()
        with self.assertRaises(verify.Unverified):
            self.check(plan, doc, doc, observed=result)

    def test_all_named_file_sets_must_verify_on_each_rank(self):
        _, plan, _ = self.service(2, [0, 1])
        spec = plan["spec"]
        spec["schema_version"] = 3
        spec["recipe"]["required_snapshots"] = {"draft": {"snapshot_manifest": {"manifest_id": "c" * 64}}}
        result = observation(plan)
        for rank in result["ranks"]:
            rank["snapshots"] = {"target": {"files_verified": True,
                                           "snapshot_manifest_id": rank.pop("snapshot_manifest_id")},
                                 "draft": {"files_verified": True, "snapshot_manifest_id": "c" * 64}}
        verify.confirm(plan, result)
        result["ranks"][1]["snapshots"]["draft"]["files_verified"] = False
        with self.assertRaises(verify.Unverified):
            verify.confirm(plan, result)
