"""Reviewed mode pairs and synthetic launch boundaries. No operator installation required."""
import copy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from release_spec import flare, launch_settings, serving, speculative_modes as modes
from release_spec.decoding_lock import check_decoding
from release_spec.normalize import canonical_json_digest
from release_spec.serving_requirements import serving_requirements
from scripts import container_runtime as runtime, launch_review, serve_plan, serve_recovery, service_state
from tests.support.service_cluster import ServiceCluster
from tests.support.speculative_modes import on_spec, policy
from tests.test_container_runtime import fixture
from tests.test_flare_plan import inputs
from tests.test_launch_settings import document, resolve


MODE = "speculative_decoding"


class ReviewedModes(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(modes, "ROOT", self.root))
        self.enterContext(patch.dict(os.environ, {"PULSAR_RELEASES_ROOT": "", "API_KEY": "", "VLLM_API_KEY": ""}))
        self.path = self.root / modes.POLICY_PATH
        self.path.parent.mkdir()
        self.releases = self.root / "releases"
        self.releases.mkdir()
        self.selected = on_spec()
        self.install(self.selected)

    def install(self, spec, document=None):
        (self.releases / (spec["spec_id"] + ".json")).write_text(json.dumps(spec))
        self.path.write_text(json.dumps(document if document is not None else policy(spec)))

    def test_no_pair_preserves_defaults_and_keeps_switch_locked(self):
        for spec in (self.selected, flare.freeze(*inputs())):
            self.install(spec, {**policy(spec), "pairs": []})
            for missing in (False, True):
                if missing:
                    self.path.unlink()
                self.assertEqual(resolve(spec), (spec, {}))
                self.assertNotIn(MODE, launch_settings.controls(spec))
                with self.assertRaisesRegex(ValueError, "locked"):
                    resolve(spec, speculative_decoding="off")
        info = launch_review.review(self.selected, document(self.selected), {"port": 8000, "served_name": "demo"},
                                    "a" * 64, ["node"])
        self.assertIn("locked", " ".join(launch_review.lines(info)))
        self.assertIsNone(info["mode_review_sha256"])

    def test_first_serve_screen_identifies_the_available_choice(self):
        for paired in (True, False):
            if not paired:
                self.path.unlink()
            for width in (44, 80):
                with self.subTest(paired=paired, width=width):
                    output = io.StringIO()
                    writer = serve_plan.TerminalWriter(width=width, stream=output)
                    plan = {"title": "Serve", "launch_controls": launch_settings.controls(self.selected)}
                    serve_plan.review_heading(writer, plan)
                    plain = " ".join(output.getvalue().split())
                    self.assertEqual("turn it off" in plain, paired)
                    self.assertEqual("locked" in plain, not paired)

    def test_off_removes_only_speculation_and_on_restores_the_original(self):
        base = ["--gpu-memory-utilization", "0.8"]
        for args in (self.selected["recipe"]["engine_args"][2:],
                     ["--speculative_config.method", "mtp", "--max-model-len", "2048",
                      "--speculative-config.num_speculative_tokens", "3"],
                     ['--speculative_config={"method":"mtp","num_speculative_tokens":3}', "--max-model-len", "2048"]):
            with self.subTest(args=args):
                selected = serving.apply_overrides(self.selected, {"engine_args": base + args})
                original = copy.deepcopy(selected)
                self.install(selected)
                controls = launch_settings.controls(selected)
                self.assertEqual(controls[MODE], {"type": "mode", "choices": ["on", "off"]})
                self.assertEqual(serving_requirements(selected)["constraints"][MODE], "reviewed_pair")
                off, site = resolve(selected, speculative_decoding="off", api_port=8100, served_name="local")
                self.assertEqual(site, {"api_port": 8100, "served_name": "local"})
                self.assertEqual(off["recipe"]["engine_args"], base + ["--max-model-len", "2048"])
                self.assertEqual((off["state"], off["review"]), ("candidate", None))
                pair = policy(selected)["pairs"][0]
                self.assertEqual(off["spec_id"], pair["off"]["spec_id"])
                self.assertEqual(check_decoding(selected, off, self.releases), canonical_json_digest(pair))
                self.assertEqual(resolve(selected, speculative_decoding="on"), (original, {}))
                self.assertEqual(selected, original)
                self.assertNotIn(MODE, launch_settings.controls(off))
                with self.assertRaisesRegex(ValueError, "locked"):
                    resolve(off, speculative_decoding="on")
                with self.assertRaisesRegex(ValueError, "configuration"):
                    modes.plain_spec(off)

    def test_even_reviewed_modes_cannot_edit_speculative_parameters(self):
        spec = self.selected
        for mode in ("auto", True, None, 0, {"method": "mtp"}, ["on"], "OFF"):
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                resolve(spec, speculative_decoding=mode)
        for key, value in (("method", "ngram"), ("num_speculative_tokens", 7), ("model", "pulsar-snapshot:target"),
                           ("adaptive_verification_alpha", "0.3")):
            with self.subTest(key=key):
                with self.assertRaisesRegex(ValueError, "unsupported"):
                    resolve(spec, speculative_decoding="off", **{key: value})
                changed = json.loads(spec["recipe"]["engine_args"][-1])
                changed[key] = value
                override = {"engine_args": [*spec["recipe"]["engine_args"][:-1], json.dumps(changed)]}
                with self.assertRaisesRegex(ValueError, "locked"):
                    check_decoding(spec, serving.apply_overrides(spec, override), self.releases)

    def test_every_review_is_closed_explicit_and_bound_to_both_outcomes(self):
        doc = policy(self.selected)
        pair = doc["pairs"][0]
        invalid = [{**pair, "approved": v} for v in (False, 1, "yes", None)]
        invalid += [{**pair, "settings": v} for v in (None, {"api_port": 8100}, {MODE: "off"}, {"method": "mtp"})]
        invalid += [{**pair, key: "x"} for key in ("protocol_sha256", "reviewed_on", "hardware_sha256",
                                                    "selected_spec_id", "unexpected")]
        invalid += [{k: v for k, v in pair.items() if k != key} for key in pair]
        for key in ("on", "off"):
            for field, bad in (("accuracy", "inconclusive"), ("stability", "fail"),
                               ("spec_id", "0"*64), ("evidence_sha256", "unverified")):
                invalid.append({**pair, key: {**pair[key], field: bad}})
                invalid.append({**pair, key: {k: v for k, v in pair[key].items() if k != field}})
        cases = [{**doc, "pairs": [pair, row]} for row in invalid + [pair]]
        cases.extend([{**doc, "schema_version": True}, {**doc, "kind": "wrong"}, {**doc, "pairs": None}])
        for i, item in enumerate(cases):
            with self.subTest(i=i):
                self.path.write_text(json.dumps(item))
                with self.assertRaises(ValueError):
                    modes.check_policy(self.root)
                self.assertEqual(resolve(self.selected), (self.selected, {}))
                self.assertNotIn(MODE, launch_settings.controls(self.selected))
                with self.assertRaisesRegex(ValueError, "locked"):
                    resolve(self.selected, speculative_decoding="off")

    def test_conflicting_context_needs_a_separately_reviewed_pair(self):
        spec = self.selected
        with self.assertRaisesRegex(ValueError, "Restore the original mode"):
            resolve(spec, speculative_decoding="off", context_tokens=512)
        unreviewed, _ = resolve(spec, context_tokens=512)
        self.assertNotIn(MODE, launch_settings.controls(spec, edits={"context_tokens": 512}))
        with self.assertRaisesRegex(ValueError, "locked"):
            check_decoding(spec, modes.plain_spec(unreviewed), self.releases)
        records = policy(spec)
        records["pairs"].extend(policy(spec, {"context_tokens": 512})["pairs"])
        self.install(spec, records)
        for mode in ("on", "off"):
            effective, _ = resolve(spec, speculative_decoding=mode, context_tokens=512)
            self.assertEqual(effective["spec_id"], records["pairs"][1][mode]["spec_id"])
        self.assertEqual(resolve(spec, speculative_decoding="on", context_tokens=512)[0], unreviewed)
        with self.assertRaisesRegex(ValueError, "locked"):
            resolve(spec, speculative_decoding="off", context_tokens=512, max_concurrency=3)

    def test_flare_off_requires_verified_plain_decode_on_every_rank_and_clears_alpha(self):
        data = inputs()
        spec = flare.freeze(*data)
        requirements = serving_requirements(spec)
        self.assertEqual(requirements["constraints"][MODE], "locked")
        self.assertNotIn(MODE, requirements["mutable_controls"])
        self.install(spec)
        off, _ = resolve(spec, speculative_decoding="off")
        expected = copy.deepcopy(spec["recipe"])
        expected["engine"].update(mtp_draft_tokens=0, adaptive_verification_alpha=None)
        self.assertEqual(off["recipe"], expected)
        self.assertEqual(resolve(spec, speculative_decoding="on"), (spec, {}))
        self.assertEqual(check_decoding(spec, off, self.releases), canonical_json_digest(policy(spec)["pairs"][0]))
        for index in range(4):
            altered = copy.deepcopy(data)
            row = altered[3]["ranks"][index]
            row["execution_graphs"] = [g for g in row["execution_graphs"] if g["kind"] != "decode"]
            with self.subTest(rank=index), self.assertRaisesRegex(ValueError, "missing graph"):
                flare.freeze(*altered)
        changed = copy.deepcopy(spec)
        changed["recipe"]["engine"]["core"]["supported_draft_tokens"] = [5]
        changed["spec_id"] = serving.spec_id(changed["recipe"])
        with self.assertRaisesRegex(ValueError, "plain decode"):
            modes.plain_spec(serving.verify_spec(changed))
        with self.assertRaisesRegex(ValueError, "Flare"):
            launch_review.resolved_profile(spec, document(spec, speculative_decoding="off"), {})

    def test_ledger_revokes_a_pair_even_if_the_file_remains(self):
        ledger = {"schema_version": 1, "kind": "pulsar-catalog-removals",
                  "removals": [{"spec_id": self.selected["spec_id"], "removed_at": "2026-08-01",
                                "reason": "Retire the synthetic fixture."}]}
        (self.root / "catalog-removals.json").write_text(json.dumps(ledger))
        with self.assertRaisesRegex(ValueError, "recorded as removed"):
            modes.check_policy(self.root)
        self.assertNotIn(MODE, launch_settings.controls(self.selected))
        with self.assertRaisesRegex(ValueError, "locked"):
            resolve(self.selected, speculative_decoding="off")

    def test_invalid_on_recipe_cannot_gain_a_switch_through_an_empty_settings_map(self):
        base = self.selected["recipe"]["engine_args"]
        cases = [(base + ["--max_model_len", "5"], "duplicate"),
                 (base[:-1] + ['{"method":"mtp","model":"pulsar-snapshot:missing"}'], "unknown required"),
                 (base[:-1] + ['{"model":"example/draft"}'], "must reference"),
                 (base[:-1] + ['{"method":"mtp","model_revision":"aaa"}'], "revision")]
        for args, reason in cases:
            with self.subTest(reason=reason):
                spec = serving.apply_overrides(self.selected, {"engine_args": args})
                record = policy(self.selected)
                pair = record["pairs"][0]
                pair["selected_spec_id"] = pair["on"]["spec_id"] = spec["spec_id"]
                self.install(spec, record)
                with self.assertRaisesRegex(ValueError, reason):
                    modes.check_policy(self.root)
                self.assertEqual(resolve(spec), (spec, {}))
                self.assertNotIn(MODE, launch_settings.controls(spec))
                with self.assertRaisesRegex(ValueError, "locked"):
                    resolve(spec, speculative_decoding="off")

    def test_named_snapshot_cannot_be_orphaned(self):
        selected = fixture(speculative=True)[0]
        with self.assertRaisesRegex(ValueError, "orphan"):
            modes.plain_spec(selected)
        with self.assertRaisesRegex(ValueError, "no supported engine reference"):
            serving.apply_overrides(selected, {"engine_args": selected["recipe"]["engine_args"][:-2]})
        self.assertIn("draft", serving.required_snapshots(selected))

    def test_replay_checks_the_record_digest_but_observation_survives_revocation(self):
        spec, facts, prepared, _, containers, images = fixture(
            engine_args=["--speculative-config", '{"method":"mtp","num_speculative_tokens":3}'])
        self.install(spec)
        off = resolve(spec, speculative_decoding="off")[0]
        plan = runtime.build_plan(off, spec["spec_id"], facts, prepared, selected_spec=spec)
        self.assertEqual(plan["mode_review_sha256"], canonical_json_digest(policy(spec)["pairs"][0]))
        argv = runtime.docker_argv(plan, 0)
        self.assertNotIn("--speculative-config", argv)
        container = containers[0]
        config = container["Config"]
        config["Labels"] = runtime.rank_spec(plan, 0)["labels"]
        config["Cmd"] = argv[argv.index(config["Image"])+1:]
        other = policy(spec)
        other["pairs"][0]["off"]["evidence_sha256"] = "e" * 64
        self.install(spec, other)
        with self.assertRaisesRegex(ValueError, "review changed"):
            runtime.docker_argv(plan, 0)
        for raw in ("{}", None):
            if raw is None:
                self.path.unlink()
            else:
                self.path.write_text(raw)
            runtime.validate_plan(plan)
            runtime.observe_rank(plan, 0, container, images[0])
            with self.assertRaisesRegex(ValueError, "locked"):
                runtime.docker_argv(plan, 0)
            with self.assertRaisesRegex(ValueError, "locked"):
                runtime.build_plan(off, spec["spec_id"], facts, prepared, selected_spec=spec)


