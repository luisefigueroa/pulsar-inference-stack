"""Review recovery against actual launch records, using a synthetic cluster only."""
import json
import os
from unittest import mock

from release_spec import serving
from scripts import container_runtime, serve_recovery as recovery
from tests.test_service_verification import inventory
from tests.test_stop_default_order import Scenario


class PreviousService(Scenario):
    def setUp(self):
        super().setUp()
        c = self.cluster
        path = c.root / "saved.json"
        path.write_text(json.dumps(c.topology))
        self.enterContext(mock.patch.dict(os.environ, CLUSTER_TOPOLOGY_FILE=str(path),
                                          PULSAR_MODEL_LIBRARY_DIR=str(c.store.root)))
        self.empty = inventory(c)
        self.nodes = [node["node_id"] for node in c.topology["nodes"]]
        self.membership = {"id": c.topology["topology_id"],
                           "members": [[n["node_id"], n["hostname"]] for n in c.topology["nodes"]]}

    def test_pre_stop_check_accepts_only_the_selected_dry_run_or_an_expected_conflict(self):
        from tests.test_serve_plan import envelope, start_blocked
        spec = "a" * 64
        placement = ["--placement-nodes", "worker,api"]
        command = ["./pulsar", "start", spec, *placement]
        from scripts.start_checks import CHECK_IDS
        nodes = self.nodes[2:0:-1]
        plan = {"spec_id": spec, "membership": self.membership, "serving": nodes,
                "port_conflicts": start_blocked("port_in_use")["error"]["details"],
                "steps": [{"kind": "stop", "facts": {"conf": "c" * 64}}, {"kind": "start", "command": command}]}
        service = container_runtime.service_identifier(spec, self.membership["id"], nodes)
        other = container_runtime.service_identifier(spec, self.membership["id"], nodes[::-1])
        checks = [{"id": name, "outcome": "pass"} for name in CHECK_IDS]
        launch = dict(selected_spec_id=spec, spec_id=spec, lifecycle_action="dry-run", matches_selected_spec=True,
                      checks=checks, service_id=service, effective_spec={"recipe": {"geometry": {"nodes": 2}}})
        self.assertEqual(recovery.reviewed_start(plan, placement), command[2:])
        for rc, result, allowed in (
                (0, envelope(launch), True), (0, envelope(dict(launch, selected_spec_id="b" * 64)), False),
                (0, envelope(dict(launch, lifecycle_action="start")), False),
                (0, dict(envelope(launch), error=start_blocked("image_missing")["error"]), False),
                (1, dict(start_blocked("memory_insufficient"), result=launch), False),
                (0, envelope(dict(launch, service_id=other)), False),
                (0, envelope(dict(launch, matches_selected_spec=False)), False),
                (0, envelope(dict(launch, checks=checks[:-1])), False),
                (0, envelope(dict(launch, checks=checks + [{"id": "image", "outcome": "fail"}])), False),
                (0, envelope(dict(launch, effective_spec={"recipe": {"geometry": {"nodes": 3}}})), False),
                (1, envelope(launch), False), (1, start_blocked("port_in_use", "memory_insufficient"), True),
                (1, start_blocked("service_exists"), False), (1, start_blocked("image_missing"), False),
                (1, start_blocked("model_files_not_ready"), False), (1, start_blocked(), False),
                (1, {"ok": True}, False), (3, start_blocked("port_in_use"), False)):
            with self.subTest(rc=rc, result=result):
                if allowed:
                    self.assertEqual(recovery.before_stop(plan, placement, result, rc), "ready")
                else:
                    with self.assertRaises(ValueError):
                        recovery.before_stop(plan, placement, result, rc)
        for version in (True, 1.0):
            with self.assertRaises(ValueError):
                recovery.before_stop(plan, placement, dict(envelope(launch), schema_version=version), 0)
        plan["steps"][0]["facts"]["conf"] = spec
        clear = {"id": "port", "outcome": "pass"}
        busy = {"id": "port", "outcome": "fail"}
        for records, reported in (((), []), ((), [busy]), ((), [dict(clear, outcome="not_run")]),
                                  (("port_in_use",), []), (("port_in_use",), [clear])):
            with self.subTest(records=records, reported=reported), self.assertRaisesRegex(ValueError, "ports"):
                recovery.before_stop(plan, placement, start_blocked("service_exists", *records, checks=reported), 1)
        checked = start_blocked("service_exists", checks=[clear])
        self.assertEqual(recovery.before_stop(plan, placement, checked, 1), "weights")
        held = start_blocked("service_exists", "port_in_use", checks=[busy])
        self.assertEqual(recovery.before_stop(plan, placement, held, 1), "weights")
        with self.assertRaisesRegex(ValueError, "port conflict changed"):
            recovery.before_stop(dict(plan, port_conflicts=[]), placement, held, 1)
        with self.assertRaisesRegex(ValueError, "port conflict changed"):
            recovery.before_stop(dict(plan, port_conflicts=[]), placement, start_blocked("port_in_use"), 1)
        self.assertEqual(recovery.before_stop(dict(plan, restart=True, port_conflicts=[]), placement,
                                              start_blocked("service_exists", "port_in_use"), 1), "weights")
        with self.assertRaisesRegex(ValueError, "Start has changed"):
            recovery.before_stop(plan, placement[:-1] + ["api,worker"], envelope(launch), 0)

    def previous(self, *, record=True):
        spec, _, _ = self.service(2, [2, 1], record=record)
        old, requested = spec["spec_id"], "d" * 64
        plan = {"spec_id": requested, "model_id": "org/new", "membership": self.membership,
                "serving": [self.nodes[1]], "stopped": [{"conf": old, "name": "org/previous",
                "restart": ["./pulsar", "start", old, "--placement-nodes", ",".join(self.nodes[2:0:-1])]}]}
        recovery.previous_launches(self.cluster.root, plan, inventory(self.cluster))
        catalog = [{"spec_id": conf, "geometry": {"nodes": count}, "historical": False, "start_supported": True}
                   for conf, count in ((old, 2), (requested, 1))]
        return plan, catalog

    def test_only_the_confirmed_launch_can_be_restored_on_its_previous_ordered_pair(self):
        plan, catalog = self.previous()
        self.assertEqual(plan["stopped"][0]["previous_nodes"], [self.nodes[2], self.nodes[1]])
        result = recovery.inspection(plan, self.empty, catalog)
        self.assertEqual(result["eligible"], ["memory", "restart:0"])
        self.assertIn("Requested", result["lines"][0])
        self.assertIn("Previous", result["lines"][1])
        self.assertTrue(all("no containers found" in line for line in result["lines"]))
        for updated in (catalog[1:], [dict(catalog[0], start_supported=False)], [dict(catalog[0], historical=True)]):
            self.assertNotIn("restart:0", recovery.inspection(plan, self.empty, updated)["eligible"])
        running = recovery.inspection(plan, inventory(self.cluster), catalog)
        self.assertEqual(running["eligible"], [])
        self.assertIn("running", running["lines"][1])

    def test_recipes_of_the_same_model_have_distinct_recovery_choices_on_the_same_machines(self):
        from scripts import serve_plan

        def another_port(spec, selected, facts, prepared):
            return container_runtime.build_plan(spec, selected, dict(facts, port=8070, master_port=29517), prepared)

        plan, catalog = self.previous()
        first = plan["stopped"][0]
        first["hosts"] = [dict(self.membership["members"])[node] for node in first["previous_nodes"]]
        with mock.patch("support.service_cluster.build_plan", side_effect=another_port):
            other, _, _ = self.service(2, [2, 1], variant=1)
        second = other["spec_id"]
        plan["stopped"].append(dict(first, conf=second, previous_nodes=None,
                                    restart=["./pulsar", "start", second, "--placement-nodes", ",".join(first["hosts"])]))
        catalog.append(dict(catalog[0], spec_id=second))
        plan.update(review=True, steps=[{"kind": "start", "sentence": "Start the service."}])
        recovery.previous_launches(self.cluster.root, plan, inventory(self.cluster))
        report = recovery.inspection(plan, self.empty, catalog)
        self.assertIn("restart:0", report["eligible"])
        self.assertIn("restart:1", report["eligible"])
        for columns in (32, 80):
            text, options = serve_plan.outcome(plan, done=0, failed=0, rc=1, stopped_ran=True,
                                               recovery=report, width=columns)
            labels = dict(options)
            for index, item in enumerate(plan["stopped"]):
                prefix = item["conf"][:12]
                self.assertIn(prefix, "".join(text.split()))
                self.assertIn(prefix, labels[f"restart:{index}"])
            self.assertNotEqual(labels["restart:0"], labels["restart:1"])
            self.assertEqual(options[-1], ("back", "Back"))

    def test_an_unrelated_unmanaged_container_does_not_prevent_restoration(self):
        plan, catalog = self.previous()
        self.empty["nodes"]["worker"]["containers"].append({"managed": False, "id": "9" * 64})
        self.assertIn("restart:0", recovery.inspection(plan, self.empty, catalog)["eligible"])

    def test_seeing_the_requested_service_on_another_machine_blocks_restoration(self):
        plan, catalog = self.previous()
        active = inventory(self.cluster)
        plan["spec_id"] = active["services"][0]["conf"]
        plan["stopped"][0].update(conf="f" * 64, previous_nodes=[self.nodes[0]])
        catalog = [dict(catalog[1], spec_id="f" * 64)]
        self.assertEqual(recovery.inspection(plan, active, catalog)["eligible"], [])

    def test_no_active_launch_means_no_previous_start(self):
        plan, catalog = self.previous(record=False)
        self.assertNotIn("restart:0", recovery.inspection(plan, self.empty, catalog)["eligible"])

    def test_a_modified_launch_cannot_be_replaced_by_its_catalog_recipe(self):
        def override(spec, selected_id, facts, prepared):
            env = [*spec["recipe"]["container_env"], "FIXTURE_VARIANT=1"]
            effective = serving.apply_overrides(spec, {"container_env": env})
            self.assertNotEqual(effective["spec_id"], selected_id)
            return container_runtime.build_plan(effective, selected_id, facts, prepared, selected_spec=spec)

        with mock.patch("support.service_cluster.build_plan", side_effect=override):
            plan, catalog = self.previous()
        self.assertNotIn("restart:0", recovery.inspection(plan, self.empty, catalog)["eligible"])

    def test_invalid_inventory_format_or_missing_ownership_cannot_confirm_absence(self):
        plan, rows = self.previous()
        catalog = {"schema_version": 1, "kind": "pulsar-model-catalog", "entries": rows}
        unclassified = inventory(self.cluster)
        unclassified["services"].clear()
        for node in unclassified["nodes"].values():
            for container in node["containers"]:
                del container["managed"]
        duplicate = inventory(self.cluster)
        for node in duplicate["nodes"].values():
            node["containers"] *= 2
        for current in (dict(self.empty, schema_version=True), dict(self.empty, schema_version=1.0),
                        unclassified, duplicate):
            with self.subTest(current=current):
                self.assertEqual(recovery.refresh(plan, current, catalog), recovery.unavailable(plan))

    def test_recovery_requires_a_supported_catalog_and_an_explicit_start_capability(self):
        plan, rows = self.previous()
        catalog = {"schema_version": 1, "kind": "pulsar-model-catalog", "entries": rows}
        self.assertEqual(recovery.refresh(plan, self.empty, catalog)["eligible"], ["memory", "restart:0"])
        for changed in (dict(catalog, schema_version=True), dict(catalog, schema_version=2),
                        dict(catalog, kind="other"), dict(catalog, entries=[*rows, None])):
            result = recovery.refresh(plan, self.empty, changed)
            self.assertEqual(result["eligible"], [])
            self.assertTrue(all("no containers found" in line for line in result["lines"]))
        unsupported = dict(rows[0])
        del unsupported["start_supported"]
        malformed = dict(rows[1], geometry={"nodes": True})
        for previous in (unsupported, dict(rows[0], start_supported=0), dict(rows[0], historical=None)):
            self.assertEqual(recovery.inspection(plan, self.empty, [previous, malformed])["eligible"], [])

    def test_missing_catalog_keeps_the_inspection_but_withholds_any_retry(self):
        plan, _ = self.previous()
        for catalog in (None, {}, {"entries": "partial"}):
            with self.subTest(catalog=catalog):
                result = recovery.refresh(plan, self.empty, catalog)
                self.assertEqual(result["eligible"], [])
                self.assertTrue(all("no containers found" in line for line in result["lines"]))

    def test_incomplete_or_conflicting_observations_mean_unknown_for_both_services(self):
        plan, catalog = self.previous()
        for key in ("unreachable", "missing", "unclassified", "changed"):
            doc = inventory(self.cluster)
            if key == "changed":
                doc["topology_id"] = "a" * 64
            elif key == "unclassified":
                doc["services"].clear()
            elif key == "missing":
                doc["nodes"].pop("head")
            else:
                doc["nodes"]["head"]["probe_status"] = key
            with self.subTest(key=key):
                result = recovery.refresh(plan, doc, {"entries": catalog})
                self.assertEqual(result["eligible"], [])
                self.assertEqual(len(result["lines"]), 2)
                self.assertTrue(all("unknown" in line for line in result["lines"]))
