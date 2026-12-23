"""Exercise both Flare plan formats through the menu and synthetic four-node launcher."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import call, patch

from model_library import catalog
from model_library.node_names import NodeNames
from scripts import serve_plan, serve_recovery, services_page
from tests import test_flare_serving


class FlareRestart(unittest.TestCase):
    version = "0.7.4"

    def setUp(self):
        f = self.f = test_flare_serving.FlareServing()
        self.addCleanup(f.doCleanups)
        f.setUp(version=self.version)
        self.assertEqual(f.spec["recipe"]["engine"]["version"], self.version)
        self.cluster = f.cluster
        self.stack = self.cluster.install()
        self.release = self.cluster.releases / (f.name + ".json")
        self.release.write_text(json.dumps(f.spec))
        self.plan_file = f.root / "review.json"
        self.reference = f.root / "inventory.json"

    def inventory(self):
        result = self.cluster.pulsar("inventory", "--json")
        self.f.success(result)
        return json.loads(result.stdout)

    def review(self, edited):
        f, c = self.f, self.cluster
        f.success(f.edited_start("--json") if edited else f.start("--json"))
        environment = patch.dict(os.environ, c.env)
        environment.start()
        self.addCleanup(environment.stop)
        inv = self.inventory()
        self.reference.write_text(json.dumps(inv))
        row = self.row = catalog.project(f.spec, c.store, catalog_spec_ids={f.name})
        names = NodeNames.saved(self.stack)
        page = services_page.Page(inv, [row], names=names, topology=names.topology,
                                  from_home=True, repo_root=self.stack)
        self.assertIsNone(page.restart_blocker(f.name))
        plan = serve_plan.compose(row, [row], names=names, inventory=inv, repo_root=self.stack,
                                  from_home=True, restart=True)
        self.assertFalse(plan["blocked"])
        standalone = serve_plan.compose(row, [row], names=names, inventory=inv, repo_root=self.stack,
                                        from_home=False, restart=True)
        self.assertTrue(standalone["blocked"])
        self.assertFalse(standalone["steps"])
        plan["membership"] = serve_plan.review_membership(names, self.stack)
        plan["review"] = serve_plan.review_identity(row, [row], names)
        serve_recovery.previous_launches(self.stack, plan, inv)
        serve_recovery.materialize_restarts(plan, self.plan_file)
        self.plan_file.write_text(json.dumps(plan))
        self.assertEqual(plan["stopped"][0]["previous_nodes"], plan["serving"])
        self.assertEqual(Path(plan["settings_file"]).stat().st_mode & 0o777, 0o600)
        self.assertEqual(plan["launch_settings"]["resolved"]["api_port"], 8123 if edited else 8000)
        self.assertEqual(plan["launch_settings"]["effective_spec_id"] != f.name, edited)
        self.assertEqual(plan["steps"][-1]["command"], plan["stopped"][0]["restart"])
        return plan

    def before_stop(self, **env):
        # Only the spinner is a double. Run the menu gate and both public CLI checks.
        return subprocess.run(["bash", "-c", """
            . scripts/lib.sh
            . scripts/ui.sh
            spin() { shift; "$@"; }
            check_start_before_stop "$1"
        """, "_", self.plan_file], text=True, capture_output=True, cwd=self.stack, timeout=120,
                              env={**self.cluster.env, "BASH_ENV": str(self.f.root / "start-env.sh"), **env})

    def check_occupied(self, port):
        # Model the service still occupying the four hosts until Stop.
        files = [self.f.root / "host-data" / f"host-{r}" for r in range(4)]
        baseline = [path.read_text() for path in files]
        for path, content in zip(files, baseline):
            host = json.loads(content)
            host.update(managed_containers=1, running_containers=1, mem_available_bytes=1)
            host["gpu"]["compute_processes"] = 1
            if not host["rank"]:
                host.update(api_port_in_use=True, rendezvous_port_in_use=True)
            path.write_text(json.dumps(host))
        if port.startswith("8123"):
            raw = files[2].read_text()
            for managed in (1, 2):
                with self.subTest(managed=managed):
                    files[2].write_text(json.dumps(dict(json.loads(raw), running_containers=2, managed_containers=managed)))
                    blocked = self.before_stop(SERVICE_BUSY_PORT=port)
                    self.f.refused(blocked)
                    self.assertIn("rank 2 expected only the recorded Flare container", blocked.stderr)
                    self.assertFalse(self.cluster.removed())
            files[2].write_text(raw)
        self.f.success(self.before_stop(SERVICE_BUSY_PORT=port))
        for path, content in zip(files, baseline):
            path.write_text(content)

    def test_other_service_blocks_restart_before_stop(self):
        self.review(True)
        c = self.cluster
        c.run(c.plan(*c.spec(1), [0]))
        inv = self.inventory()
        plan = serve_plan.compose(self.row, [self.row], names=NodeNames.saved(self.stack),
                                  inventory=inv, repo_root=self.stack, from_home=True, restart=True)
        self.assertTrue(plan["blocked"])
        self.assertFalse(plan["steps"])
        self.assertFalse(c.removed())

    def stop(self):
        args = ("--reference", str(self.reference), "restart", self.f.name)
        preview = self.f.menu("stop-reviewed.sh", "preview", *args)
        self.f.success(preview)
        self.f.success(self.f.menu("stop-reviewed.sh", "apply", preview.stdout.splitlines()[0], *args))
        self.assertFalse(self.cluster.remaining())
        self.assertFalse(self.cluster.store.records("services"))

    def check_restart_ports(self):
        # Run the menu's post-Stop check against the recorded plan. Only
        # socket state and the clock are simulated. It must not start anything.
        def check(states, expected, *, clock=(0,), interrupt=False):
            args = ["restart-ports", "--plan", str(self.plan_file), "--repo-root", str(self.stack), "--width", "44"]
            output = StringIO()
            with (patch("scripts.flare_node.tcp_port_state", side_effect=states) as probe,
                  patch("scripts.serve_recovery.time") as clock_mock,
                  redirect_stderr(output), redirect_stdout(output)):
                clock_mock.monotonic.side_effect = clock
                if interrupt:
                    clock_mock.sleep.side_effect = KeyboardInterrupt
                self.assertEqual(serve_plan.main(args), expected, output.getvalue())
            self.assertEqual(probe.call_args_list, [call(p) for p in [8123, 29800] * 3][:len(states)])
            self.assertFalse(self.cluster.remaining())
            return clock_mock.sleep, output.getvalue()

        sleep, _ = check(["free", "free"], 0)
        sleep.assert_not_called()
        sleep, message = check(["free", "closing", "free", "closing", "free", "free"], 0, clock=(0, 0, 1))
        self.assertEqual(sleep.call_args_list, [call(1), call(1)])
        self.assertEqual(message.count("29800"), 1)
        _, message = check(["closing", "closing", "free", "free"], 0, clock=(0, 0))
        self.assertIn("ports 8123 and 29800", " ".join(message.split()))
        self.assertTrue(all(len(line) <= 44 for line in message.splitlines()))
        for state, reason in (("busy", "Port 29800 is in use"), ("unknown", "Cannot check port 29800")):
            sleep, message = check(["free", state], 2)
            sleep.assert_not_called()
            self.assertIn(reason, message)
            check(["free", "closing", state], 2, clock=(0, 0))
        sleep, message = check(["free", "closing"] * 2, 2, clock=(0, 74.5, 75))
        sleep.assert_called_once_with(0.5)
        self.assertIn("Timed out", message)
        check(["free", "closing"], 130, clock=(0, 0), interrupt=True)
        with patch.dict(os.environ, PULSAR_FLARE_DIR=str(self.f.root / "changed")):
            check([], 2)

    def test_modified_restart_failure_and_confirmed_retry_preserve_effective_settings(self):
        c = self.cluster
        plan = self.review(True)
        before = c.remaining()
        self.check_occupied("8123:local")
        self.assertEqual(c.remaining(), before)
        self.stop()
        self.check_restart_ports()
        request = serve_recovery.reviewed_start(plan, [], root=self.stack)
        failed = c.start(*request, "--json", SERVICE_API_FAILS="completion")
        self.f.refused(failed)
        detail, = json.loads(failed.stdout)["error"]["details"]
        self.assertEqual((detail["blocker"], detail["cleanup"]), ("flare_readiness_failed", "removed"))
        self.assertFalse(c.remaining())
        current = self.inventory()
        def recovery():
            return serve_recovery.inspection(plan, current, [self.row], root=self.stack)
        self.assertIn("no containers found", recovery()["lines"][0])
        self.assertEqual(recovery()["eligible"], ["restart:0"])
        message, actions = serve_plan.outcome(plan, done=1, failed=1, rc=1, stopped_ran=True,
                                              recovery=recovery(), width=44)
        text = " ".join(message.split())
        self.assertIn("Stop kept the prepared files", text)
        self.assertIn("no containers found", text)
        self.assertIn("recorded Flare settings", text)
        self.assertIn("restart:0", dict(actions))
        self.assertFalse(serve_recovery.refresh(plan, None, {}, root=self.stack)["eligible"])
        with patch.dict(os.environ, PULSAR_FLARE_DIR=str(self.f.root / "other")):
            self.assertFalse(recovery()["eligible"])
        self.assertTrue(serve_recovery.same_site(plan["stopped"][0], self.stack))
        damaged = deepcopy(plan)
        damaged["stopped"][0].pop("flare_replay")
        damaged["stopped"][0]["restart"] = ["./pulsar", "start", self.f.name]
        self.assertFalse(serve_recovery.inspection(damaged, current, [self.row], root=self.stack)["eligible"])
        retry = c.start(*plan["stopped"][0]["restart"][2:], "--json")
        self.f.success(retry)
        actual = json.loads(retry.stdout)["result"]
        self.assertEqual(actual["launch_settings"], plan["launch_settings"])
        self.assertEqual(actual["api_port"], 8123)
        self.assertFalse(recovery()["eligible"])
        self.assertEqual(self.f.observe("observe", "--full")["launch_plan_id"], plan["flare_replay"]["plan_id"])

    def check_port_evidence(self, plan):
        info = plan["launch_settings"]
        conflict = {"stage": "check", "field": "blocker", "blocker": "port_in_use", "port": 8000,
                    "node_id": plan["serving"][0]}
        error = {"code": "prerequisite_failed", "launch_settings": info, "settings_id": info["settings_id"],
                 "details": [{"field": "blocker", "stage": "check", "blocker": "service_exists"}, conflict],
                 "checks": [{"id": "port", "outcome": "fail"}]}
        dry = {"schema_version": 1, "ok": False, "error": error}
        self.assertEqual(serve_recovery.before_stop(plan, [], dry, 1, root=self.stack), "verify-flare")
        for edit in ({"port": 8100}, {"port": None}, {"node_id": plan["serving"][1]}):
            error["details"][1] = {**conflict, **edit}
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                serve_recovery.before_stop(plan, [], dry, 1, root=self.stack)

    def test_original_restart_rejects_changed_inputs_before_stop(self):
        plan = self.review(False)
        before = self.cluster.remaining()
        self.check_occupied("29800:local")
        self.check_port_evidence(plan)
        changed = deepcopy(plan)
        changed["flare_replay"]["containers"][0] = "a" * 64
        obs = {"schema_version": 1, "ok": True, "result": self.f.observe("observe", "--full")}
        with self.assertRaises(ValueError):
            serve_recovery.verify_restart(changed, obs, self.stack)
        with patch.dict(os.environ, PULSAR_FLARE_DIR=str(self.f.root / "other")):
            self.assertFalse(serve_recovery.same_site(plan, self.stack))
        with patch.dict(os.environ, PULSAR_RELEASES_ROOT=str(self.f.root / "missing")):
            self.assertFalse(serve_recovery.same_site(plan, self.stack))
        changed = deepcopy(plan["stopped"][0])
        changed["restart"] = changed["restart"][:3]
        self.assertFalse(serve_recovery.same_site(changed, self.stack))
        del changed["flare_replay"]
        self.assertFalse(serve_recovery.same_site(changed, self.stack))
        Path(plan["settings_file"]).write_text("{}")
        self.f.refused(self.before_stop())
        self.assertEqual(self.cluster.remaining(), before)
        self.assertFalse(self.cluster.removed())


class FlareRestart077(FlareRestart):
    version = "0.7.7"