class ReviewedStart(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cluster = ServiceCluster(self.root)
        base, _ = self.cluster.spec(2, catalog=False)
        args = [*base["recipe"]["engine_args"], "--speculative_config.method", "mtp",
                "--speculative_config.num_speculative_tokens", "3"]
        self.spec = serving.apply_overrides(base, {"engine_args": args})
        self.sid = self.spec["spec_id"]
        self.install = self.cluster.install()
        self.enterContext(patch.object(modes, "ROOT", self.install))
        self.enterContext(patch.dict(os.environ, PULSAR_RELEASES_ROOT=str(self.cluster.releases)))
        self.path = self.install / modes.POLICY_PATH
        self.path.parent.mkdir()
        self.local = self.install / "releases" / (self.sid + ".json")
        self.local.parent.mkdir()
        self.local.write_text(json.dumps(self.spec))
        (self.cluster.releases / self.local.name).write_bytes(self.local.read_bytes())
        self.path.write_text(json.dumps(policy(self.spec)))
        self.settings = self.root / "settings.json"
        self.settings.write_text(json.dumps(document(self.spec, speculative_decoding="off", api_port=8345)))
        self.flags = ["--settings-file", str(self.settings)]
        self.off = modes.plain_spec(self.spec)

    def preview(self):
        proc = self.cluster.start(self.sid, *self.flags, "--dry-run", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def start(self, review):
        return self.cluster.start(self.sid, *self.flags, "--settings-id", review["result"]["settings_id"],
                                  "--skip-preflight", "--json")

    def test_cli_and_menu_share_review_and_stop_survives_revocation(self):
        preview = self.preview()
        result = preview["result"]
        selection = result["launch_settings"]
        self.assertEqual(result["spec_id"], self.off["spec_id"])
        self.assertEqual(selection["speculative_decoding"], "reviewed_pair")
        self.assertEqual(selection["mode_review_sha256"], result["mode_review_sha256"])
        self.assertEqual(selection["resolved"][MODE], "off")
        self.assertIn("Speculative decoding  on → off", list(launch_review.lines(selection)))
        plan = {"spec_id": self.sid, "serving": [self.cluster.node_id(i) for i in range(2)],
                "membership": {"id": self.cluster.topology_id}, "blocked": [],
                "steps": [{"kind": "start", "command": ["./pulsar", "start", self.sid]}]}
        serve_plan.review_settings(plan, {"serving_requirements": serving_requirements(self.spec)}, self.install,
                                   self.settings, preview, self.cluster.topology_id, from_home=True)
        self.assertEqual(plan["blocked"], [])
        self.assertEqual(plan["launch_settings"], selection)
        self.assertEqual(serve_recovery.before_stop(plan, [], preview, 0), "ready")
        proc = self.start(preview)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["result"]["launch_settings"], selection)
        self.path.unlink()
        active = service_state.locate(self.cluster.store, selected_spec_id=self.sid)
        self.assertEqual(active["mode_review_sha256"], selection["mode_review_sha256"])
        self.assertEqual(active["spec"], self.off)
        self.assertEqual(len(self.cluster.remaining()), 2)
        # Observe can run as a child of Start. Never apply inherited launch review state.
        status = self.cluster.status(self.sid, SERVICE_HEALTHY="192.0.2.30",
                                     _PULSAR_MODE_REVIEW=selection["mode_review_sha256"])
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("recipe and files verified", " ".join(status.stdout.split()))
        self.assertIn("Modified recipe", status.stdout)
        self.assertIn("8345/v1", status.stdout)
        self.cluster.forget_calls()
        refused = self.start(preview)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("locked", refused.stderr)
        self.assertFalse(any("docker rm" in s or "docker run" in s for s in self.cluster.trace()))
        stopped = self.cluster.pulsar("stop", self.sid)
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        self.assertFalse(self.cluster.remaining())

    def test_changed_approval_after_preview_refuses_before_launch(self):
        preview = self.preview()
        changed = policy(self.spec)
        changed["pairs"][0]["on"]["evidence_sha256"] = "f" * 64
        self.path.write_text(json.dumps(changed))
        self.cluster.forget_calls()
        refused = self.start(preview)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("settings_id", refused.stderr)
        self.assertFalse(any("docker run" in s for s in self.cluster.trace()))
        new = self.preview()["result"]
        self.assertEqual(new["spec_id"], preview["result"]["spec_id"])
        self.assertNotEqual(new["settings_id"], preview["result"]["settings_id"])

    def test_raw_override_accepts_only_the_exact_off_result_and_cannot_supply_policy(self):
        path = self.root / "override.json"
        args = self.off["recipe"]["engine_args"]
        path.write_text(json.dumps({"engine_args": args}))
        flags = ["--override-file", str(path), "--spec-file", str(self.local), "--dry-run", "--json"]
        proc = self.cluster.start(self.sid, *flags)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)["result"]
        self.assertEqual(result["spec_id"], self.off["spec_id"])
        self.assertEqual(result["mode_review_sha256"], canonical_json_digest(policy(self.spec)["pairs"][0]))
        for extra in (["--speculative_config.method", "ngram"], ["--max-num-seqs", "5"], []):
            with self.subTest(extra=extra):
                if not extra:
                    # The catalog override points at a different installation.
                    fake = self.root / modes.POLICY_PATH
                    fake.parent.mkdir()
                    self.path.rename(fake)
                path.write_text(json.dumps({"engine_args": args + extra}))
                failed = self.cluster.start(self.sid, *flags)
                self.assertNotEqual(failed.returncode, 0)
                self.assertIn("speculative decoding", failed.stderr)
