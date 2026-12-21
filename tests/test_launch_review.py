"""Exercise Start and Serve with real resolution and a fully simulated cluster."""
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from model_library.catalog import project
from release_spec import serving, launch_settings
from scripts import container_runtime, launch_review, release_consumer, serve_plan, serve_recovery
from tests.support.service_cluster import ServiceCluster
from tests.test_memory_estimate import document as estimate


class LaunchReview(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.c = ServiceCluster(self.root)
        self.spec, self.manifest = self.c.spec(2)
        self.sid = self.spec["spec_id"]
        self.nodes = [self.c.node_id(n) for n in range(2)]
        self.path = self.root / "launch edits.json"
        self.settings = {"kind": launch_settings.KIND, "schema_version": 1, "selected_spec_id": self.sid,
                         "settings": {"api_port": 8178, "served_name": "custom", "context_tokens": 512}}
        self.path.write_text(json.dumps(self.settings))
        self.flags = ["--settings-file", str(self.path)]
        self.row = project(self.spec, self.c.store)

    def preview(self, *args, **env):
        proc = self.c.start(self.sid, *self.flags, "--dry-run", "--json", *args, **env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("Launch settings", proc.stderr)
        return json.loads(proc.stdout)

    def compose(self, preview):
        plan = {"spec_id": self.sid, "serving": self.nodes, "membership": {"id": self.c.topology_id},
                "steps": [{"kind": "start", "command": ["./pulsar", "start", self.sid]}], "blocked": []}
        with patch.dict(os.environ, {"PULSAR_RELEASES_ROOT": str(self.c.releases)}):
            serve_plan.review_settings(plan, self.row, self.c.install(), str(self.path), preview,
                                       self.c.topology_id, from_home=True)
        return plan

    def test_cli_menu_before_stop_and_start_agree(self):
        preview = self.preview()
        result = preview["result"]
        info = result["launch_settings"]
        self.assertEqual(result["pending_checks"], ["preflight"])
        self.assertEqual(info["changed_fields"], ["api_port", "context_tokens", "served_name"])
        self.assertEqual(info["launch_controls"], self.row["serving_requirements"]["constraints"]["settings"])
        self.assertFalse(result["matches_selected_spec"])
        self.assertEqual(info["effective_spec_id"], result["spec_id"])
        self.assertEqual(result["effective_spec"]["recipe"]["engine_args"][-1], "512")
        plan = self.compose(preview)
        self.assertFalse(plan["blocked"])
        self.assertEqual(plan["pending_checks"], ["preflight"])
        self.assertEqual(plan["projected"], [0])
        self.assertEqual(plan["launch_settings"], info)
        self.assertEqual(serve_recovery.before_stop(plan, [], preview, 0), "ready")
        command = serve_recovery.reviewed_start(plan, [])
        self.assertEqual(command, [self.sid, *self.flags, "--settings-id", result["settings_id"]])
        changed = copy.deepcopy(preview)
        changed["result"]["settings_id"] = "0" * 64
        self.assertTrue(self.compose(changed)["blocked"])
        with self.assertRaises(ValueError):
            serve_recovery.before_stop(plan, [], changed, 0)
        self.c.forget_calls()
        path = self.root / "plan.json"
        proc = self.c.start(*command, "--skip-preflight", "--json", PULSAR_LAUNCH_PLAN_OUT=str(path))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["result"]["launch_settings"], info)
        actual = serving.load_json(path)
        self.assertEqual((actual["spec_id"], actual["selected_spec_id"]), (result["spec_id"], self.sid))
        self.assertEqual((actual["port"], actual["served_name"]), (8178, "custom"))
        self.assertEqual(self.c.trace()[-2:], ["curl http://127.0.0.1:8178/health",
                                              "curl http://127.0.0.1:8178/v1/completions"])
        self.assertIn("port 8178 on local", self.c.trace())
        self.assertIn("node-1 docker run rank 1 over ssh", self.c.trace())
        # A subsequent preview blocked by the running service retains the review.
        blocked = self.c.start(*command, "--dry-run", "--json")
        self.assertNotEqual(blocked.returncode, 0)
        error = json.loads(blocked.stdout)["error"]
        self.assertEqual(error["launch_settings"], info)
        self.assertIn("model-files", error["pending_checks"])

    def test_review_binds_edits_rank_order_and_site_before_any_launch_or_replacement(self):
        previous = self.preview()
        self.c.forget_calls()
        overlay = release_consumer.default_overlay()
        overlay["defaults"]["port"] = 8100
        site = self.root / "overlay.json"
        site.write_text(json.dumps(overlay))
        args = [*self.flags, "--settings-id", previous["result"]["settings_id"], "--json"]
        for flags, env in ((["--replace"], {"PULSAR_OVERLAY_PATH": str(site)}),
                           (["--dry-run", "--placement-nodes", ",".join(reversed(self.nodes))], {}),
                           (["--replace"], {"MASTER_PORT": "29501"})):
            with self.subTest(flags=flags, env=env):
                proc = self.c.start(self.sid, *args, *flags, **env)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("settings_id", proc.stderr)
        self.settings["settings"]["context_tokens"] = 256
        self.path.write_text(json.dumps(self.settings))
        self.assertTrue(self.compose(previous)["blocked"])
        proc = self.c.start(self.sid, *args, "--replace")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("settings_id", proc.stderr)
        self.assertFalse(self.c.trace())

    def test_replacing_service_rechecks_its_own_rendezvous_port(self):
        self.c.run(self.c.plan(self.spec, self.manifest, [0, 1]))
        held = {"SERVICE_HELD_PORT": "29500:local"}
        preview = self.preview("--replace", **held)["result"]
        self.assertIn("port", preview["pending_checks"])
        self.c.forget_calls()
        proc = self.c.start(self.sid, *self.flags, "--settings-id", preview["settings_id"],
                            "--replace", "--skip-preflight", "--json", **held)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        result = json.loads(proc.stdout)["result"]
        self.assertFalse({"port", "memory"}.intersection(result["pending_checks"]))
        self.assertEqual({c["id"] for c in result["checks"] if c.get("deferred")}, {"port", "memory"})
        trace = self.c.trace()
        probes = [i for i, line in enumerate(trace) if line == "port 29500 on local"]
        self.assertEqual(len(probes), 3, trace)
        self.assertLess(probes[1], trace.index("node-1 docker rm by id over ssh"))
        self.assertGreater(probes[2], trace.index("node-0 docker rm by id"))

    def test_unrecorded_replacement_cannot_defer_a_busy_rendezvous_port(self):
        self.c.run(self.c.plan(self.spec, self.manifest, [0, 1], record=False))
        proc = self.c.start(self.sid, *self.flags, "--replace", "--dry-run", "--json",
                            SERVICE_BUSY_PORT="29500:local")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("port_in_use", proc.stdout)
        self.assertEqual(len(self.c.remaining()), 2)

    def test_stale_or_stopped_head_cannot_defer_a_recorded_port(self):
        plan = self.c.plan(self.spec, self.manifest, [0, 1])
        head = self.c.run(plan)[0]
        for case in ("stale", "stopped"):
            with self.subTest(case=case):
                head["labels"][container_runtime.PLAN_LABEL] = "0" * 64 if case == "stale" else plan["plan_id"]
                head["state"] = "running" if case == "stale" else "exited"
                self.c.write()
                proc = self.c.start(self.sid, *self.flags, "--replace", "--dry-run", "--json",
                                    SERVICE_BUSY_PORT="29500:local")
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("port_in_use", proc.stdout)
        self.assertFalse(any("docker rm" in entry for entry in self.c.trace()))

    def test_busy_recorded_api_port_after_removal_blocks_new_launch(self):
        spec, manifest = self.c.spec(1)
        self.sid = spec["spec_id"]
        self.settings["selected_spec_id"] = self.sid
        self.settings["settings"].pop("api_port")
        self.path.write_text(json.dumps(self.settings))
        self.c.run(self.c.plan(spec, manifest, [0]))
        busy = {"SERVICE_BUSY_PORT": "8000:local"}
        preview = self.preview("--replace", **busy)["result"]
        self.assertIn("port", preview["pending_checks"])
        proc = self.c.start(self.sid, *self.flags, "--settings-id", preview["settings_id"],
                            "--replace", "--skip-preflight", "--json", **busy)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("port_in_use", proc.stdout)
        self.assertEqual(json.loads(proc.stdout)["error"]["details"][0]["port"], 8000)
        self.assertIn("node-0 docker rm by id", self.c.trace())
        self.assertFalse(any("docker run" in entry for entry in self.c.trace()))
        self.assertEqual(len(self.c.remaining()), 0)

    def test_busy_edited_port_never_removes_the_previous_service(self):
        preview = self.preview()["result"]
        self.c.run(self.c.plan(self.spec, self.manifest, [0, 1]))
        self.c.forget_calls()
        flags = [*self.flags, "--settings-id", preview["settings_id"]]
        proc = self.c.start(self.sid, *flags, "--replace", "--skip-preflight", "--json", SERVICE_BUSY_PORT="8178:local")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("port_in_use", proc.stdout)
        self.assertIn("port 8178 on local", self.c.trace())
        self.assertFalse(any("docker rm" in entry for entry in self.c.trace()))
        self.assertEqual(len(self.c.remaining()), 2)
        plan = self.compose({"ok": True, "result": preview})
        from tests.test_serve_plan import start_blocked
        blocked = start_blocked("port_in_use")
        blocked["error"].update(launch_settings=preview["launch_settings"], settings_id=preview["settings_id"])
        plan["port_conflicts"] = blocked["error"]["details"]
        with self.assertRaisesRegex(ValueError, "port is busy"):
            serve_recovery.before_stop(plan, [], blocked, 1)

    def test_site_only_restart_requires_reproducible_bindings(self):
        from tests.test_service_verification import inventory
        from tests.support.service_cluster import replanned
        from scripts import service_state
        original = self.c.plan(self.spec, self.manifest, [0, 1], record=False)
        plan = replanned(original, port=8178, served_name="custom")
        service_state.save(self.c.store, plan)
        self.c.run(plan)
        live = inventory(self.c)
        site = self.root / "overlay.json"
        with patch.dict(os.environ, CLUSTER_TOPOLOGY_FILE=str(self.c.fixture.path),
                        PULSAR_MODEL_LIBRARY_DIR=str(self.c.store.root), PULSAR_OVERLAY_PATH=str(site)):
            self.assertIn("would change", serve_recovery.restart_blocker(self.row, self.root, live))
            overlay = release_consumer.default_overlay()
            overlay["defaults"].update(port=8178, served_name="custom")
            site.write_text(json.dumps(overlay))
            reviewed = {"spec_id": self.sid, "steps": [{"command": ["./pulsar", "start", self.sid]}]}
            self.assertIsNone(serve_recovery.restart_blocker(self.row, self.root, live, target=reviewed))
            self.assertEqual(serve_recovery.reviewed_start(reviewed, [], root=self.root), [self.sid])
            previous = {"conf": self.sid, "restart_site": reviewed["restart_site"]}
            self.assertTrue(serve_recovery.same_site(previous, self.root))
            overlay["defaults"]["port"] = 8000
            site.write_text(json.dumps(overlay))
            self.assertFalse(serve_recovery.same_site(previous, self.root))
            with self.assertRaisesRegex(ValueError, "site settings changed"):
                serve_recovery.before_stop(reviewed, [], {}, 1, root=self.root)

    def test_inherited_cache_and_context_aliases_match_the_memory_check(self):
        result = self.c.bash("ENGINE_ARGS=(--max_model_len=500000 --kv_cache_memory_bytes=26843545600)\n"
                             "WEIGHTS_GIB=50 KV_GIB=''\nparse_max_model_len\nestimate_kv_gib")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["500000", "25.00"])

    def test_memory_estimate_must_match_effective_recipe(self):
        path = self.root / "weights.json"
        path.write_text(json.dumps(estimate(self.spec)))
        args = ["--memory-estimate-file", str(path)]
        refused = self.c.start(self.sid, *self.flags, *args, "--dry-run", "--json")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("memory estimate selects a different effective spec", refused.stderr)
        self.assertFalse(self.c.trace())
        effective, _ = launch_settings.resolve(self.spec, self.settings)
        path.write_text(json.dumps(estimate(effective)))
        result = self.preview(*args)["result"]
        self.assertEqual(result["spec_id"], effective["spec_id"])

    def test_ambiguous_or_unreviewed_inputs_cannot_run(self):
        raw = self.root / "override.json"
        raw.write_text("{}")
        for flags in (self.flags, ["--settings-file", "--dry-run"], [*self.flags, "--dry-run", *self.flags],
                      ["--settings-id", "0"*64], [*self.flags, "--override-file", str(raw), "--dry-run"]):
            with self.subTest(flags=flags):
                proc = self.c.start(self.sid, *flags, "--json")
                self.assertNotEqual(proc.returncode, 0)
        self.path.write_text(json.dumps(self.settings).replace('"settings":', '"settings": {}, "settings":'))
        proc = self.c.start(self.sid, *self.flags, "--dry-run", "--json")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("duplicate", proc.stderr.lower())
        self.assertFalse(self.c.trace())

    def test_site_edits_and_review_identity(self):
        self.settings["settings"].pop("context_tokens")
        entry = release_consumer.overlay_for_spec(release_consumer.default_overlay(), self.spec)
        def resolve(**kw):
            return launch_review.review(self.spec, self.settings, entry, self.c.topology_id, self.nodes, **kw)
        first = resolve()
        self.assertEqual(first["effective_spec_id"], self.sid)
        self.assertEqual(first["resolved"]["api_port"], 8178)
        self.assertNotEqual(first["settings_id"], resolve(api_auth=True)["settings_id"])
        self.assertEqual(first["settings_id"], resolve()["settings_id"])
        with self.assertRaisesRegex(ValueError, "rendezvous"):
            resolve(master_port=8178)
        self.settings["settings"] = {}
        self.assertEqual(resolve()["resolved"], first["launch_defaults"])

    def test_legacy_catalog_override_lock_including_private_copy_and_historical_records(self):
        args = self.spec["recipe"]["engine_args"] + ["--speculative_config.method", "mtp"]
        edits = {"engine_args": args}
        changed = serving.apply_overrides(self.spec, edits)
        override, private = self.root / "raw.json", self.root / "copy.json"
        override.write_text(json.dumps(edits))
        private.write_text(json.dumps(self.spec))
        for selection in ([], ["--spec-file", str(private)]):
            proc = self.c.start(self.sid, *selection, "--override-file", str(override), "--dry-run", "--json")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("speculative decoding", proc.stderr)
        self.assertFalse(self.c.trace())
        plan = self.c.plan(self.spec, self.manifest, [0, 1], record=False)
        with patch.dict(os.environ, {"PULSAR_RELEASES_ROOT": str(self.c.releases)}):
            # Simulate an older record, whose original creation predated this policy.
            from tests.support.service_cluster import replanned
            old = replanned(plan, spec=changed, spec_id=changed["spec_id"], matches_selected_spec=False)
            container_runtime.validate_plan(old)
            self.assertIn("mtp", container_runtime.docker_argv(old, 0, include_secrets=False))
            with self.assertRaisesRegex(ValueError, "speculative decoding"):
                container_runtime.docker_argv(old, 0)
