"""Frozen image.stage uses the public spec selector and synthetic hosts only."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from release_spec import flare
from scripts import flare_live, flare_plan, flare_stage, public_cli
from tests.support.topology_fixture import Fixture, ring_probes, shuffled
from tests.test_flare_live import host
from tests.test_flare_plan import inputs, image_inspection, node_reports

TAG = "example/flare:verified"


class FrozenStage(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cluster = Fixture(self.root, probes=shuffled(ring_probes(4)))
        self.cluster.env.update(TOPOLOGY_FLARE_EXPORT="ok", PULSAR_RELEASES_ROOT=str(self.root), COLUMNS="44")
        self.spec = flare.freeze(*inputs())
        self.spec_id = self.spec["spec_id"]
        self.path = self.root / (self.spec_id + ".json")
        self.path.write_text(json.dumps(self.spec))
        (self.root / "registry.json").write_text(json.dumps(image_inspection()))
        mapping = {probe["node_id"]: i for i, probe in enumerate(self.cluster.probes)}
        self.indices = [mapping[node["node_id"]] for node in self.cluster.topology["nodes"]]
        for rank in range(4):
            self.save(rank, host(rank))

    def save(self, rank, data):
        (self.root / f"flare-{self.indices[rank]}.json").write_text(json.dumps(data))

    def stage(self, *args, status=0):
        result = self.cluster.run("image", "stage", self.spec_id, *args, "--json", cwd=self.root)
        self.assertEqual(result.returncode, status, result.stderr + result.stdout[:300])
        for private in ("Traceback", "do-not-echo", "ssh_host_keys"):
            self.assertNotIn(private, result.stdout + result.stderr)
        response = json.loads(result.stdout)
        self.assertIs(response["ok"], status == 0)
        return response["result" if status == 0 else "error"]

    def test_image_check_recovery_uses_the_frozen_selector_without_placement(self):
        args = ["image", "check", self.spec_id, "--spec-file", self.path.name,
                "--placement-nodes", ",".join(n["node_id"] for n in self.cluster.topology["nodes"])]
        for state in ("missing", "digest_only"):
            with self.subTest(state=state):
                self.save(1, dict(host(1), image={}, image_status=state))
                result = self.cluster.run(*args, cwd=self.root)
                self.assertEqual(result.returncode, 1, result.stderr)
                output = " ".join(result.stdout.split())
                self.assertNotIn("--placement-nodes", output)
                if state == "missing":
                    self.assertIn("image stage " + self.spec_id + " --spec-file " + str(self.path) + " --plan", output)
                else:
                    self.assertIn("pinned repository", output)
                    self.assertNotIn("--pull", output)
                    self.assertIn("flare check --spec " + self.spec_id, output)

    def test_pull_from_empty_hosts_uses_only_the_pinned_reference(self):
        for rank in range(4):
            self.save(rank, dict(host(rank), image={}, image_status="missing"))
        plan = self.stage("--plan")
        self.assertEqual(plan["mode"], "pull-exact-digest")
        self.assertEqual(plan["target_ranks"], list(range(4)))
        self.assertEqual(plan["model"], self.spec_id)
        self.assertNotEqual(plan["flare_plan_id"], plan["plan_id"])
        self.assertFalse((self.root / "pulled").exists())
        result = self.stage("--pull", "--yes", "--plan-id", plan["plan_id"])
        self.assertEqual(result["plan_id"], plan["plan_id"])
        self.assertEqual([row["ok"] for row in result["ranks"]], [True] * 4)
        self.assertEqual((self.root / "pulled").read_text().splitlines(), list(map(str, self.indices)))
        self.assertFalse((self.root / "loaded").exists())

    def test_export_rechecks_tag_and_all_targets_before_copy(self):
        for rank in (1, 3):
            self.save(rank, dict(host(rank), image={}, image_status="missing"))
        args = ["--spec-file", self.path.name, "--export-tag", TAG]
        self.cluster.env["PULSAR_RELEASES_ROOT"] = str(self.root / "empty")
        plan = self.stage(*args, "--plan")
        self.assertEqual(plan["target_ranks"], [1, 3])
        self.assertEqual(plan["source_image_id"], image_inspection()["Id"])
        for mode in (f"collision-{self.indices[3]}", "wrong-tag-config"):
            self.cluster.env["TOPOLOGY_FLARE_EXPORT"] = mode
            error = self.stage(*args, "--yes", "--plan-id", plan["plan_id"], status=1)
            self.assertIn("export", error["message"])
            self.assertFalse((self.root / "loaded").exists())
        self.cluster.env["TOPOLOGY_FLARE_EXPORT"] = "ok"
        result = self.stage(*args, "--yes", "--plan-id", plan["plan_id"])
        self.assertEqual(result["state"], "ok")
        self.assertEqual((self.root / "loaded").read_text().splitlines(), [str(self.indices[i]) for i in (1, 3)])
        self.assertFalse((self.root / "pulled").exists())

    def test_invalid_or_implicit_authority_never_probes(self):
        for flags in ((), ("--yes",), ("--yes", "--pull"), ("--yes", "--plan-id", "a" * 64),
                      ("--plan", "--yes"), ("--plan", "--plan-id", "b" * 64),
                      ("--plan", "--node", "0"), ("--plan", "--placement-nodes", "0,1,2,3"),
                      ("--plan", "--pull-if-stream-incomplete"), ("--plan", "--export-tag", "wrong/name:tag"),
                      ("--plan", "--pull", "--export-tag", TAG), ("--plan", "--flare-plan", "c" * 64)):
            with self.subTest(flags=flags):
                self.assertEqual(self.stage(*flags, status=2)["code"], "usage_error")
        self.assertFalse(self.cluster.calls())

    def test_human_preview_and_help_at_narrow_width(self):
        report = self.report([1])
        out = io.StringIO()
        with (patch.object(flare_live, "observe_spec", return_value=report),
              patch.object(public_cli, "execute"), patch.dict(os.environ, COLUMNS="44", PULSAR_COLOR="never"),
              redirect_stdout(out)):
            self.assertEqual(flare_stage.main(self.spec_id, self.path, "", TAG, "0"), 0)
        self.assertIn("Plan ID", out.getvalue())
        self.assertIn("--plan-id ID", out.getvalue())
        self.assertLessEqual(max(map(len, out.getvalue().splitlines())), 44)
        self.cluster.env["COLUMNS"] = "32"
        help_ = self.cluster.run("image", "stage", "--help")
        self.assertEqual(help_.returncode, 0, help_.stderr)
        self.assertIn("--plan-id ID", help_.stdout)
        self.assertLessEqual(max(map(len, help_.stdout.splitlines())), 32)

    def test_browse_previews_flare_without_asking_for_a_transfer(self):
        from tests.test_catalog import Catalog
        fixture = Catalog()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        (fixture.repo / "releases").mkdir()
        (fixture.repo / "releases" / self.path.name).write_bytes(self.path.read_bytes())
        nodes = {f"fixture-{i}": f"host-{i}" for i in range(4)}
        with patch.object(fixture, "add_spec", return_value=self.spec):
            _, result, actions, choices, questions = fixture.browse(
                ["<enter>", "Advanced operations…", "Launch options…", "Stage serving image",
                 "Back", "Back", "Back", "Back"], nodes=nodes, confirms=["yes"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["pulsar", "image", "stage", self.spec_id, "--pull", "--plan", "--json"]])
        self.assertEqual(questions, "")
        self.assertNotIn("Copy from this machine", choices)
        text = " ".join(result.stdout.replace("\\\n", "").split())
        for node in nodes.values():
            self.assertIn(node, text)
        self.assertIn(f"./pulsar image stage {self.spec_id} --pull --plan", text)
        self.assertIn("--export-tag", text)

    def report(self, missing=(), *, change=None):
        ring = self.cluster.topology
        plan = flare_plan.compile_frozen(self.spec, ring, api_port=8000)
        reports = node_reports(flare_plan.assess_plan(plan, ring), self.cluster)
        nodes = []
        for rank, row in enumerate(reports):
            if rank in missing:
                row["image"] = {}
            else:
                row["image"] = row["image"][0]
            state = "missing" if rank in missing else "inspected"
            nodes.append(dict(rank=rank, status="observed", facts={"image_status": state}))
        if change:
            change(reports)
        checked = flare_plan.assess_plan(plan, ring, reports=reports)
        return {**checked, "nodes": nodes, "checks": checked["preflight"]["checks"], "node_reports": reports}

    def test_reject_wrong_repository_digest_and_configuration_before_copy(self):
        image = image_inspection()
        for changed in ({"RepoDigests": ["other/name@" + image["Descriptor"]["digest"]]},
                        {"Descriptor": {"digest": "sha256:" + "d" * 64}}, {"Architecture": "amd64"},
                        {"Id": "sha256:" + "e" * 64}, {"Config": dict(image["Config"], User="root")},
                        {"Config": dict(image["Config"], Entrypoint=["bash"])},
                        {"Config": dict(image["Config"], StopSignal="SIGKILL")}):
            with self.subTest(change=changed):
                report = self.report([1], change=lambda rows: rows[3]["image"].update(changed))
                self.assert_refused(report)
        for state in ("unknown", "digest_only"):
            report = self.report([1, 3])
            report["nodes"][3]["facts"]["image_status"] = state
            self.assert_refused(report)
        report = self.report([1])
        next(row for row in report["checks"] if row["id"] == "cabling")["outcome"] = "fail"
        self.assert_refused(report)

    def assert_refused(self, report, **kwargs):
        execute = Mock()
        with patch.object(flare_live, "observe_spec", return_value=report), self.assertRaises(RuntimeError):
            flare_stage.stage_spec(self.spec, execute, **kwargs)
        execute.assert_not_called()

    def test_approval_binds_each_target_source_and_host_plan(self):
        initial = self.report([1])
        with patch.object(flare_live, "observe_spec", return_value=initial):
            preview = flare_stage.stage_spec(self.spec, Mock(), export_tag=TAG)
        approved = preview["plan_id"]
        for other in (self.report([2]), self.report([]), dict(initial, plan_id="e" * 64)):
            self.assert_refused(other, plan_id=approved, export_tag=TAG)
        for other_tag in ("", "example/flare:different"):
            self.assert_refused(initial, plan_id=approved, export_tag=other_tag)

    def test_recheck_non_target_and_failed_copy_without_fallback(self):
        initial = self.report([1])
        with patch.object(flare_live, "observe_spec", return_value=initial):
            approved = flare_stage.stage_spec(self.spec, Mock(), export_tag=TAG)["plan_id"]
        for fails in (True, False):
            final = self.report([3])
            execute = Mock(side_effect=public_cli.ActionFailed("copy failed", 1) if fails else None)
            with patch.object(flare_live, "observe_spec", side_effect=[initial, final]) as observe:
                with self.assertRaisesRegex(RuntimeError, "readback failed"):
                    flare_stage.stage_spec(self.spec, execute, plan_id=approved, export_tag=TAG)
            observe.assert_called_with(self.spec, execute, expected_plan=initial["plan_id"])
            execute.assert_called_once()
            self.assertNotIn("--pull", execute.call_args.args[1])
