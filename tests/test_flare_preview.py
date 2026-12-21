"""Synthetic directory packages, four-node fixtures and recorded API responses only."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from release_spec import ReleaseSpecError, build_snapshot_manifest, flare, serving, verify_spec
from scripts import container_runtime, flare_preview, release_consumer
from scripts import topology_manifest as topology
from tests.support.topology_fixture import Fixture, ring_probes, shuffled


def package(*, sharded=False):
    draft = flare.example(4, 1)
    draft["source"]["image_repository"] = "example/flare"
    recipe = draft["recipe"]
    recipe["model"] = {"model_id": "example/prepared", "model_commit": "a" * 40}
    recipe["image_digest"] = "sha256:" + "b" * 64
    namespace = "example" if sharded else "local-development"
    key = list(range(32))
    profile = json.dumps([{"name": "Example", "namespace": namespace,
                           "public_key": key, "development": not sharded}]).encode()
    engine = recipe["engine"]
    engine["core"].update(core_id="c" * 64, deployment_id="tp4", model_id="example-loaded-model",
                          publisher_namespace=namespace, publisher_key_sha256=hashlib.sha256(bytes(key)).hexdigest(),
                          supported_draft_tokens=list(range(1, 8)) if sharded else [0, 5], max_concurrency=32,
                          layer_count=2, embedding_table_count=1)
    if sharded:
        engine.update(mtp_draft_tokens=7, adaptive_verification_alpha="1",
                      embedding_table_cache_bytes=22 * 1024**3)
    paths = ["model.safetensors"]
    for rank in range(4):
        if sharded or not rank:
            paths.append(f"deployments/tp4/rank-{rank}/initial-state-globals.safetensors")
        paths.extend(f"deployments/tp4/rank-{rank}/{role}.safetensors" for role in ("kernels", "graphs", "initial-state"))
        paths.extend(f"weights/tp4/rank-{rank}/{role}.safetensors" for role in ("layer-000", "layer-001", "misc"))
    tables = [f"deployments/tp4/engram-0-shard-{rank}" for rank in range(4)] if sharded else ["weights/engram-0"]
    paths.extend(f"{prefix}-{role}.safetensors" for prefix in tables for role in ("weights", "scales"))
    files = [{"path": path, "size": 10, "sha256": "d" * 64} for path in paths]
    files.append({"path": "publisher.json" if sharded else "development-publisher.json",
                  "size": len(profile), "sha256": hashlib.sha256(profile).hexdigest()})
    return draft, snapshot(files), profile


def snapshot(files):
    return build_snapshot_manifest(model_id="example/prepared", snapshot_revision="a" * 40, files=files)


def inspection(draft, manifest, profile):
    core = draft["recipe"]["engine"]["core"]
    development = json.loads(profile)[0]["development"]
    graphs = [{"kind": "speculative", "draft_tokens": 0, "draft_source": "MTP", "speculation_enabled": True}]
    for depth in core["supported_draft_tokens"]:
        if depth:
            graphs.append({**graphs[0], "draft_tokens": depth})
        else:
            graphs.append({"kind": "decode", "speculation_enabled": False})
    return {
        "core": {
            "format": "payload", "format_version": 2, "signatures_verified": True, "core_id": core["core_id"],
            "bytes": 10, "ranks": 4, "tensor_parallel": 4, "cluster": {"world": 4}, "external_repositories": [],
            "companions": [{"name": f["path"], "bytes": f["size"]} for f in manifest["files"] if "/" in f["path"]],
            "publisher": {"namespace": core["publisher_namespace"], "fingerprint": core["publisher_key_sha256"],
                          "development": development}, "path": "fixture-private-path",
        },
        "model": {"model_id": core["model_id"], "max_active": 32},
        "deployments": [{"id": "tp4", "selected": True, "tensor_parallel": 4,
                         "architecture": [12, 1], "ranks": [0, 1, 2, 3]}],
        "engram_tables": 1,
        "ranks": [{"rank": i, "architecture": [12, 1], "max_active": 32,
                   "roce": {"rank": i, "world": 4, "proxy_abi": 10 if development else 14},
                   "execution_graphs": copy.deepcopy(graphs)} for i in range(4)],
    }


def responses():
    card = {"object": "model", "id": "example-loaded-model", "root": "example-loaded-model",
            "flare": {"max_concurrency": 32, "sampling_defaults": {"temperature": 1.0},
                      "sampling_ranges": {"temperature": None}}}
    return {"health": {"status_code": 200, "body": {"status": "ok"}},
            "models": {"status_code": 200, "body": {"object": "list", "data": [card]}}}


class FlareRecipe(unittest.TestCase):
    def test_preview_never_becomes_a_catalog_spec_or_launch_plan(self):
        draft, manifest, profile = package()
        doc = flare_preview.preview(draft, manifest, profile)
        self.assertEqual(doc["kind"], "pulsar-engine-preview")
        self.assertNotIn("spec_id", doc)
        self.assertFalse(doc["launch_supported"])
        self.assertIn("publisher_trust", doc["unchecked"])
        with self.assertRaises(ReleaseSpecError):
            serving.freeze(draft, manifest)
        with self.assertRaises(ReleaseSpecError):
            verify_spec(doc)
        with self.assertRaises(ReleaseSpecError):
            serving.apply_overrides(doc, {"engine_args": []})
        with self.assertRaises(ReleaseSpecError):
            container_runtime.build_plan(doc, doc["recipe_id"], {}, {})
        with self.assertRaises(ValueError):
            container_runtime.validate_plan(doc)
        forged = {"schema_version": 2, "kind": serving.SPEC_KIND, "spec_id": doc["recipe_id"],
                  "recipe": doc["recipe"], "source": doc["source"], "state": "candidate", "review": None}
        with self.assertRaisesRegex(ReleaseSpecError, "engine"):
            serving.verify_spec(forged)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / (doc["recipe_id"] + ".json")
            path.write_text(json.dumps(doc))
            with self.assertRaises(release_consumer.SpecCatalogError):
                release_consumer.load_release(folder, doc["recipe_id"], releases_root=folder)
            with self.assertRaises(release_consumer.SpecCatalogError):
                release_consumer.load_spec_file_for_id(path, doc["recipe_id"])

    def test_id_binds_portable_inputs_and_omits_source_locator_and_observations(self):
        draft, manifest, profile = package()
        original = copy.deepcopy(draft)
        doc = flare_preview.preview(draft, manifest, profile)
        body = {key: doc[key] for key in ("schema_version", "kind", "recipe")}
        expected = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(doc["recipe_id"], expected)
        self.assertEqual(draft, original)
        draft["source"]["image_repository"] = "example/mirror"
        other = flare_preview.preview(draft, manifest, profile, responses=responses())
        self.assertEqual(other["recipe_id"], expected)
        self.assertNotEqual(other["image"], doc["image"])
        for keys, value in [
            (["image_digest"], "sha256:" + "e" * 64), (["engine", "core", "core_id"], "f" * 64),
            (["engine", "max_concurrency"], 4), (["engine", "embedding_table_cache_bytes"], 0),
            (["engine", "adaptive_verification_alpha"], "1"), (["container", "cpu_limit_nanos"], 1000000000),
        ]:
            with self.subTest(keys=keys):
                edited = copy.deepcopy(draft)
                obj = edited["recipe"]
                for key in keys[:-1]:
                    obj = obj[key]
                obj[keys[-1]] = value
                self.assertNotEqual(flare_preview.preview(edited, manifest, profile)["recipe_id"], expected)
        manifest["files"][-1]["sha256"] = "1" * 64
        with self.assertRaises(ReleaseSpecError):
            flare_preview.preview(draft, manifest, profile)
        self.assertNotEqual(flare_preview.preview(draft, snapshot(manifest["files"]), profile)["recipe_id"], expected)
        self.assertEqual(doc["recipe"]["model"]["snapshot_manifest"]["files"][-1]["sha256"], "d" * 64)

    def test_preview_without_an_image_has_no_recipe_id_and_a_partial_reference_fails(self):
        draft, manifest, profile = package()
        for field in ("image_repository", "image_digest"):
            obj = draft["source"] if field == "image_repository" else draft["recipe"]
            saved = obj[field]
            obj[field] = None
            with self.assertRaisesRegex(ReleaseSpecError, "supply both"):
                flare_preview.preview(draft, manifest, profile)
            obj[field] = saved
        draft["source"]["image_repository"] = draft["recipe"]["image_digest"] = None
        doc = flare_preview.preview(draft, manifest, profile)
        self.assertIsNone(doc["recipe_id"])
        self.assertIsNone(doc["image"])
        self.assertFalse(doc["launch_supported"])
        self.assertEqual(len(doc["ranks"]), 4)
        with self.assertRaises(ReleaseSpecError):
            serving.freeze(draft, manifest)

    def test_incomplete_or_wrong_package_is_refused(self):
        for sharded in (False, True):
            draft, manifest, profile = package(sharded=sharded)
            for item in manifest["files"]:
                with self.subTest(path=item["path"]):
                    files = [f for f in manifest["files"] if f != item]
                    with self.assertRaises(ReleaseSpecError):
                        flare.compile_recipe(draft, snapshot(files), profile)
            empty = copy.deepcopy(manifest["files"])
            empty[0]["size"] = 0
            with self.assertRaises(ReleaseSpecError):
                flare.compile_recipe(draft, snapshot(empty), profile)
            draft["recipe"]["model"]["model_commit"] = "e" * 40
            with self.assertRaisesRegex(ReleaseSpecError, "selected model commit"):
                flare.compile_recipe(draft, manifest, profile)

    def test_profile_must_match_both_the_manifest_and_the_expected_signer(self):
        draft, manifest, profile = package()
        with self.assertRaisesRegex(ReleaseSpecError, "profile bytes"):
            flare.compile_recipe(draft, manifest, profile + b"\n")
        for change in ({"namespace": "other"}, {"name": ""}, {"name": "a" * 257},
                       {"development": False}, {"development": 1},
                       {"public_key": [True] * 32}, {"public_key": [0] * 32}, {"public_key": [0] * 31}):
            with self.subTest(change=change):
                altered = json.dumps([{**json.loads(profile)[0], **change}]).encode()
                files = copy.deepcopy(manifest["files"])
                next(x for x in files if x["path"] == "development-publisher.json").update(
                    size=len(altered), sha256=hashlib.sha256(altered).hexdigest())
                with self.assertRaises(ReleaseSpecError):
                    flare.compile_recipe(draft, snapshot(files), altered)

    def test_signed_model_name_keeps_portable_components_and_total_length_limit(self):
        draft, manifest, profile = package()
        core = draft["recipe"]["engine"]["core"]
        for name in ("m" * 256, "a/" + "m" * 254):
            core["model_id"] = name
            flare.compile_recipe(draft, manifest, profile)
        for name in ("a/" + "m" * 255, "m" * 257, "/name", "owner/", "a//b", "a/b/c",
                     "../name", "owner/..", "owner/.", "owner/-arg", "-flag/name", "owner/a b",
                     "owner/a:b", "owner/a@b", "owner/a%2Fb", "owner/a\\b", "owner/a\nb"):
            core["model_id"] = name
            with self.subTest(name=name), self.assertRaisesRegex(ReleaseSpecError, "core.model_id"):
                flare.compile_recipe(draft, manifest, profile)
        core.update(model_id="owner/name", deployment_id="owner/name")
        with self.assertRaisesRegex(ReleaseSpecError, "core.deployment_id"):
            flare.compile_recipe(draft, manifest, profile)

    def test_closed_inputs_exclude_vllm_options_site_bindings_and_unsupported_geometry(self):
        for key, value in [
            ("engine_args", ["--rank", "3"]), ("container_env", ["NCCL_IB_DISABLE=1"]),
            ("image_digest", "example/flare:latest"), ("engine.config", "/fixture"),
            ("engine.name", "other"), ("engine.version", "latest"), ("engine.transport", "chain"),
            ("engine.relay", "hairpin"), ("engine.transport", "--hosts"), ("engine.relay", "proxy --rank 0"),
            ("engine.trust", True), ("engine.core.publisher_key_sha256", None),
            ("engine.core.deployment_id", "../other"), ("engine.core.model_id", "--flag"),
            ("engine.core.core_id", "a" * 63), ("engine.core.supported_draft_tokens", [False, 5]),
            ("engine.core.supported_draft_tokens", [0, 5, 2**32]), ("engine.core.layer_count", 1),
            ("engine.core.supported_draft_tokens", [5, 0]), ("engine.core.supported_draft_tokens", [5, 5]),
            ("engine.max_concurrency", 33), ("engine.max_concurrency", True), ("engine.max_concurrency", 0),
            ("engine.mtp_draft_tokens", 3), ("engine.mtp_draft_tokens", True),
            ("engine.adaptive_verification_alpha", "1.0"), ("engine.adaptive_verification_alpha", "NaN"),
            ("engine.adaptive_verification_alpha", 0.75), ("engine.adaptive_verification_alpha", "0"),
            ("engine.embedding_table_cache_bytes", -1), ("engine.embedding_table_cache_bytes", 2**64),
            ("engine.embedding_table_cache_bytes", 2**53 + 1),
            ("geometry.platform_id", "other"), ("geometry.tp", 2), ("container.devices", []),
            ("container.network_mode", "bridge"), ("container.restart_policy", "always"),
            ("container.ulimits.memlock.soft", 1),
        ]:
            with self.subTest(key=key, value=value):
                draft, manifest, profile = package()
                obj = draft["recipe"]
                *parents, field = key.split(".")
                for parent in parents:
                    obj = obj[parent]
                obj[field] = value
                with self.assertRaises(ReleaseSpecError):
                    flare.compile_recipe(draft, manifest, profile)

    def test_rank_arguments_and_mounts_keep_trust_separate_from_profiles(self):
        for sharded in (False, True):
            draft, manifest, profile = package(sharded=sharded)
            doc = flare_preview.preview(draft, manifest, profile)
            self.assertEqual(doc["image"], "example/flare@sha256:" + "b" * 64)
            self.assertIsNone(doc["api_sample"])
            self.assertIsNone(doc["inspection"])
            self.assertEqual(doc["runtime_requirements"]["platform"], "linux/arm64")
            self.assertIn("io_uring_setup", doc["runtime_requirements"]["seccomp_syscalls"])
            self.assertEqual([r["role"] for r in doc["ranks"]], ["api", "peer", "peer", "peer"])
            for index, row in enumerate(doc["ranks"]):
                args, mounts = row["argv"], row["read_only_mount_targets"]
                def option(flag):
                    self.assertEqual(args.count(flag), 1)
                    return args[args.index(flag) + 1]
                self.assertEqual(args[0], "/usr/local/bin/flare")
                self.assertEqual(option("--rank"), str(index))
                self.assertEqual(option("--rendezvous"), "<rank-0-control-ip>:29800")
                self.assertEqual(option("--deployment"), "tp4")
                self.assertEqual(option("--tensor-parallel"), "4")
                self.assertEqual(option("--gpus"), "0")
                self.assertEqual(option("--max-concurrency"), "32")
                self.assertEqual(option("--kv-cache-limit"), "memory")
                self.assertEqual(option("--mtp-draft-tokens"), "7" if sharded else "5")
                self.assertEqual(option("--mtp-adaptive-verification-alpha"), "1" if sharded else "0.75")
                self.assertEqual(option("--embedding-table-storage"), "disk")
                self.assertEqual(option("--embedding-table-cache-size"), str((22 if sharded else 1) * 1024**3))
                self.assertEqual(option("--config"), mounts["rank_config"])
                self.assertIsNone(row["rank_config_toml"])
                self.assertEqual(option("--trust-store"), mounts["site_trust_store"])
                root = mounts["local_snapshot"]
                self.assertIn(manifest["manifest_id"], root)
                self.assertEqual(option("run"), root + "/model.safetensors")
                self.assertEqual(option("--publisher-keys"), root + "/" + doc["publisher_profile"])
                self.assertFalse(option("--trust-store").startswith(root))
                for flag in ("--verify-weights", "--prestaged", "--roce-ring", "--roce-proxy",
                             "--mtp-adaptive-verification", "--embedding-table-resident-scales"):
                    self.assertEqual(args.count(flag), 1)
                self.assertFalse(any(flag.startswith("--dangerously-") for flag in args))
                self.assertNotIn("--hosts", args)
                self.assertNotIn("--offline", args)
                for flag in ("--host", "--port", "--served-model-name", "--no-advertise", "--api-key-file"):
                    self.assertEqual(flag in args, index == 0)
                self.assertEqual("site_api_key" in mounts, index == 0)
                if not index:
                    self.assertEqual(option("--api-key-file"), mounts["site_api_key"])
                    self.assertEqual(option("--served-model-name"), "example-loaded-model")

    def test_inspection_checks_the_selected_core_and_each_rank_without_changing_identity(self):
        for sharded in (False, True):
            sample = package(sharded=sharded)
            original = flare_preview.preview(*sample)
            report = inspection(*sample)
            checked = flare_preview.preview(*sample, inspection=report)
            self.assertEqual(checked["recipe_id"], original["recipe_id"])
            self.assertEqual(checked["inspection"], {"matches": True, "proxy_abi": 14 if sharded else 10})
            self.assertIn("core_signature", checked["unchecked"])
            self.assertNotIn("fixture-private-path", json.dumps(checked))
            incomplete = copy.deepcopy(report)
            companions = incomplete["core"]["companions"]
            initializers = [item for item in companions if item["name"].endswith("initial-state-globals.safetensors")]
            for row in initializers:
                companions.remove(row)
            with self.assertRaisesRegex(ReleaseSpecError, "companion"):
                flare_preview.preview(*sample, inspection=incomplete)
            for rank in range(4):
                with self.subTest(rank=rank, sharded=sharded):
                    missing = copy.deepcopy(report)
                    missing["ranks"][rank]["execution_graphs"].pop()
                    with self.assertRaisesRegex(ReleaseSpecError, "depth"):
                        flare_preview.preview(*sample, inspection=missing)

    def test_inspection_rejects_inconsistent_and_incomplete_reports(self):
        sample = package()
        original = inspection(*sample)
        companions = original["core"]["companions"]
        for field, value in [
            ("core", []), ("core.format_version", 1), ("core.signatures_verified", 1),
            ("core.signatures_verified", False), ("core.core_id", "a" * 64), ("core.bytes", 11),
            ("core.companions", companions[:-1]), ("core.companions", companions + companions[:1]),
            ("core.companions.1.name", "../outside"), ("core.companions.1.bytes", 11),
            ("core.external_repositories", [{}]), ("core.cluster.world", 3), ("core.publisher.development", False),
            ("core.publisher.fingerprint", "b" * 64), ("model.model_id", "other"), ("model.max_active", 4),
            ("deployments.0.selected", False), ("deployments.0.id", "another"), ("deployments.0.tensor_parallel", 2),
            ("deployments.0.ranks", [False, True, 2, 3]), ("deployments", original["deployments"] * 2),
            ("engram_tables", True), ("ranks", original["ranks"][:-1]), ("ranks.2.rank", 1),
            ("ranks.3.architecture", [12, 0]), ("ranks.3.roce.proxy_abi", 14), ("ranks.0.roce.proxy_abi", 13),
            ("ranks.0.roce", None), ("ranks.1.roce.rank", True), ("ranks.2.max_active", 8),
            ("ranks.2.execution_graphs", None), ("ranks.2.execution_graphs.1.kind", "prefill"),
            ("ranks.2.execution_graphs.2.draft_source", "other"), ("ranks.3.execution_graphs.2.draft_tokens", 4),
            ("ranks.2.execution_graphs.2.speculation_enabled", False),
        ]:
            with self.subTest(field=field):
                report = copy.deepcopy(original)
                obj = report
                *parents, key = field.split(".")
                for parent in parents:
                    obj = obj[int(parent) if parent.isdigit() else parent]
                obj[key] = value
                with self.assertRaises(ReleaseSpecError):
                    flare_preview.preview(*sample, inspection=report)

    def test_inspection_excludes_other_deployments_and_rejects_extra_companions(self):
        draft, manifest, profile = package(sharded=True)
        report = inspection(draft, manifest, profile)
        other = "deployments/another/rank-0/initial-state.safetensors"
        manifest = snapshot(manifest["files"] + [{"path": other, "size": 10, "sha256": "b" * 64}])
        report["deployments"].append({"id": "another", "selected": False})
        doc = flare_preview.preview(draft, manifest, profile, inspection=report)
        self.assertTrue(doc["inspection"]["matches"])
        for path in [other, "deployments/tp4/rank-1/initial-state-globals.safetensors"]:
            with self.subTest(path=path):
                altered = copy.deepcopy(report)
                rows = altered["core"]["companions"]
                if path == other:
                    rows.append({"name": path, "bytes": 10})
                else:
                    rows.remove(next(row for row in rows if row["name"] == path))
                with self.assertRaisesRegex(ReleaseSpecError, "companion"):
                    flare_preview.preview(draft, manifest, profile, inspection=altered)

    def test_non_speculative_mode_must_be_declared(self):
        for sharded in (False, True):
            draft, manifest, profile = package(sharded=sharded)
            engine = draft["recipe"]["engine"]
            engine["mtp_draft_tokens"] = 0
            with self.assertRaises(ReleaseSpecError):
                flare_preview.preview(draft, manifest, profile)
            engine["adaptive_verification_alpha"] = None
            if sharded:
                with self.assertRaises(ReleaseSpecError):
                    flare_preview.preview(draft, manifest, profile)
            else:
                for rank in flare_preview.preview(draft, manifest, profile)["ranks"]:
                    self.assertNotIn("--mtp-adaptive-verification", rank["argv"])
                    self.assertNotIn("--mtp-adaptive-verification-alpha", rank["argv"])
                    self.assertEqual(rank["argv"][rank["argv"].index("--mtp-draft-tokens") + 1], "0")


class FlarePreview(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        probes = ring_probes(4)
        for index, probe in enumerate(probes):
            for adapter in probe["rdma"]:
                adapter["hca"] += f"n{index}"
        self.cluster = Fixture(self.root, probes=shuffled(probes))
        self.package = package()
        draft, manifest, profile = self.package
        self.write("draft.json", draft)
        self.write("manifest.json", manifest)
        (self.root / "profile.json").write_bytes(profile)
        self.command = ("spec", "preview", "--draft", "draft.json", "--manifest", "manifest.json",
                        "--publisher", "profile.json")

    def write(self, name, obj):
        (self.root / name).write_text(json.dumps(obj))

    def cli(self, *args, status=0):
        result = self.cluster.run(*args, "--json", cwd=self.root)
        self.assertEqual(result.returncode, status, result.stderr + result.stdout[:400])
        self.assertNotIn("Traceback", result.stderr)
        document = json.loads(result.stdout)
        self.assertEqual(document["ok"], status == 0)
        return document["result"] if not status else document["error"]

    def test_public_contract_and_unmodified_vllm_example(self):
        contract = self.cli("contract")
        self.assertIn("spec.preview", contract["operations"])
        self.assertEqual(contract["engine_previews"]["flare"]["version"], "0.7.4")
        self.assertFalse(contract["engine_previews"]["flare"]["launch_supported"])
        self.assertEqual(contract["spec_schema_versions"], [2, 3])
        self.assertEqual(contract["operation_outputs"]["spec.preview"], {"form": "envelope", "kind": None})
        self.assertEqual(self.cli("spec", "example", "--nodes", "4"), serving.example(4))
        self.assertEqual(self.cli("spec", "example", "--nodes", "4", "--engine", "flare"), flare.example(4, 1))
        for args in ((), ("--nodes", "1"), ("--nodes", "4", "--schema-version", "2")):
            self.assertEqual(self.cli("spec", "example", "--engine", "flare", *args, status=2)["code"], "invalid_spec")

    def test_cli_with_saved_ring_is_local_deterministic_and_read_only(self):
        self.cluster.env.update(COLUMNS="44", API_KEY="synthetic-private-marker", VLLM_API_KEY="ignored-input")
        self.write("sample.json", responses())
        self.write("inspect.json", inspection(*self.package))
        args = (*self.command, "--topology", "topology.json", "--responses", "sample.json", "--inspection", "inspect.json")
        unbound = self.cli(*self.command)
        doc = self.cli(*args)
        self.assertEqual(doc, self.cli(*args))
        self.assertEqual(doc["recipe_id"], unbound["recipe_id"])
        self.assertEqual(doc["topology_id"], self.cluster.topology["topology_id"])
        self.assertTrue(doc["api_sample"]["matches"])
        self.assertTrue(doc["inspection"]["matches"])
        self.assertNotIn("synthetic-private-marker", json.dumps(doc))
        self.assertNotIn("ignored-input", json.dumps(doc))
        self.assertNotIn("ssh_host_keys", json.dumps(doc))
        self.assertNotIn("public_key", json.dumps(doc))
        for row in doc["ranks"]:
            self.assertIn(self.cluster.topology["nodes"][0]["control"]["ip"] + ":29800", row["argv"])
            node = self.cluster.topology["nodes"][row["rank"]]
            devices = sorted(item["hca"] for item in node["rdma"])
            self.assertEqual(row["rank_config_toml"], "[roce]\ndevices = " + json.dumps(devices) + "\n")
        human = self.cluster.run(*args, cwd=self.root)
        self.assertEqual(human.returncode, 0, human.stderr)
        self.assertLessEqual(max(map(len, human.stdout.splitlines())), 44)
        self.assertIn("offline", human.stdout)
        self.assertNotIn("synthetic-private-marker", human.stdout)
        self.assertFalse(self.cluster.calls())

    def test_document_help_uses_the_public_command_at_narrow_width(self):
        for width in (32, 44):
            self.cluster.env.update(COLUMNS=str(width))
            for command in ("example", "preview"):
                result = self.cluster.run("spec", command, "--help", "--json", cwd=self.root)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(result.stdout.startswith("usage: pulsar spec " + command), result.stdout)
                self.assertLessEqual(max(map(len, result.stdout.splitlines())), width)
        self.assertFalse(self.cluster.calls())

    def test_cli_refuses_wrong_modes_and_invalid_inputs_before_host_actions(self):
        doc = self.cli(*self.command)
        self.write("preview.json", doc)
        self.cli("spec", "freeze", "--draft", "draft.json", "--manifest", "manifest.json", status=2)
        self.cli("spec", "verify", "--file", "preview.json", status=2)
        self.cli("spec", "show", "--file", "preview.json", "--historical", status=2)
        self.cli("spec", "compare", "--before", "preview.json", "--after", "preview.json", status=2)
        self.cli("guarded", "validate", "--spec-file", "preview.json", status=2)
        error = self.cli("start", doc["recipe_id"], "--spec-file", "preview.json", "--dry-run", status=1)
        self.assertEqual(error["code"], "prerequisite_failed")
        self.assertEqual(error["checks"], [])
        self.assertIn("offline preview", error["message"])
        self.assertFalse(self.cluster.calls())
        self.assertEqual(self.cli(*self.command, "--responses", "absent.json", status=2)["code"], "file_error")
        self.cli(*self.command, "--rank", "1", status=2)
        self.write("malformed.json", {"nodes": [None], "schema_version": 2, "links": [], "validation": {}})
        self.cli(*self.command, "--topology", "malformed.json", status=2)
        self.write("bad-api.json", {"health": None})
        self.cli(*self.command, "--responses", "bad-api.json", status=2)
        self.write("null.json", None)
        for option in ("--responses", "--topology", "--inspection"):
            self.cli(*self.command, option, "null.json", status=2)
        report = inspection(*self.package)
        report["ranks"][1].pop("execution_graphs")
        self.write("bad-inspection.json", report)
        error = self.cli(*self.command, "--inspection", "bad-inspection.json", status=2)
        self.assertIn("execution_graphs", error["message"])
        self.assertNotIn("fixture-private-path", json.dumps(error))
        (self.root / "link.json").symlink_to(self.root / "profile.json")
        self.cli(*self.command[:-1], "link.json", status=2)
        self.assertFalse(self.cluster.calls())

    def test_cabling_must_be_verified_and_match_each_nodes_adapters(self):
        for failure in ("unverified", "no-trust", "wrong-cable", "missing-rail", "wrong-device", "ipv6",
                        "rank-type", "wrong-link-type", "ipv6-rail", "repeated-device"):
            ring = copy.deepcopy(self.cluster.topology)
            if failure == "unverified":
                ring["validation"]["connectivity_verified"] = False
            if failure == "no-trust":
                ring["validation"]["ssh_identity_enrolled"] = False
            if failure == "wrong-cable":
                ring["links"][-1]["ranks"] = [1, 3]
            if failure == "missing-rail":
                ring["links"][0]["rails"].pop()
                ring["validation"]["min_rails_per_pair"] = 1
            if failure == "wrong-device":
                ring["links"][0]["rails"][0]["a"]["hca"] = "other"
            if failure == "ipv6":
                ring["nodes"][2]["control"]["ip"] = "::1"
            if failure == "rank-type":
                ring["nodes"][1]["rank"] = True
            if failure == "wrong-link-type":
                ring["links"][0]["ranks"][0] = False
            if failure in ("ipv6-rail", "repeated-device"):
                cable = ring["links"][0]
                a, b = (ring["nodes"][i] for i in cable["ranks"])
                for side, node, host in (("a", a, 1), ("b", b, 2)):
                    adapter = next(d for d in node["rdma"] if d["hca"] == cable["rails"][0][side]["hca"])
                    if failure == "ipv6-rail":
                        adapter["cidrs"] = [f"2001:db8::{host}/64"]
                    else:
                        adapter["hca"] = cable["rails"][1][side]["hca"]
                cable["rails"] = topology.rails_between(a, b)
                topology.validate_manifest({**ring, "topology_id": topology.topology_digest(ring)},
                                           require_verified=True, require_ssh_trust=True)
            ring["topology_id"] = topology.topology_digest(ring)
            with self.subTest(failure=failure), self.assertRaises(ValueError):
                flare_preview.preview(*self.package, ring=ring)

    def test_api_checks_awake_status_exact_model_and_concurrency(self):
        ok = flare_preview.preview(*self.package, responses=responses())["api_sample"]
        self.assertEqual(ok, {"matches": True, "failures": [], "fixed_temperature": 1.0})
        for field, value, reason in [
            ("health.body.status", "sleeping", "health_not_awake"), ("health.status_code", 503, "health_not_awake"),
            ("health.body", None, "health_not_awake"), ("models.status_code", 401, "invalid_model_list"),
            ("models.body.data", [], "invalid_model_list"), ("models.body.data.0.root", "stock", "model_mismatch"),
            ("models.body.data.0.id", "stock", "model_mismatch"),
            ("models.body.data.0.flare.max_concurrency", 4, "concurrency_mismatch"),
            ("models.body.data.0.flare", None, "invalid_sampling_metadata"),
            ("models.body.data.0.flare.sampling_defaults.temperature", True, "invalid_sampling_metadata"),
            ("models.body.data.0.flare.sampling_ranges.temperature", {}, "invalid_sampling_metadata"),
        ]:
            with self.subTest(field=field):
                sample = responses()
                obj = sample
                *keys, last = field.split(".")
                for key in keys:
                    obj = obj[int(key) if key.isdigit() else key]
                obj[last] = value
                report = flare_preview.preview(*self.package, responses=sample)["api_sample"]
                self.assertFalse(report["matches"])
                self.assertIn(reason, report["failures"])
        sample = responses()
        sample["health"]["body"]["status"] = "sleeping"
        self.write("sleeping.json", sample)
        report = self.cli(*self.command, "--responses", "sleeping.json")["api_sample"]
        self.assertFalse(report["matches"])
        self.assertEqual(report["failures"], ["health_not_awake"])
        human = self.cluster.run(*self.command, "--responses", "sleeping.json", cwd=self.root)
        self.assertEqual(human.returncode, 1)
        self.assertIn("awake service", " ".join(human.stdout.split()))
        self.assertFalse(self.cluster.calls())
