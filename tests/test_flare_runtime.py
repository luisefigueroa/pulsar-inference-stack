"""Local compiler, launch policy and API checks with synthetic data only."""
import base64
import copy
import hashlib
import json
import os
from pathlib import Path
import runpy
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from release_spec import ReleaseSpecError, catalog_policy, flare, serving
from release_spec.normalize import canonical_json_digest
from scripts import connect_card, container_runtime as runtime, flare_admission, flare_api
from scripts import flare_node, flare_plan, flare_preview, flare_runtime, release_consumer
from scripts.runtime_binding import prepared_shell
from tests.support.topology_fixture import Fixture, ring_probes, shuffled
from tests.test_flare_live import host
from tests.test_flare_plan import image_inspection, inputs, node_reports
from tests.test_flare_preview import responses


def plan_inputs(spec, ring):
    model = spec["recipe"]["model"]
    core = spec["recipe"]["engine"]["core"]
    _, devices = flare_preview.checked_ring(ring)
    rows, files = [], []
    for rank, node in enumerate(ring["nodes"]):
        rows.append(dict(rank=rank, node_id=node["node_id"], hostname=node["hostname"], ssh_host=node["ssh_host"],
                         control_ip=node["control"]["ip"], control_if=node["control"]["interface"],
                         hcas=",".join(reversed(devices[rank]))))
        hub = f"/var/tmp/test-hub-{rank}"
        files.append(dict(rank=rank, node_id=node["node_id"], hub_path=hub,
                          path=hub + "/snapshots/" + model["model_commit"]))
    facts = dict(port=8000, master_port=29800, served_name=core["model_id"], topology_id=ring["topology_id"],
                 ranks=rows, lifecycle_action="start")
    prepared = dict(schema_version=1, kind="pulsar-prepared-set", spec_id=spec["spec_id"],
                    topology_id=ring["topology_id"], home_node_id=rows[0]["node_id"],
                    snapshot_manifest_id=model["snapshot_manifest"]["manifest_id"],
                    revision=model["model_commit"], ranks=files)
    return facts, prepared


