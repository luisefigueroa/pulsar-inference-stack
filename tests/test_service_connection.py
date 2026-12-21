"""Health and connection instructions must refer to the same active launch."""
import copy
import json
import os
from unittest import mock

from scripts import connect_card, service_connection as access, service_state
from tests.test_service_verification import Scenario, inventory
from support.service_cluster import replanned


class Connection(Scenario):
    def setUp(self):
        super().setUp()
        c = self.cluster
        topology = c.root / "membership.json"
        topology.write_text(json.dumps(c.topology))
        self.enterContext(mock.patch.dict(os.environ, CLUSTER_TOPOLOGY_FILE=str(topology),
                                          PULSAR_MODEL_LIBRARY_DIR=str(c.store.root)))
        self.health = self.enterContext(mock.patch.object(access.service_status, "health", return_value=True))

    def test_health_checks_only_the_api_and_rechecks_its_identity(self):
        spec, plan, _ = self.service(2, [2, 1])
        c = self.cluster
        doc = inventory(c)
        selected = access.connection(c.root, spec["spec_id"], doc)
        result = access.check_health(c.root, spec["spec_id"], selected, doc)
        self.assertEqual(result, {"endpoint": selected, "healthy": True})
        self.health.assert_called_once_with(f"http://{plan['ranks'][0]['control_ip']}:8000", authenticate=False)
        self.assertEqual(access.current(c.root, spec["spec_id"], result["endpoint"], doc), selected)

    def test_flare_port_change_keeps_the_recorded_address_and_public_health(self):
        from scripts.container_runtime import PREFIX
        from tests.test_service_indexes import flare_launch

        c = self.cluster
        plan = flare_launch(c, api_port=8123)
        conf = plan["selected_spec_id"]
        service_state.save(c.store, plan)
        containers = c.run(plan)
        doc = inventory(c)
        selected = access.connection(c.root, conf, doc)
        url = "http://" + c.nodes[0]["control"]["ip"] + ":8123"
        self.assertEqual(selected["api_url"], url)
        self.assertEqual(selected["container_ids"], [row["id"] for row in containers])
        self.assertEqual(selected["plan_id"], plan["plan_id"])
        self.assertEqual(selected["engine"], "flare")
        self.assertTrue(access.check_health(c.root, conf, selected, doc)["healthy"])
        self.health.assert_called_once_with(url, authenticate=False)
        lines = "\n".join(connect_card.card(selected))
        self.assertIn(url + "/v1/completions", lines)
        self.assertIn("FLARE_API_KEY", lines)
        self.assertNotIn("VLLM_API_KEY", lines)
        for auth in (False, None):
            self.assertEqual(connect_card.card(dict(selected, api_auth=auth)), [])

        # The service summary still claims ownership. Recheck the actual labels.
        for key, value in (("engine", "other"), ("world-size", "1")):
            changed = copy.deepcopy(doc)
            changed["services"][0]["ranks"][0]["labels"][PREFIX + key] = value
            with self.subTest(key=key), self.assertRaises(access.Unverified):
                access.check_health(c.root, conf, selected, changed)
        self.health.assert_called_once()

    def test_an_unrelated_unmanaged_group_needs_no_catalog_id(self):
        spec, _, _ = self.service(1, [0])
        c = self.cluster
        doc = inventory(c)
        doc["services"].insert(0, dict(service_id="detached", state="running", ranks=[], ownership="unknown"))
        self.assertEqual(access.connection(c.root, spec["spec_id"], doc)["api_url"], "http://127.0.0.1:8000")

    def test_key_requirement_comes_from_the_launch_and_only_the_variable_name_is_shown(self):
        c = self.cluster
        spec, manifest = c.spec(1)
        plan = replanned(c.plan(spec, manifest, [0], record=False), api_auth=True)
        service_state.save(c.store, plan)
        c.run(plan)
        doc = inventory(c)
        selected = access.connection(c.root, spec["spec_id"], doc)
        self.health.return_value = False
        result = access.check_health(c.root, spec["spec_id"], selected, doc)
        self.health.assert_called_once_with("http://127.0.0.1:8000", authenticate=True)
        self.assertIs(result["healthy"], False)
        with mock.patch.dict(os.environ, VLLM_API_KEY="example-value"):
            rendered = "\n".join(connect_card.card(selected))
        self.assertNotIn("example-value", rendered)
        self.assertIn("VLLM_API_KEY", rendered)
        self.assertIn("only on the API node", rendered)

    def test_missing_or_changed_api_information_stops_before_the_health_request(self):
        spec, _, _ = self.service(1, [1])
        c = self.cluster
        doc = inventory(c)
        selected = access.connection(c.root, spec["spec_id"], doc)
        for change in ("missing", "port", "host", "local"):
            with self.subTest(change=change), self.assertRaises(access.Unverified):
                fresh = copy.deepcopy(doc)
                rank = fresh["services"][0]["ranks"][0]
                if change == "host":
                    fresh["nodes"][rank["node"]]["control_ip"] = "192.0.2.199"
                elif change == "local":
                    fresh["nodes"][rank["node"]]["local"] = True
                else:
                    rank["observed_api_port"] = None if change == "missing" else 8001
                access.check_health(c.root, spec["spec_id"], selected, fresh)
        self.health.assert_not_called()

    def test_replacement_during_a_successful_probe_cannot_inherit_its_health(self):
        spec, _, _ = self.service(1, [0])
        c = self.cluster
        doc = inventory(c)
        selected = access.connection(c.root, spec["spec_id"], doc)
        fresh = copy.deepcopy(doc)
        rank = fresh["services"][0]["ranks"][0]
        rank["container_id"] = "a" * 64
        fresh["nodes"][rank["node"]]["containers"][0]["id"] = rank["container_id"]
        result = access.check_health(c.root, spec["spec_id"], selected, doc)
        with self.assertRaisesRegex(access.Unverified, "service changed"):
            access.current(c.root, spec["spec_id"], result["endpoint"], fresh)
        self.health.assert_called_once()
