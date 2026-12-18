"""Serving requirements in saved catalog rows and plans. Synthetic files and nodes only."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.test_flare_plan import inputs
from tests.test_ring_saved_readers import KEYS, inventory
from tests.test_services_menu import service
from tests.test_serve_plan import envelope, image_plan, prepare_plan
from tests.support import ring_recipe
from tests.support.topology_fixture import Fixture, ring_probes, shuffled
from model_library import catalog, catalog_menu
from model_library.node_names import NodeNames
from model_library.state import Store
from release_spec import flare, serving
from release_spec.serving_requirements import serving_requirements
from scripts import integration_contract, models_page, release_consumer, services_page, serve_plan as serve


class Requirements(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.spec = flare.freeze(*inputs())
        self.store = Store(self.root / "state")
        self.row = catalog.project(self.spec, self.store, catalog_spec_ids={self.spec["spec_id"]})
        self.req = self.row["serving_requirements"]

    def fixture(self, *, probes=None, enrolled=True):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        f = Fixture(root, probes=probes or shuffled(ring_probes(4)), enrolled=enrolled)
        self.addCleanup(lambda: self.assertEqual(f.calls(), []))
        return f

    def running(self, fixture, keys=KEYS):
        doc = inventory(fixture, [service(self.spec["spec_id"], keys=keys)])
        doc["topology_id"] = fixture.topology["topology_id"]
        return doc

    def test_list_and_show_have_the_same_public_requirements_and_no_observations(self):
        f = self.fixture()
        (self.root / "releases").mkdir()
        path = self.root / "releases" / (self.spec["spec_id"] + ".json")
        raw = json.dumps(self.spec)
        path.write_text(raw)
        contract = integration_contract.contract()
        self.assertEqual(contract["catalog"]["serving_requirements_schema_version"], self.req["schema_version"])
        self.assertFalse(contract["serving_engines"]["flare"]["catalog_supported"])
        self.assertEqual(self.req["snapshot_access"], contract["serving_engines"]["flare"]["snapshot_access"])
        for command in (["list"], ["show", self.spec["spec_id"]]):
            args = ["models", *command, "--repo-root", str(self.root), "--state-root", str(self.store.root)]
            result = f.run(*args, "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            self.assertEqual(data["schema_version"], 1)
            self.assertEqual(data["entries"], [self.row])
            self.assertNotIn(str(self.root), result.stdout)
            self.assertNotIn(f.topology["nodes"][0]["node_id"], result.stdout)
            human = f.run(*args)
            self.assertEqual(human.returncode, 0, human.stderr)
            text = " ".join(human.stdout.split())
            self.assertIn("Flare", text)
            self.assertIn("saved ring", text)
            self.assertIn("private API key", text)
            if command[0] == "show":
                self.assertIn("10001", text)
                self.assertIn("not recorded", text)
        lines, _ = catalog_menu.header(self.row, {}, None, 64)
        self.assertIn("saved ring", " ".join(" ".join(lines).split()))
        other = catalog.project(ring_recipe.recipe(), self.store)
        other["model_id"] = self.row["model_id"]
        facts = catalog_menu.distinguishing_facts([self.row, other])
        self.assertEqual(facts[self.row["spec_id"]].words(), "Flare")
        self.assertEqual(facts[other["spec_id"]].words(), "vLLM")
        self.assertEqual(path.read_text(), raw)

    def test_flare_defaults_are_declared_once_without_inventing_package_settings(self):
        self.assertEqual(self.req["engine"], "flare")
        self.assertEqual(self.req["authentication"], "required_rank_zero")
        self.assertEqual(self.req["mutable_controls"], [])
        self.assertEqual(self.req["snapshot_access"]["uid"], 10001)
        self.assertEqual(self.req["placement"], dict(nodes=4, cabling="loop", rails_per_link=2,
                                                    saved_order_required=True))
        engine = self.spec["recipe"]["engine"]
        defaults = self.req["defaults"]
        self.assertEqual(defaults["concurrency"]["value"], engine["max_concurrency"])
        self.assertEqual(self.req["constraints"]["max_concurrency"], engine["core"]["max_concurrency"])
        self.assertEqual(defaults["cache_limit"]["value"], "memory")
        self.assertEqual(defaults["served_name"]["value"], engine["core"]["model_id"])
        for key in ("tool_parser", "reasoning_parser", "auto_tool_choice", "context_tokens"):
            self.assertEqual(defaults[key]["status"], "unknown")
        self.assertIn("memory_warning_override", self.req["constraints"]["unsupported"])
        overlay = release_consumer.overlay_for_spec(release_consumer.default_overlay(), self.spec)
        values = release_consumer.spec_shell_values(self.spec, overlay, "example/image")
        self.assertEqual((values["SERVING_ENGINE"], values["TOPOLOGY_CLASS"], values["MIN_RAILS_PER_PAIR"]),
                         ("flare", "roce-ring", "2"))
        self.assertEqual(values["SERVED_NAME"], defaults["served_name"]["value"])
        self.assertEqual(int(values["PORT"]), defaults["port"]["value"])
        self.assertEqual(int(values["FLARE_RENDEZVOUS_PORT"]), self.req["constraints"]["rendezvous_port"])
        self.assertEqual(values["ENGINE_ARGS"], [])

    def test_all_catalog_defaults_match_vllm_loader_without_rewriting_recipes(self):
        for path in sorted((ROOT / "releases").glob("*.json")):
            spec = serving.load_spec(path, historical=True)
            if spec.get("recipe", {}).get("engine") or spec["schema_version"] == 1:
                continue
            with self.subTest(name=path.stem):
                original = copy.deepcopy(spec)
                row = catalog.project(spec, self.store)
                req = row["serving_requirements"]
                self.assertEqual(req["engine"], "vllm")
                entry = release_consumer.overlay_for_spec(release_consumer.default_overlay(), spec)
                env = release_consumer.spec_shell_values(spec, entry, "example/image")
                self.assertEqual(serve.ring_pattern(row), env["TOPOLOGY_CLASS"] == "roce-ring")
                self.assertEqual(req["placement"]["rails_per_link"], int(env["MIN_RAILS_PER_PAIR"]))
                self.assertEqual(req["defaults"]["served_name"]["value"], entry["served_name"])
                self.assertEqual(spec, original)

    def test_vllm_explicit_settings_omissions_and_legacy_rows(self):
        spec = ring_recipe.recipe(4)
        args = spec["recipe"]["engine_args"]
        self.assertEqual(args[-2:], ["--max-model-len", "1024"])
        args[-2:] = ["--max_model_len=1024"]
        args.extend(["--max-num-seqs", "4", "--kv-cache-memory-bytes", "512",
                     "--no-enable-prefix-caching", "--speculative_config.method", "example"])
        spec["spec_id"] = serving.spec_id(spec["recipe"])
        req = serving_requirements(serving.verify_spec(spec))
        defaults = req["defaults"]
        self.assertEqual(defaults["context_tokens"]["value"], "1024")
        self.assertEqual(defaults["concurrency"]["value"], "4")
        self.assertEqual(defaults["cache_bytes_per_gpu"]["value"], "512")
        self.assertFalse(defaults["prefix_caching"]["value"])
        self.assertTrue(defaults["speculative_configured"]["value"])
        self.assertEqual(defaults["auto_tool_choice"]["status"], "unknown")
        args.extend(["--max-model-len", "4096"])
        spec["spec_id"] = serving.spec_id(spec["recipe"])
        repeated = serving_requirements(serving.verify_spec(spec))["defaults"]
        self.assertEqual(repeated["context_tokens"], {"status": "unknown", "reason": "ambiguous_arguments"})
        self.assertTrue(serve.ring_pattern({"geometry": {"nodes": 4}, "container_env": ["NCCL_ALGO=ring"]}))
        self.assertFalse(serve.ring_pattern({"geometry": {"nodes": 4}, "container_env": []}))
        with patch("scripts.cluster_status.api_key_source", return_value=("unreadable", "dotenv")):
            self.assertIn("unknown", serve.key_sentence(serve._api_key(self.root)))

    def test_incomplete_or_ambiguous_arguments_make_no_claim(self):
        for args, key in ((["--enable-prefix-caching", "false"], "prefix_caching"),
                          (["--speculative-config"], "speculative_configured"),
                          (["--speculative_config.method="], "speculative_configured")):
            spec = ring_recipe.recipe()
            spec["recipe"]["engine_args"].extend(args)
            spec["spec_id"] = serving.spec_id(spec["recipe"])
            defaults = serving_requirements(serving.verify_spec(spec))["defaults"]
            self.assertEqual(defaults[key], {"status": "unknown", "reason": "ambiguous_arguments"})

    def test_valid_saved_order_across_readiness_prepare_serve_and_restart(self):
        f = self.fixture()
        names = NodeNames.from_path(f.path)
        doc = self.running(f)
        spec = self.spec["spec_id"]
        self.assertTrue(serve.ring_pattern(self.row))
        self.assertEqual(serve.serving_nodes(self.row, names.order, names.order[0]), [])
        self.assertIsNone(services_page.Page(doc, [self.row], names=names, topology=f.topology).restart_blocker(spec))
        for mode in ("restart", "ready_only", "serve"):
            current = copy.deepcopy(doc)
            if mode != "restart":
                current["services"] = []
            plan = serve.compose(self.row, [self.row], names=names, inventory=current, api_key="wrong source",
                                 ready_only=mode == "ready_only", restart=mode == "restart")
            self.assertFalse(plan["blocked"])
            self.assertEqual(plan["serving"], names.order)
            self.assertEqual([step["kind"] for step in plan["steps"]],
                             {"restart": ["stop", "start"], "ready_only": ["prepare"],
                              "serve": ["prepare", "start"]}[mode])
            self.assertNotIn("wrong source", json.dumps(plan))
            for view in (serve.render, serve.decision):
                text = " ".join(view(plan, width=48).split())
                self.assertIn("10001", text)
                self.assertNotIn("without a key", text)
                if mode != "ready_only":
                    self.assertIn("private API key", text)
            self.assertNotIn("--grant-flare-access", json.dumps(plan["steps"]))
        row = dict(self.row, local_state="ready", home={"node_id": names.order[0]}, checked_at="saved")
        cluster = models_page.Cluster([row], {}, None, names=names, topology_id=doc["topology_id"])
        self.assertIn("site checks still required", cluster.saved_readiness(spec))
        self.assertIn("site checks still required", " ".join(serve.list_lines(
            [row], width=120, inventory=None, archive_location="disabled", order=names.order,
            repo=self.root, ring=True, host=names, topology_id=doc["topology_id"])))

    def test_newer_scan_overrides_saved_file_readiness(self):
        f = self.fixture()
        names = NodeNames.from_path(f.path)
        home = names.order[0]
        row = dict(self.row, local_state="ready", home={"node_id": home}, checked_at="saved")
        for state, expected in (("missing", "files not found"), ("unknown", "files could not be checked"),
                                ("present", "files ready")):
            location = {"node_id": home, "registered_home": True, "state": state}
            files = {"snapshots": [{"snapshot_manifest_id": row["snapshot_manifest_id"], "locations": [location]}]}
            cluster = models_page.Cluster([row], files, None, names=names, topology_id=f.topology["topology_id"])
            self.assertTrue(cluster.readiness(row["spec_id"]).startswith(expected))

    def test_wrong_membership_rails_or_trust_blocks_previews_and_restart(self):
        for f in (self.fixture(enrolled=False), self.fixture(probes=ring_probes(4, single_link_cables=(0,))),
                  self.fixture(probes=ring_probes(5)), self.fixture(probes=ring_probes(3))):
            names = NodeNames.from_path(f.path)
            self.assertEqual(serve.preview_requests(self.row, [self.row], names=names, node=None, sources=[],
                                                    files_scanned=False, source=None), [])
            plan = serve.compose(self.row, [self.row], names=names, inventory=None)
            self.assertTrue(plan["blocked"])
            self.assertFalse(plan["steps"])
            if len(names.order) == 4:
                page = services_page.Page(self.running(f), [self.row], names=names, topology=f.topology)
                self.assertIn("verified", page.restart_blocker(self.spec["spec_id"]))
                self.assertTrue(page.can_stop(self.spec["spec_id"]))

    def test_rotated_reversed_and_unconfirmed_ranks_cannot_restart(self):
        f = self.fixture()
        names = NodeNames.from_path(f.path)
        for keys in (KEYS[1:] + KEYS[:1], KEYS[::-1], KEYS):
            doc = self.running(f, keys)
            if keys == KEYS:
                doc["nodes"]["worker"]["confirmed"] = False
            page = services_page.Page(doc, [self.row], names=names, topology=f.topology)
            self.assertTrue(page.restart_blocker(self.spec["spec_id"]))
            node = ",".join(doc["nodes"][key]["node_id"] for key in keys)
            plan = serve.compose(self.row, [self.row], names=names, node=node, inventory=doc, restart=True)
            self.assertTrue(plan["blocked"])
            self.assertEqual(plan["steps"], [])

        for rank in ("0", "4", None):
            doc = self.running(f)
            doc["services"][0]["ranks"][1]["rank"] = rank
            page = services_page.Page(doc, [self.row], names=names, topology=f.topology)
            self.assertTrue(page.restart_blocker(self.spec["spec_id"]))
            plan = serve.compose(self.row, [self.row], names=names, inventory=doc, restart=True)
            self.assertTrue(plan["blocked"])
            self.assertEqual(plan["steps"], [])

    def test_menu_does_not_accept_an_unreviewed_grant(self):
        f = self.fixture()
        names = NodeNames.from_path(f.path)
        doc = self.running(f)
        doc["services"] = []
        preview = prepare_plan((names.order[0], "copy"))
        preview["actions"][0]["flare_access"] = "grant"
        plan = serve.compose(self.row, [self.row], names=names, inventory=doc,
                             previews={"prepare": envelope(preview)})
        self.assertIn("permission", " ".join(plan["blocked"]))
        self.assertNotIn("go", dict(serve.choices(plan)))
        self.assertNotIn("--grant-flare-access", json.dumps(plan["steps"]))

    def test_no_implicit_image_staging_or_memory_retry(self):
        f = self.fixture()
        names = NodeNames.from_path(f.path)
        doc = self.running(f)
        doc["services"] = []
        plan = serve.compose(self.row, [self.row], names=names, inventory=doc,
                             previews={"image": envelope(image_plan((0, "missing")))})
        self.assertTrue(plan["blocked"])
        self.assertNotIn("image", [step["kind"] for step in plan["steps"]])
        self.assertNotIn("go", dict(serve.choices(plan)))
        plan = serve.compose(self.row, [self.row], names=names, inventory=doc)
        _, choices = serve.outcome(plan, done=1, failed=1, rc=1, memory="low")
        self.assertNotIn("memory", dict(choices))

    def test_cli_rejects_invalid_placement_before_any_transfer(self):
        script = """
            . "$1/scripts/lib.sh"
            SERVING_ENGINE=flare NODES=4 TOPOLOGY_CLASS=roce-ring MIN_RAILS_PER_PAIR=2
            resolve_serving_placement "" "$2" "$3"
        """
        valid = self.fixture()
        for order in ("", "0,1,2,3"):
            result = subprocess.run(["bash", "-c", script, "placement", str(ROOT), order, ""],
                                    env=valid.env, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
        for f, order in ((self.fixture(), "0,3,2,1"), (self.fixture(), "1,2,3,0"),
                         (self.fixture(enrolled=False), ""),
                         (self.fixture(probes=ring_probes(4, single_link_cables=(0,))), "")):
            for mode in ("", "defer-fabric"):
                result = subprocess.run(["bash", "-c", script, "placement", str(ROOT), order, mode],
                                        env=f.env, capture_output=True, text=True, timeout=30)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