class FlareRuntime(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cluster = Fixture(self.root, probes=shuffled(ring_probes(4)))
        self.addCleanup(lambda: self.assertEqual(self.cluster.calls(), []))
        self.ring = self.cluster.topology
        self.inputs = inputs()
        self.spec = flare.freeze(*self.inputs)
        self.facts, self.prepared = plan_inputs(self.spec, self.ring)
        self.facts["flare_dir"] = str(self.root)
        self.plan = self.build()

    def build(self, **options):
        return runtime.build_plan(self.spec, self.spec["spec_id"], {**self.facts, **options}, self.prepared)

    def test_public_freeze_requires_explicit_engine_and_original_inputs(self):
        args = []
        for name, value in zip(("draft", "manifest", "publisher", "inspection"), self.inputs, strict=True):
            path = self.root / name
            path.write_bytes(value if isinstance(value, bytes) else json.dumps(value).encode())
            args.extend(["--" + name, str(path)])
        op = ("spec", "freeze", "--engine", "flare")
        ok = self.cluster.run(*op, *args, "--json")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(json.loads(ok.stdout)["result"], self.spec)
        self.assertNotIn("public_key", ok.stdout)
        self.assertNotIn(str(self.root), ok.stdout)
        self.assertEqual(self.spec["state"], "candidate")
        for invalid in [(*op, *args[:-2]), (*op, *args[:4], *args[6:]), (*op[:2], *args),
                        (*op[:2], *args[:4])]:
            result = self.cluster.run(*invalid, "--json")
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(json.loads(result.stdout)["ok"])
        path = self.root / "candidate"
        path.write_text(json.dumps(self.spec))
        result = self.cluster.run("spec", "verify", "--file", str(path), "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        contract = json.loads(self.cluster.run("contract", "--json").stdout)["result"]
        self.assertFalse(contract["engine_previews"]["flare"]["launch_supported"])
        adapter = contract["serving_engines"]["flare"]
        for entry in (adapter, contract["engine_previews"]["flare"]):
            self.assertEqual(entry["version"], "0.7.4")
            self.assertEqual(entry["supported_versions"], ["0.7.4", "0.7.7"])
        self.assertEqual((adapter["version"], adapter["launch_plan_schema_version"]), ("0.7.4", 7))
        self.assertEqual(adapter["snapshot_access"], {
            "prepare_option": "--grant-flare-access", "uid": flare_node.CONTAINER_UID,
            "files": "r--", "directories": "r-x",
        })
        self.assertTrue({"model.prepare", "model.info", "model.check"} <= set(adapter["operations"]))
        self.assertIs(adapter["catalog_supported"], catalog_policy.CATALOG_SUPPORTED["flare"])

    def test_static_compatibility_checks_the_typed_recipe_without_claiming_availability(self):
        check = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/check-launch-compatibility.py"))
        result = check["check_launch_compatibility"](self.spec)
        self.assertTrue(result["compatible"])
        self.assertFalse(result["availability_checked"])
        broken = copy.deepcopy(self.spec)
        broken["recipe"]["engine_args"] = []
        with self.assertRaises(check["CompatibilityError"]):
            check["check_launch_compatibility"](broken)

    def test_immutable_package_and_closed_recipe(self):
        draft, manifest, publisher, inspection = self.inputs
        for bad in (b"", publisher + b" "):
            with self.assertRaises(ReleaseSpecError):
                flare.freeze(draft, manifest, bad, inspection)
        with self.assertRaises(ReleaseSpecError):
            serving.apply_overrides(self.spec, {"engine_args": ["--host", "localhost"]})
        with self.assertRaises(ReleaseSpecError):
            serving.verify_spec(flare_plan.assess(*self.inputs, ring=self.ring))
        with self.assertRaises(ReleaseSpecError):
            flare.freeze({**draft, "source": {"image_repository": None},
                          "recipe": {**draft["recipe"], "image_digest": None}}, manifest, publisher, inspection)
        for key, value in (("engine_args", []), ("container_env", []), ("api_key", "fixture"),
                           ("package", {**self.spec["recipe"]["package"], "memory_subtotals": [1] * 4})):
            altered = {**self.spec["recipe"], key: value}
            with self.subTest(key=key), self.assertRaises(ReleaseSpecError):
                serving.verify_spec({**self.spec, "recipe": altered, "spec_id": serving.spec_id(altered)})
        inspection["core"]["envelope_sha256"] = "f" * 64
        second = flare.freeze(*self.inputs)
        self.assertNotEqual(second["spec_id"], self.spec["spec_id"])
        with self.assertRaises(ValueError):
            runtime.build_plan(second, self.spec["spec_id"], self.facts, self.prepared, selected_spec=self.spec)

    def preview(self, **settings):
        from tests.test_launch_settings import resolve
        effective, site = resolve(self.spec, **settings)
        facts = dict(self.facts, lifecycle_action="dry-run", port=site.get("api_port", 8000))
        return runtime.build_plan(effective, self.spec["spec_id"], facts, self.prepared, selected_spec=self.spec)

    def test_edited_commands_agree_with_targets_on_every_rank(self):
        self.assertEqual(self.build(lifecycle_action="dry-run")["schema_version"], 7)
        port_only = self.preview(api_port=8123)
        self.assertTrue(port_only["matches_selected_spec"])
        self.assertEqual(port_only["schema_version"], 8)
        for mode in ("memory", "concurrency", "context", "shared_tokens"):
            limit = {"mode": mode}
            if mode == "shared_tokens":
                limit["tokens"] = 131072
            saved = self.preview(api_port=8123, max_concurrency=3, kv_cache=limit)
            self.assertEqual(runtime.validate_plan(saved), saved)
            self.assertEqual(saved["schema_version"], 8)
            self.assertFalse(saved["matches_selected_spec"])
            target = flare_admission.targets(saved, self.ring)
            self.assertEqual(target["runtime"], dict(api_port=8123, rendezvous_port=29800, stop_signal="SIGTERM"))
            for rank, row in enumerate(target["ranks"]):
                cmd = runtime.docker_argv(saved, rank, include_secrets=False)
                self.assertEqual(cmd[cmd.index(target["image"]) + 1:],
                                 [*row["argv"][1:], "--core-cache", flare_plan.CORE_CACHE, "--offline"])
                self.assertEqual(cmd[cmd.index("--max-concurrency")+1], "3")
                self.assertEqual(cmd[cmd.index("--kv-cache-limit")+1], str(limit.get("tokens", mode)))
                self.assertEqual(cmd[cmd.index("--user")+1], "10001:10001")
                self.assertIn("--verify-weights", cmd)
                self.assertIn("--read-only", cmd)
                self.assertEqual(cmd[cmd.index("--pull")+1], "never")
                self.assertTrue(cmd[cmd.index("--rendezvous")+1].endswith(":29800"))
                self.assertEqual(cmd.count("--api-key-file"), int(rank == 0))
                self.assertEqual(cmd.count("--port"), int(rank == 0))
                if not rank:
                    self.assertEqual(cmd[cmd.index("--port")+1], "8123")
                self.assertTrue(all(m["mode"] == "ro" for m in runtime.rank_spec(saved, rank)["mounts"]))

    def test_preview_arguments_are_only_available_for_dry_runs(self):
        import sys
        path = self.root / "plan.json"
        command = [sys.executable, "-m", "scripts.launch_plan", "docker-argv", str(path)]
        for plan in (self.build(), self.preview(api_port=8123)):
            path.write_text(json.dumps(plan))
            for flags in ([], ["--preview"]):
                result = subprocess.run([*command, *flags], text=True, capture_output=True, timeout=10)
                allowed = (plan["lifecycle_action"] == "dry-run") == bool(flags)
                self.assertEqual(result.returncode, 0 if allowed else 2, result.stderr)
                if allowed:
                    self.assertEqual(json.loads(result.stdout)[:2], ["docker", "run"])
                else:
                    self.assertFalse(result.stdout)

    def test_only_validated_start_plans_can_be_saved_or_launched(self):
        from model_library.state import Store
        from scripts import service_state
        store = Store(self.root / "records")
        saved = self.preview(max_concurrency=1)
        active = runtime.build_plan(saved["spec"], self.spec["spec_id"], self.facts, self.prepared,
                                    selected_spec=self.spec)
        self.assertEqual(active["lifecycle_action"], "start")
        self.assertNotEqual(active["plan_id"], saved["plan_id"])
        with self.assertRaises(ValueError):
            runtime.validate_plan(dict(saved, lifecycle_action="start"))
        for operation in (service_state.check_save, service_state.save):
            with self.assertRaisesRegex(ValueError, "dry run"):
                operation(store, saved)
        for namespace in ("service-plans", "services"):
            self.assertFalse(store.records(namespace))
        for rank in range(4):
            with self.assertRaisesRegex(ValueError, "dry run"):
                runtime.docker_argv(saved, rank)
        self.assertFalse(flare_api.confirm(saved, {}))
        edited = saved["flare_settings"]
        ranks = copy.deepcopy(saved["ranks"])
        ranks[1]["hub_path"] = "/tmp/../alternate"
        for field, value in (("schema_version", 7), ("api_auth", False), ("port", 8100), ("master_port", 8100),
                             ("ranks", ranks), ("ranks", saved["ranks"][::-1]), ("served_name", "alias"),
                             ("lifecycle_action", "replace"), ("mode_review_sha256", "a"*64),
                             ("spec_id", self.spec["spec_id"]), ("flare_settings", {}),
                             ("flare_settings", dict(edited, max_concurrency=True)),
                             ("flare_settings", dict(edited, api_key="fixture"))):
            changed = {**saved, field: value}
            changed.pop("plan_id")
            changed["plan_id"] = canonical_json_digest(changed)
            with self.subTest(field=field), self.assertRaises(ValueError):
                runtime.validate_plan(changed)
        facts = dict(self.facts, lifecycle_action="dry-run")
        self.inputs[3]["core"]["envelope_sha256"] = "f" * 64
        for other in (flare.freeze(*self.inputs), dict(saved["spec"], state="released"),
                      dict(saved["spec"], source={"image_repository": "elsewhere/other"})):
            with self.assertRaises(ValueError):
                runtime.build_plan(other, self.spec["spec_id"], facts, self.prepared, selected_spec=self.spec)
        moved = copy.deepcopy(saved)
        moved["ranks"][2]["ssh_host"] = "different"
        with self.assertRaisesRegex(ValueError, "rank 2"):
            flare_admission.targets(moved, self.ring)

    def test_api_compares_reported_concurrency_with_the_effective_value(self):
        plan = self.preview(api_port=8123, max_concurrency=1)
        for value, accepted in ((1, True), (True, False), (32, False), (None, False), ("1", False)):
            sample = responses()
            metadata = sample["models"]["body"]["data"][0]["flare"]
            if value is None:
                del metadata["max_concurrency"]
            else:
                metadata["max_concurrency"] = value
            sequence = [sample["health"], {"status_code": 401}, sample["models"]]
            with (self.subTest(value=value), patch.object(flare_api.http.client, "HTTPConnection") as http,
                  patch.object(flare_api, "_response", side_effect=sequence),
                  patch.object(flare_node, "api_key", return_value="fixture")):
                self.assertIs(flare_api.check(plan), accepted)
                http.assert_called_once_with(plan["ranks"][0]["control_ip"], 8123, timeout=3)

    def test_recomputed_digest_does_not_override_policy(self):
        for field, value in (("api_auth", False), ("schema_version", 3), ("port", 8001), ("master_port", 29500),
                             ("served_name", "other"), ("flare_dir", "/etc/../test"), ("flare_dir", "/test,a"),
                             ("home_node_id", "outside"), ("lifecycle_action", "replace"), ("memory_estimate", {}),
                             ("container_name", "alternate")):
            new = {**self.plan, field: value}
            new.pop("plan_id")
            new["plan_id"] = canonical_json_digest(new)
            with self.subTest(field=field), self.assertRaises(ValueError):
                runtime.validate_plan(new)
        for key in ("node_id", "control_ip", "hcas"):
            bad = copy.deepcopy(self.facts["ranks"])
            bad[0][key] = "a,a,b,c" if key == "hcas" else bad[1][key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.build(ranks=bad)
        self.prepared["ranks"][1]["path"] += "/nested"
        with self.assertRaises(ValueError):
            self.build()

    def test_placement_and_overlay_must_select_the_saved_rank_order_and_endpoint(self):
        target = flare_admission.targets(self.plan, self.ring)
        self.assertEqual(len(target["ranks"]), 4)
        shell = prepared_shell(self.prepared, self.spec, self.ring["topology_id"])
        for rank in range(4):
            directory = runtime.rank_spec(self.plan, rank)["model_path"]
            self.assertIn(f"LIBRARY_VIEW_CONTAINER_MODEL_PATH='{directory}'", shell)
        for field, other in (("hcas", "a,b,c,d"), ("ssh_host", "elsewhere"), ("control_if", "different")):
            ranks = copy.deepcopy(self.facts["ranks"])
            ranks[1][field] = other
            with self.subTest(field=field), self.assertRaises(ValueError):
                flare_admission.targets(self.build(ranks=ranks), self.ring)
        overlay = dict(port=8000, served_name=self.plan["served_name"])
        changed = release_consumer.spec_shell_values(self.spec, {**overlay, "port": 8001}, "example/vllm")
        self.assertEqual((changed["PORT"], changed["FLARE_RENDEZVOUS_PORT"]), ("8001", "29800"))
        for alternate in (dict(port=29800), dict(port=65536), dict(port=False),
                          dict(served_name="alias"), dict(placement={"node_id": "other"})):
            with self.assertRaises(ValueError):
                release_consumer.spec_shell_values(self.spec, {**overlay, **alternate}, "example/vllm")

    def test_signed_model_name_preserves_one_optional_owner(self):
        for version in flare.SUPPORTED_VERSIONS:
            data = inputs(sharded=True, version=version)
            original = flare.freeze(*data)
            name = "example-team/Model_v1.2"
            data[0]["recipe"]["engine"]["core"]["model_id"] = name
            with self.subTest(version=version), self.assertRaisesRegex(ReleaseSpecError, "inspection.model.model_id"):
                flare.freeze(*data)
            data[3]["model"]["model_id"] = name
            spec = flare.freeze(*data)
            self.assertNotEqual(spec["spec_id"], original["spec_id"])
            self.assertEqual(spec["recipe"]["model"]["model_id"], "example/prepared")
            plan = runtime.build_plan(spec, spec["spec_id"], *plan_inputs(spec, self.ring))
            self.assertEqual(plan["served_name"], name)
            args = runtime.docker_argv(plan, 0, include_secrets=False)
            self.assertEqual(args[args.index("--served-model-name") + 1], name)
            sample = responses()
            card = sample["models"]["body"]["data"][0]
            card.update(id=name, root=name)
            self.assertTrue(flare_preview.preview(*data[:3], responses=sample)["api_sample"]["matches"])
            card["root"] = "Model_v1.2"
            self.assertIn("model_mismatch", flare_preview.preview(*data[:3], responses=sample)["api_sample"]["failures"])

    def test_command_matches_the_plan_without_secrets_or_trust_flags(self):
        with patch.dict(os.environ, {"VLLM_API_KEY": "vllm-marker", "HF_TOKEN": "hf-marker", "API_KEY": "marker"}):
            for sharded in (False, True):
                data = inputs(sharded)
                spec = flare.freeze(*data)
                plan = runtime.build_plan(spec, spec["spec_id"], *plan_inputs(spec, self.ring))
                self.assertTrue(plan["api_auth"])
                self.assertEqual(plan["schema_version"], 7)
                saved = flare_plan.assess(*data, ring=self.ring)
                for i, row in enumerate(saved["ranks"]):
                    with self.subTest(sharded=sharded, rank=i):
                        self.assertEqual(flare_runtime.template(plan, i)["rank_config_toml"], row["rank_config_toml"])
                        cmd = runtime.docker_argv(plan, i)
                        self.assertEqual(cmd[cmd.index(saved["image"]) + 1:], [*row["argv"][1:], "--offline"])
                        self.assertEqual(cmd[cmd.index("--user")+1], "10001:10001")
                        self.assertEqual(cmd[cmd.index("--ipc")+1], "host")
                        self.assertEqual(cmd[cmd.index("--pull")+1], "never")
                        self.assertEqual(cmd[cmd.index("--rank")+1], str(i))
                        self.assertEqual(cmd.count("--api-key-file"), int(i == 0))
                        self.assertEqual(cmd.count("--mount"), 4 if i == 0 else 3)
                        self.assertIn("--verify-weights", cmd)
                        self.assertIn("--prestaged", cmd)
                        self.assertNotIn("--model", cmd)
                        self.assertNotIn("-e", cmd)
                        self.assertNotIn("marker", " ".join(cmd))
                        self.assertNotIn("dangerously", " ".join(cmd))
                        self.assertTrue(all(c.endswith(",readonly") for c in cmd if c.startswith("type=bind")))
                        for op in ("inspect", "doctor"):
                            diag = flare_admission.diagnostic_argv(plan, i, op)
                            self.assertIn("--rm", diag)
                            self.assertIn("--json", diag)
                            self.assertIn(saved["image"], diag)
                            self.assertNotIn("api-key", " ".join(diag))
                            # These diagnostics do not exercise the serving container's explicit host IPC request.
                            options = diag[:diag.index(saved["image"])]
                            self.assertNotIn("--ipc", [arg.partition("=")[0] for arg in options])
                            self.assertEqual(diag[diag.index("--network")+1], "none" if op == "inspect" else "host")
                            self.assertEqual("--trust-store" in diag, op == "inspect")

    def test_inspector_access_check_uses_one_literal_argument_and_stops_on_inaccessible_paths(self):
        argv = flare_admission.diagnostic_argv(self.plan, 1, "inspect")
        start = argv.index("/bin/sh")
        end = argv.index("/usr/local/bin/flare")
        check = argv[start:end]
        self.assertEqual(check[-1], runtime.rank_spec(self.plan, 1)["model_path"])
        self.assertEqual(argv, "\n".join(argv).splitlines())
        self.assertEqual(shlex.split(shlex.join(argv)), argv)
        self.assertNotIn("api-key", " ".join(argv))
        root = self.root / "directory with spaces"
        root.mkdir()
        (root / "a file").write_bytes(b"fixture")

        def validate(path):
            return subprocess.run([*check[:-1], str(path), "/bin/echo", "verified"],
                                  capture_output=True, timeout=5)

        self.assertEqual(validate(root).stdout, b"verified\n")
        (root / "unexpected").symlink_to(root / "a file")
        for bad in (root, root / "absent"):
            result = validate(bad)
            self.assertEqual(result.returncode, 71)
            self.assertFalse(result.stdout)

    def test_read_only_site_checks_bind_the_profile_and_never_disclose_its_contents(self):
        saved = flare_plan.assess(*self.inputs, ring=self.ring)
        report = node_reports(saved, self.cluster)[0]
        row = flare_admission.targets(self.plan, self.ring)["ranks"][0]
        site = row["site"]
        self.assertEqual(site["snapshot"], self.prepared["ranks"][0]["path"])
        snapshot = self.root / "snapshot"
        snapshot.mkdir()
        header = snapshot / "model.safetensors"
        header.touch()
        site["snapshot"] = str(snapshot)
        snapshot.chmod(0o700)
        header.chmod(0o600)
        with patch.object(flare_node, "CONTAINER_UID", os.geteuid() + 1):
            self.assertFalse(flare_node.snapshot_access(snapshot))
            snapshot.chmod(0o750)
            self.assertFalse(flare_node.snapshot_access(snapshot))
            header.chmod(0o640)
            self.assertTrue(flare_node.snapshot_access(snapshot))
        (self.root / "flare.toml").write_text(row["rank_config_toml"])
        (self.root / "seccomp-io-uring.json").write_bytes(b"fixture")
        self.assertEqual(site["seccomp_sha256"], flare.SECCOMP_SHA256)
        site["seccomp_sha256"] = hashlib.sha256(b"fixture").hexdigest()
        trust = self.root / "trust.toml"
        record = report["trust"]["trusted_entry"]
        content = "[[trusted]]\n" + "".join(f"{k} = {json.dumps(v)}\n" for k, v in record.items())
        trust.write_text(content)
        key = self.root / "api-key"
        key.write_text("fixture-only\n")
        key.chmod(0o640)
        request = dict(rank=0, site=site)
        for config in ("seccomp-io-uring.json", "flare.toml", "trust.toml"):
            (self.root / config).chmod(0o644)
        valid = dict.fromkeys(("api_key", "rank_config", "publisher_trust", "seccomp", "snapshot_access"), True)
        self.assertEqual(flare_node.site_checks(request), valid)
        observed = flare_node.site_observations(0, str(self.root))
        self.assertEqual(set(observed.values()), {"ok"})
        for path, failed in ((self.root / "seccomp-io-uring.json", "seccomp"), (self.root / "flare.toml", "rank_config"),
                             (trust, "publisher_trust"), (key, "api_key")):
            with self.subTest(unsafe_mode=failed):
                mode = path.stat().st_mode & 0o777
                path.chmod(0o664)
                try:
                    self.assertEqual(flare_node.site_checks(request), {**valid, failed: False})
                finally:
                    path.chmod(mode)
        self.assertNotIn("api_key", flare_node.site_checks({**request, "rank": 1}))
        key.chmod(0o644)
        self.assertFalse(flare_node.site_checks(request)["api_key"])
        key.chmod(0o600)
        with patch.object(flare_node, "CONTAINER_UID", os.geteuid() + 1):
            self.assertFalse(flare_node.site_checks(request)["api_key"])
        key.chmod(0o640)
        for invalid in ("", "one\ntwo", "unprintable\0", "m" * 4097):
            key.write_text(invalid)
            self.assertFalse(flare_node.site_checks(request)["api_key"])
        key.write_text("do-not-echo marker with spaces")
        trust.write_text('[[trusted]]\nsecret="do-not-echo')
        self.assertEqual(flare_node.site_observations(0, str(self.root)), observed)
        with patch.object(flare_node, "read", return_value="0 0 65536"):
            full = flare_node.site_facts(request)
        self.assertNotIn("do-not-echo", json.dumps(full))
        for key_id in ("api_key", "publisher_trust"):
            self.assertFalse(full["site"][key_id])
            self.assertEqual(full["site_reasons"][key_id], "invalid_format")
        key.write_text("fixture-only\n")
        for invalid in (content + content, content.replace("Example", "other"), content.replace("profile", "other"),
                        content.replace("trusted", "imported"), "broken-toml"):
            trust.write_text(invalid)
            self.assertEqual(flare_node.site_checks(request), {**valid, "publisher_trust": False})
        trust.write_text(content)
        self.assertTrue(flare_node.site_checks(request)["publisher_trust"])
        self.assertEqual(trust.read_text(), content)
        link = self.root / "link"
        link.symlink_to(trust)
        with self.assertRaises(OSError):
            flare_node.site_file(str(self.root), "link")
        (self.root / "flare.toml").write_text("other")
        self.assertFalse(flare_node.site_checks(request)["rank_config"])
        self.assertEqual(flare_node.site_observations(0, str(self.root)), observed)
        self.assertEqual(flare_node.site_observations(0, str(self.root), site=site)["rank_config"],
                         "content_mismatch")

    def test_diagnostics_bind_distinct_devices_and_fail_on_unverified_hardware(self):
        target = flare_admission.targets(self.plan, self.ring)
        reports = node_reports(flare_plan.assess(*self.inputs, ring=self.ring), self.cluster)
        for rank, report in enumerate(reports):
            (self.root / f"doctor-{rank}").write_text(json.dumps(report["doctor"]))
            (self.root / f"inspect-{rank}").write_text(json.dumps(self.inputs[-1]))
        flare_admission.verify_diagnostics(self.plan, self.root, target)
        peer = reports[-1]["doctor"]
        warning = {"status": "warn", "actual": "private-marker"}
        for field, value, expected in (("checks", [*peer["checks"], warning], "rank 3.*warning"),
                                       ("all_verified", False, "rank 3"),
                                       ("gpus", reports[1]["doctor"]["gpus"], "distinct GPUs")):
            with self.subTest(field=field):
                (self.root / "doctor-3").write_text(json.dumps({**peer, field: value}))
                with self.assertRaisesRegex(ValueError, expected) as error:
                    flare_admission.verify_diagnostics(self.plan, self.root, target)
                self.assertNotIn("private-marker", str(error.exception))

    def test_readback_refuses_user_security_filter_and_writable_cache_changes(self):
        image = image_inspection()
        config = dict(Image=flare_runtime.image_reference(self.spec), User="10001:10001",
                      StopSignal="SIGTERM", StopTimeout=60)
        security = [flare_runtime.NO_NEW_PRIVILEGES, "seccomp={}"]
        host_config = dict(ReadonlyRootfs=True, CapDrop=["ALL"], SecurityOpt=security,
                           Tmpfs={flare_plan.CORE_CACHE: flare_runtime.CACHE_OPTIONS})
        cache = dict(Type="tmpfs", Destination=flare_plan.CORE_CACHE, RW=True)
        sample = dict(Name="/" + self.plan["container_name"], Id="a" * 64, Mounts=[cache],
                      Config=config, HostConfig=host_config)
        with patch.object(flare_runtime, "SECCOMP_JSON_SHA256", canonical_json_digest({})):
            self.assertEqual(flare_runtime.check_container(self.plan, 0, sample, image), [])
            # Docker can append a labeling option when sharing the host IPC namespace.
            shared = {**host_config, "IpcMode": "host", "SecurityOpt": [*security, "label=disable"]}
            reported = {**sample, "HostConfig": shared, "ProcessLabel": "", "MountLabel": ""}
            self.assertEqual(flare_runtime.check_container(self.plan, 0, reported, image), [])
            other_plan = copy.deepcopy(self.plan)
            other_plan["spec"]["recipe"]["container"]["ipc_mode"] = "private"
            with self.assertRaisesRegex(ValueError, "security options differ"):
                flare_runtime.check_container(other_plan, 0, reported, image)
            for change in ({"IpcMode": "private"}, {"SecurityOpt": [*security, "label=disable", "label=disable"]},
                           {"SecurityOpt": ["label=disable", *security]},
                           {"SecurityOpt": [*security, "label=type:other"]},
                           {"SecurityOpt": [*security, "apparmor=unconfined"]},
                           {"SecurityOpt": [security[1], "label=disable"]},
                           {"SecurityOpt": [security[0], "label=disable"]},
                           {"SecurityOpt": [security[0], "seccomp=[]", "label=disable"]}):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    flare_runtime.check_container(self.plan, 0, {**reported, "HostConfig": {**shared, **change}}, image)
            for field in ("ProcessLabel", "MountLabel"):
                with self.subTest(missing=field), self.assertRaisesRegex(ValueError, "security options differ"):
                    flare_runtime.check_container(self.plan, 0, {k: v for k, v in reported.items() if k != field}, image)
                with self.subTest(field=field), self.assertRaises(ValueError):
                    flare_runtime.check_container(self.plan, 0, {**reported, field: "unexpected"}, image)
            for field, value in (("CapDrop", []), ("ReadonlyRootfs", False), ("GroupAdd", ["root"]),
                                 ("SecurityOpt", security[1:]), ("SecurityOpt", [security[0], "seccomp=[]"]),
                                 ("Tmpfs", {}), ("Tmpfs", {flare_plan.CORE_CACHE: "rw"})):
                with self.subTest(field=field), self.assertRaises(ValueError):
                    flare_runtime.check_container(self.plan, 0, {**sample, "HostConfig": {**host_config, field: value}}, image)
            for changed in ({"Config": {**config, "User": "0:0"}}, {"Mounts": [{**cache, "Type": "bind"}]},
                            {"Mounts": [cache, cache]}, {"Name": "/another"}, {"Id": "partial"}):
                with self.subTest(changed=changed), self.assertRaises(ValueError):
                    flare_runtime.check_container(self.plan, 0, {**sample, **changed}, image)

    def test_api_refuses_another_server_an_open_api_or_a_different_model(self):
        sample = responses()
        answer = dict(status_code=200, body={"object": "text_completion", "model": self.plan["served_name"],
                                            "choices": [{"text": "4", "finish_reason": "stop"}]})
        model = sample["models"]["body"]
        for stage, bad in ((0, (200, {"status": "sleeping"})), (1, (200, model)), (1, (302, {})), (2, (401, {})),
                           (2, (200, {"data": []})), (3, (200, {**answer["body"], "model": "elsewhere"})),
                           (3, (200, {**answer["body"], "choices": []})),
                           (3, (200, {**answer["body"], "choices": [{"text": " ", "finish_reason": "stop"}]})),
                           (3, (500, {}))):
            replies = [(200, sample["health"]["body"]), (401, {}), (200, model), (200, answer["body"])]
            replies[stage] = bad
            with self.subTest(stage=stage), patch("scripts.flare_api.http.client.HTTPConnection") as http, \
                    patch.object(flare_node, "api_key", return_value="fixture") as key:
                rows = []
                for status, body in replies:
                    entry = MagicMock()
                    entry.__enter__.return_value = entry
                    entry.status = status
                    entry.read.return_value = json.dumps(body).encode()
                    rows.append(entry)
                http.return_value.getresponse.side_effect = rows
                self.assertFalse(flare_api.check(self.plan, complete=True))
                self.assertEqual(http.return_value.request.call_count, stage + 1)
                self.assertEqual(key.call_count, int(stage >= 2))

    def test_connect_card_uses_a_dedicated_client_key_on_stdin(self):
        result = dict(api_url=flare_api.endpoint(self.plan), api_auth=True, served_name=self.plan["served_name"])
        for fields in ({"engine": "flare"}, {"effective_spec": self.spec}):
            card = "\n".join(connect_card.card({**result, **fields}))
            self.assertNotIn("VLLM_API_KEY", card)
            self.assertIn("FLARE_API_KEY", card)
            self.assertIn(" -H @- ", card)
            self.assertIn("--noproxy '*'", card)

    def _diagnostic_files(self):
        reports = node_reports(flare_plan.assess(*self.inputs, ring=self.ring), self.cluster)
        for rank, report in enumerate(reports):
            (self.root / f"doctor-{rank}").write_text(json.dumps(report["doctor"]))
            (self.root / f"inspect-{rank}").write_text(json.dumps(self.inputs[-1]))

    def test_diagnostics_compare_only_known_signed_details_across_ranks(self):
        self._diagnostic_files()
        target = flare_admission.targets(self.plan, self.ring)
        saved = copy.deepcopy(self.inputs[-1])
        saved["frontend"] = {"prompt_encoder": "DEEPSEEK_V41", "tools": {"kind": "DSML"},
                             "reasoning": {"kind": "THINK_TAGS", "open": "private marker"}}
        saved["model"].update(max_sequence_tokens=131072, prefill_chunk_size=4096)
        saved["sampling_defaults"] = {"temperature": 1.0, "top_k": 20,
                                      "ranges": {"temperature": {"min": 0.7, "max": 1.0}, "top_k": None}}
        # Rank zero has no optional details. Rank two cannot confirm the parsers.
        (self.root / "inspect-1").write_text(json.dumps(saved))
        partial = dict(saved, frontend={"tools": None, "reasoning": {"kind": "UNKNOWN"}})
        (self.root / "inspect-2").write_text(json.dumps(partial))
        peer = copy.deepcopy(saved)
        peer["frontend"]["reasoning"]["open"] = "different private marker"
        (self.root / "inspect-3").write_text(json.dumps(peer))
        self.assertIsNone(flare_admission.verify_diagnostics(self.plan, self.root, target))
        for path, value in (
            ("frontend.tools.kind", "PRIVATE_TOOL"), ("frontend.reasoning.kind", "PRIVATE_REASONING"),
            ("frontend.prompt_encoder", "PRIVATE_ENCODER"), ("model.max_sequence_tokens", 65536),
            ("model.prefill_chunk_size", 8192), ("sampling_defaults.ranges.temperature.min", 0.5),
            ("sampling_defaults.top_k", 10), ("sampling_defaults.temperature", 0.8),
        ):
            with self.subTest(path=path):
                changed = copy.deepcopy(peer)
                *keys, field = path.split(".")
                row = changed
                for key in keys:
                    row = row[key]
                row[field] = value
                (self.root / "inspect-3").write_text(json.dumps(changed))
                with self.assertRaisesRegex(ValueError, "rank 3.*conflict") as error:
                    flare_admission.verify_diagnostics(self.plan, self.root, target)
                self.assertNotIn("private", str(error.exception).lower())
                self.assertNotIn(str(value), str(error.exception))

    def test_reported_sampling_defaults_must_be_valid_when_ranges_are_present(self):
        bounds = {"temperature": {"min": 0.7, "max": 1.0}}
        report = {"model": {}, "sampling_defaults": {"ranges": bounds}}
        self.assertEqual(flare_admission._inspection_facts(report, 2), {"temperature": (0.7, 1.0)})
        for value in (0.1, 1.1, True, "untrusted"):
            report["sampling_defaults"]["temperature"] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "invalid Flare temperature default"):
                flare_admission._inspection_facts(report, 2)

    def test_diagnostics_check_binding_before_parser_details_and_keep_reports_private(self):
        self._diagnostic_files()
        path = self.root / "plan"
        path.write_text(json.dumps(self.plan))
        saved = copy.deepcopy(self.inputs[-1])
        saved["frontend"] = {"tools": {"kind": ["private marker"]}}
        for envelope, expected in (("a" * 64, "signed package differs"),
                                   (saved["core"]["envelope_sha256"], "invalid Flare tools")):
            with self.subTest(expected=expected):
                saved["core"]["envelope_sha256"] = envelope
                (self.root / "inspect-1").write_text(json.dumps(saved))
                result = subprocess.run(
                    ["python3", "-B", "-m", "scripts.flare_admission", "verify", path, self.cluster.path, self.root],
                    cwd=Path(__file__).resolve().parents[1], env=self.cluster.env,
                    timeout=10, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertIn(expected, result.stderr)
                self.assertNotIn("private", result.stderr)
                self.assertNotIn(envelope, result.stderr)

    def test_diagnostics_apply_reported_prefill_floor_to_shared_tokens(self):
        self._diagnostic_files()
        self.inputs[0]["recipe"]["engine"]["kv_cache_limit"] = {
            "schema_version": 1, "mode": "shared_tokens", "tokens": 4096,
        }
        spec = flare.freeze(*self.inputs)
        facts, prepared = plan_inputs(spec, self.ring)
        facts.update(lifecycle_action="dry-run", flare_dir=str(self.root))
        plan = runtime.build_plan(spec, spec["spec_id"], facts, prepared)
        target = flare_admission.targets(plan, self.ring)
        for chunk, error in ((None, None), (4096, None), (4097, "prefill"), (True, "prefill"), (0, "prefill")):
            with self.subTest(chunk=chunk):
                saved = copy.deepcopy(self.inputs[-1])
                if chunk is not None:
                    saved["model"]["prefill_chunk_size"] = chunk
                (self.root / "inspect-3").write_text(json.dumps(saved))
                if error:
                    with self.assertRaisesRegex(ValueError, error):
                        flare_admission.verify_diagnostics(plan, self.root, target)
                else:
                    flare_admission.verify_diagnostics(plan, self.root, target)


class FlareHostPreflight(unittest.TestCase):
    def test_verified_transport_requests_matching_site_checks_without_running_images(self):
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            cluster = Fixture(directory, probes=shuffled(ring_probes(4)))
            ring = cluster.topology
            spec = flare.freeze(*inputs())
            facts, prepared = plan_inputs(spec, ring)
            plan = runtime.build_plan(spec, spec["spec_id"], dict(facts, lifecycle_action="dry-run"), prepared)
            target = flare_admission.targets(plan, ring)
            path = directory / "plan"
            path.write_text(json.dumps(plan))
            probes = {p["node_id"]: i for i, p in enumerate(cluster.probes)}
            for rank, node in enumerate(ring["nodes"]):
                site = dict(publisher_trust=True, rank_config=True, seccomp=True, snapshot_access=True)
                if not rank:
                    site["api_key"] = True
                file = directory / f"flare-{probes[node['node_id']]}.json"
                reasons = dict.fromkeys((set(site) - {"snapshot_access"}) | {"site_directory", "uid_mapping"}, "ok")
                file.write_text(json.dumps(dict(host(rank), site=site, site_reasons=reasons)))
            result = subprocess.run(["bash", "scripts/flare-preflight.sh", str(path), "hosts"],
                                    cwd=Path(__file__).resolve().parents[1], env=cluster.env, timeout=60,
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            peers = []
            for tool, args in cluster.calls():
                self.assertNotEqual(tool, "docker")
                if tool == "ssh":
                    self.assertTrue(args[-1].startswith(("python3 - ", "python3 -I -B - ", "ping -I ")))
                    if args[-1].startswith("python3 -I -B - "):
                        request = json.loads(base64.b64decode(args[-1].split()[-1]))
                        self.assertEqual(request["site"], target["ranks"][request["rank"]]["site"])
                        self.assertNotIn("public_key", request["site"])
                        peers.append(request["rank"])
            self.assertEqual(peers, [1, 2, 3])
            with self.assertRaisesRegex(ValueError, "dry run"):
                flare_admission.main("doctor", path, cluster.path, raw, "0")
