"""Local Flare plans use synthetic packages, saved reports and no host actions."""
import copy
import hashlib
import ipaddress
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from release_spec import ReleaseSpecError, flare, flare_requirements as requirements, serving
from release_spec.normalize import canonical_json_digest
from scripts import container_runtime, flare_plan, flare_preview, flare_runtime, integration_contract, release_consumer
from scripts import topology_manifest as topology
from tests.support.topology_fixture import Fixture, ring_probes, shuffled
from tests.test_flare_preview import package, inspection, snapshot


def inputs(sharded=False, *, version="0.7.4"):
    draft, manifest, publisher = package(sharded=sharded)
    draft["recipe"]["engine"]["version"] = version
    if version == "0.7.7":
        draft["recipe"]["engine"]["adaptive_verification_alpha"] = None
        draft["recipe"]["image_digest"] = "sha256:" + "7" * 64
    saved = inspection(draft, manifest, publisher)
    saved["core"]["envelope_sha256"] = "e" * 64
    saved["core"]["publisher"]["name"] = "Example"
    saved["engram"] = {"tables": [{"shards": 4 if sharded else 0, "scale_bytes": 4}]}
    for rank in saved["ranks"]:
        rank.update(device_bytes=100 + rank["rank"], mapped_host_bytes=5)
    return draft, manifest, publisher, saved


def image_inspection(digest="sha256:" + "b" * 64):
    return {
        "Os": "linux", "Architecture": "arm64", "Id": "sha256:" + "a" * 64,
        "RepoDigests": ["example/flare@" + digest], "Descriptor": {"digest": digest},
        "Config": {"User": "flare", "Entrypoint": ["/usr/local/bin/flare"], "Cmd": ["--help"],
                   "Env": ["PRIVATE=do-not-echo"]},
    }


def node_reports(plan, cluster):
    reports = copy.deepcopy(plan["preflight"]["node_report_templates"])
    probes = {p["node_id"]: p for p in cluster.probes}
    for row, report in zip(plan["ranks"], reports, strict=True):
        report.update(observed_at="2026-01-01T00:00:00Z", probe=copy.deepcopy(probes[report["node_id"]]),
                      image=[image_inspection()], mem_available_bytes=100 * 1024**3)
        rails = row["placement"]["rails"]
        actual = ", ".join(f"{r['hca']} ({r['netdev']}, {r['ip']}/{r['prefix']}, MTU 1500)" for r in reversed(rails))
        report["doctor"] = {
            "gpus": [{"name": "NVIDIA GB10", "index": 0, "uuid": f"private-gpu-{row['rank']}"}],
            "platform": "linux", "interconnect": "single_gpu", "pcie_tp_checks_required": False,
            "checks": [{"id": "pcie.interconnect", "status": "not_applicable"},
                       {"id": "spark.cx7", "status": "pass", "actual": actual}],
            "ok": True, "all_verified": True,
        }
        report["snapshot"].update(manifest_id=plan["snapshot_manifest_id"], model_commit=plan["model_commit"],
                                  file_count=plan["snapshot_file_count"], total_bytes=plan["snapshot_bytes_per_node"],
                                  verification="sha256", filesystem="ext4", local=True, readable=True,
                                  signatures_verified=True, envelope_sha256=plan["envelope_sha256"])
        report["runtime"].update(uid=10001, gid=10001, memlock_soft=-1, memlock_hard=-1, core_cache_writable=True,
                                 config_sha256=row["rank_config_sha256"], cuda_driver_access=True, rdma_access=True,
                                 seccomp_sha256=plan["runtime"]["seccomp_sha256"],
                                 io_uring_setup=True, io_uring_register=True, io_uring_enter=True, disk_read=True)
        report["trust"].update(terms_accepted=True, store_readable=True, trusted_entry={
            "name": "Example", "namespace": plan["core"]["publisher_namespace"],
            "public_key": bytes(range(32)).hex(), "fingerprint": plan["core"]["publisher_key_sha256"],
            "identity": "profile" if plan["core"]["publisher_namespace"] == "local-development" else "huggingface.co",
        })
        report["service"] = dict.fromkeys(report["service"], True)
    return reports


def outcomes(document):
    return {(check["rank"], check["id"]): check["outcome"] for check in document["preflight"]["checks"]}


class FlarePlan(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        probes = ring_probes(4)
        for i, probe in enumerate(probes):
            for item in probe["rdma"]:
                item["hca"] += f"n{i}"
        self.cluster = Fixture(self.root, probes=shuffled(probes))
        self.addCleanup(lambda: self.assertEqual(self.cluster.calls(), []))
        self.inputs = inputs()
        self.filter = b"synthetic test filter"
        self.ring = self.cluster.topology
        # Use a tiny test file for positive checks. A separate test pins the upstream digest.
        pin = patch.object(flare_plan, "SECCOMP_SHA256", hashlib.sha256(self.filter).hexdigest())
        self.addCleanup(pin.stop)
        pin.start()
        self.base = self.assess()
        self.reports = node_reports(self.base, self.cluster)

    def assess(self, reports=(), **options):
        arguments = dict(image=image_inspection(), ring=self.ring, seccomp=self.filter, reports=reports)
        arguments.update(options)
        return flare_plan.assess(*self.inputs, **arguments)

    def test_077_binds_image_version_arguments_and_memory_on_all_ranks(self):
        from tests.test_flare_runtime import plan_inputs

        for sharded in (False, True):
            data = inputs(sharded, version="0.7.7")
            spec = flare.freeze(*data)
            digest = spec["recipe"]["image_digest"]
            original = flare.freeze(*inputs(sharded))
            self.assertNotEqual(spec["spec_id"], original["spec_id"])
            self.assertEqual(spec["recipe"]["package"], original["recipe"]["package"])
            preview = flare_preview.preview(*data[:3], ring=self.ring)
            plan = flare_plan.compile_plan(*data, ring=self.ring)
            frozen = flare_plan.compile_frozen(spec, self.ring, api_port=8000)
            self.assertEqual(plan["engine_version"], "0.7.7")
            self.assertEqual(frozen["engine_version"], "0.7.7")
            self.assertEqual(plan["image"], "example/flare@" + digest)
            facts, prepared = plan_inputs(spec, self.ring)
            launch = container_runtime.build_plan(spec, spec["spec_id"], facts, prepared)
            for i in range(4):
                compiled = plan["ranks"][i]
                args = compiled["argv"]
                self.assertEqual(args, preview["ranks"][i]["argv"] + ["--core-cache", flare_plan.CORE_CACHE])
                self.assertEqual(args, frozen["ranks"][i]["argv"])
                self.assertEqual(compiled["placement"], frozen["ranks"][i]["placement"])
                self.assertEqual(compiled["read_only_mount_targets"], frozen["ranks"][i]["read_only_mount_targets"])
                self.assertEqual(compiled["memory"]["subtotal_bytes"], spec["recipe"]["package"]["memory_subtotals"][i])
                self.assertEqual(args[args.index("--rank") + 1], str(i))
                self.assertEqual(args[args.index("--embedding-table-storage") + 1], "disk")
                self.assertEqual(args[args.index("--kv-cache-limit") + 1], "memory")
                self.assertEqual(args[args.index("--mtp-draft-tokens") + 1], "7" if sharded else "5")
                self.assertIn("--roce-proxy", args)
                self.assertIn("--no-scheduler-cost-cache", args)
                self.assertIn("--mtp-adaptive-verification", args)
                self.assertNotIn("--mtp-adaptive-verification-alpha", args)
                cmd = container_runtime.docker_argv(launch, i, include_secrets=False)
                self.assertEqual(cmd[cmd.index(plan["image"]) + 1:], args[1:] + ["--offline"])

    def test_077_rejects_retired_options_wrong_images_and_unsupported_versions(self):
        draft, *rest = inputs(version="0.7.7")
        engine = draft["recipe"]["engine"]
        for version in ("0.7.5", "0.7.6", "0.7.8", "latest", None, False):
            with self.subTest(version=version), self.assertRaisesRegex(ReleaseSpecError, "engine.version"):
                engine["version"] = version
                flare.freeze(draft, *rest)
        engine["version"] = "0.7.7"
        for depth in (0, 5):
            engine.update(mtp_draft_tokens=depth, adaptive_verification_alpha="1")
            with self.assertRaisesRegex(ReleaseSpecError, "adaptive_verification_alpha"):
                flare.freeze(draft, *rest)
        engine.update(mtp_draft_tokens=0, adaptive_verification_alpha=None)
        plain = flare.freeze(draft, *rest)
        old = copy.deepcopy(plain["recipe"])
        old["engine"]["version"] = "0.7.4"
        self.assertNotEqual(plain["spec_id"], serving.spec_id(old))
        for row in flare_plan.compile_plan(draft, *rest)["ranks"]:
            self.assertNotIn("--mtp-adaptive-verification", row["argv"])
            self.assertNotIn("--mtp-adaptive-verification-alpha", row["argv"])
        self.assertEqual(len(flare.IMAGES_0_7_4), 2)
        for digest in flare.IMAGES_0_7_4:
            draft["recipe"]["image_digest"] = digest
            with self.assertRaisesRegex(ReleaseSpecError, "image_digest"):
                flare.freeze(draft, *rest)
            changed = dict(plain["recipe"], image_digest=digest)
            with self.assertRaisesRegex(ReleaseSpecError, "image_digest"):
                serving.verify_spec(dict(plain, recipe=changed, spec_id=serving.spec_id(changed)))

    def test_077_saved_reports_stay_bound_and_warnings_block(self):
        self.inputs = inputs(version="0.7.7")
        image = image_inspection(self.inputs[0]["recipe"]["image_digest"])
        plan = self.assess(image=image)
        self.assertNotEqual(plan["plan_id"], self.base["plan_id"])
        with self.assertRaisesRegex(ReleaseSpecError, "plan_id"):
            self.assess(self.reports, image=image)
        reports = node_reports(plan, self.cluster)
        for report in reports:
            report["image"] = [image]
        self.assertTrue(self.assess(reports, image=image)["preflight"]["offline_checks_passed"])
        reports[3]["doctor"]["checks"][1]["status"] = "warn"
        failed = self.assess(reports, seccomp=b"wrong filter")
        check, = [c for c in failed["preflight"]["checks"] if c["id"] == "doctor" and c["rank"] == 3]
        self.assertIn("warning", check["message"])
        for key in ((3, "doctor"), (None, "image"), (None, "seccomp")):
            self.assertEqual(outcomes(failed)[key], "fail")
        self.assertFalse(failed["preflight"]["offline_checks_passed"])

    def test_077_requires_per_rank_layers_and_consistent_inspection(self):
        draft, manifest, profile, saved = inputs(sharded=True, version="0.7.7")
        for path, value in (
            (("core", "companions"), saved["core"]["companions"][:-1]),
            (("core", "publisher", "fingerprint"), "f" * 64),
            (("ranks", 2, "architecture"), [12, 0]),
            (("ranks", 3, "roce", "rank"), 2),
            (("ranks", 0, "execution_graphs"), []),
        ):
            altered = copy.deepcopy(saved)
            row = altered
            for key in path[:-1]:
                row = row[key]
            row[path[-1]] = value
            with self.subTest(path=path), self.assertRaises(ReleaseSpecError):
                flare.freeze(draft, manifest, profile, altered)
        with self.assertRaisesRegex(ReleaseSpecError, "profile bytes"):
            flare.freeze(draft, manifest, profile + b" ", saved)
        files = [row for row in manifest["files"] if "/layer-" not in row["path"]]
        files.append(dict(path="weights/shard-00/engram-0-weights.safetensors", size=10, sha256="c" * 64))
        with self.assertRaisesRegex(ReleaseSpecError, "missing or empty Flare payload"):
            flare.compile_recipe(draft, snapshot(files), profile)

    def test_shared_requirements_preserve_existing_spec_and_plan_ids(self):
        from tests.test_flare_runtime import plan_inputs

        # These synthetic identities predate the shared requirements module.
        spec = flare.freeze(*self.inputs)
        self.assertEqual(self.base["recipe_id"], "8541856106f8df3ba25d146e878ae6cbfff7dc541767cfa8152a7d79bec61cc5")
        self.assertEqual(spec["spec_id"], "54d5e5e78ddcd4d6538b1abaf179d682eafa732d911d9191c97394149034694f")
        self.assertEqual(self.base["plan_id"], "0533e243072f278e4241b6913e5f9b18c8e81b0ab868eed26602ea2b1d9b0d1a")
        frozen = flare_plan.compile_frozen(spec, self.ring, api_port=8000)
        self.assertEqual(canonical_json_digest(frozen), "8f2b6aa8402701f88ef168d8a7ffade09ea88368392bf531a545846ed1431e7e")
        facts, prepared = plan_inputs(spec, self.ring)
        plan = container_runtime.build_plan(spec, spec["spec_id"], facts, prepared)
        self.assertEqual(plan["plan_id"], "19a9a46d09b94628b856b1731b91fff99c5eaa9c0c3ac72402fdf86eeb526590")
        self.assertEqual(plan["flare_dir"], requirements.SITE_DIR)
        facts["flare_dir"] = ""
        self.assertEqual(container_runtime.build_plan(spec, spec["spec_id"], facts, prepared), plan)
        facts["flare_dir"] = "/alternate/site"
        changed = container_runtime.build_plan(spec, spec["spec_id"], facts, prepared)
        self.assertEqual(changed["spec_id"], spec["spec_id"])
        self.assertNotEqual(changed["plan_id"], plan["plan_id"])
        self.assertEqual(changed["flare_dir"], requirements.site_directory(facts["flare_dir"]))

    def test_preview_plan_container_and_contract_agree_on_execution_requirements(self):
        from model_library import flare_access

        preview = flare_preview.preview(*self.inputs[:3], ring=self.ring)
        for row in (preview["runtime_requirements"], self.base["runtime"]):
            self.assertEqual((row["platform"], row["uid"], row["gid"]), ("linux/arm64", 10001, 10001))
        runtime = self.base["runtime"]
        options = flare_runtime.docker_options({"flare_dir": requirements.SITE_DIR})
        self.assertEqual(options[options.index("--user") + 1], f'{runtime["uid"]}:{runtime["gid"]}')
        self.assertIn(f'uid={runtime["uid"]},gid={runtime["gid"]},', options[options.index("--tmpfs") + 1])
        self.assertIn("seccomp=/etc/pulsar/flare/seccomp-io-uring.json", options)
        access = integration_contract.contract()["serving_engines"]["flare"]["snapshot_access"]
        self.assertEqual(access["uid"], runtime["uid"])
        self.assertEqual(access["uid"], flare_access.UID)
        self.assertEqual((access["files"], access["directories"]), ("r--", "r-x"))
        for rank, row in enumerate(preview["ranks"]):
            files = requirements.site_files(rank)
            self.assertEqual("api_key" in files, rank == 0)
            targets = {Path(path).name for key, path in row["read_only_mount_targets"].items()
                       if key != "local_snapshot"}
            self.assertEqual(targets, set(files.values()) - {files["seccomp"]})

    def test_flare_site_settings_leave_vllm_plan_unchanged(self):
        from tests.test_container_runtime import fixture

        with patch.dict("os.environ", {"PULSAR_FLARE_DIR": "invalid/for/flare"}):
            spec, _, _, plan, _, _ = fixture(2)
        self.assertEqual(spec["spec_id"], "781c458076c70c84ecd69f9ecc13b1c869722fa4b99aa42111e192cd8df19cff")
        self.assertEqual(plan["plan_id"], "9a40edaa4ff44421b18d20a362c782f2b3ab68d19892d39a30d331de3c7ddf00")
        self.assertNotIn("flare_dir", plan)

    def test_no_ring_yields_unbound_templates_and_no_plan_id(self):
        result = flare_plan.assess(*self.inputs)
        self.assertIsNone(result["plan_id"])
        self.assertIsNone(result["topology_id"])
        self.assertFalse(result["launch_supported"])
        self.assertFalse(result["preflight"]["offline_checks_passed"])
        self.assertEqual(result["preflight"]["node_report_templates"], [])
        self.assertEqual(len(result["ranks"]), 4)
        for key in ("topology", "image", "seccomp", "reports"):
            self.assertEqual(outcomes(result)[None, key], "not_run")
        for row in result["ranks"]:
            self.assertIsNone(row["rank_config_toml"])
            self.assertIsNone(row["placement"])
            self.assertIn("<rank-0-control-ip>:29800", row["argv"])
        with self.assertRaises(ReleaseSpecError):
            self.assess(self.reports, ring=None)

    def test_any_one_bad_node_blocks_the_combined_result(self):
        cases = [
            ("probe", ("probe", "node_id"), "other"), ("probe", ("probe", "gpu"), "other"),
            ("probe", ("probe", "arch"), "amd64"), ("probe", ("probe", "docker_ok"), 1),
            ("probe", ("probe", "docker_nvidia"), False), ("probe", ("probe", "qualified"), "true"),
            ("probe", ("probe", "control", "interface"), "ctrl1"), ("probe", ("probe", "rdma", 0, "cidrs"), []),
            ("probe", ("probe", "ssh_host_keys"), []), ("image", ("image", 0, "Architecture"), "amd64"),
            ("doctor", ("doctor", "all_verified"), False), ("doctor", ("doctor", "ok"), False),
            ("doctor", ("doctor", "checks", 0, "status"), "unverified"),
            ("doctor", ("doctor", "checks", 1, "status"), "warn"),
            ("doctor", ("doctor", "checks", 1, "actual"), "unrelated"),
            ("doctor", ("doctor", "gpus", 0, "index"), False),
            ("snapshot", ("snapshot", "manifest_id"), "a" * 64), ("snapshot", ("snapshot", "verification"), "header"),
            ("snapshot", ("snapshot", "model_commit"), "b" * 40), ("snapshot", ("snapshot", "file_count"), 1),
            ("snapshot", ("snapshot", "total_bytes"), 1), ("storage", ("snapshot", "local"), False),
            ("storage", ("snapshot", "filesystem"), "nfs4"), ("storage", ("snapshot", "readable"), 1),
            ("signature", ("snapshot", "signatures_verified"), False),
            ("signature", ("snapshot", "envelope_sha256"), "0" * 64), ("runtime", ("runtime", "uid"), 0),
            ("runtime", ("runtime", "gid"), 0), ("runtime", ("runtime", "memlock_hard"), 4096),
            ("mounts", ("runtime", "core_cache_writable"), False), ("mounts", ("runtime", "rdma_access"), False),
            ("config", ("runtime", "config_sha256"), "e" * 64), ("driver", ("runtime", "cuda_driver_access"), False),
            ("seccomp", ("runtime", "seccomp_sha256"), "unconfined"), ("disk", ("runtime", "disk_read"), False),
            ("io-uring", ("runtime", "io_uring_setup"), False), ("io-uring", ("runtime", "io_uring_enter"), False),
            ("io-uring", ("runtime", "io_uring_register"), False), ("publisher", ("trust", "trusted_entry"), {}),
            ("publisher", ("trust", "trusted_entry", "identity"), "huggingface.co"),
            ("publisher", ("trust", "trusted_entry", "name"), "Another name"),
            ("publisher", ("trust", "trusted_entry", "namespace"), "other"),
            ("publisher", ("trust", "trusted_entry", "public_key"), "0" * 64),
            ("publisher", ("trust", "trusted_entry", "fingerprint"), "a" * 64),
            ("acceptance", ("trust", "terms_accepted"), False), ("acceptance", ("trust", "store_readable"), False),
            ("service", ("service", "service_absent"), False), ("service", ("service", "gpu_idle"), False),
            ("tcp-bind", ("service", "ephemeral_tcp_bind"), False),
            ("memory", ("mem_available_bytes",), self.base["ranks"][3]["memory"]["subtotal_bytes"]),
            ("route", ("service", "route_to_rank_zero"), False),
            ("ports", ("service", "rendezvous_port_free"), False), ("ports", ("service", "api_port_free"), False),
            ("authentication", ("service", "api_key_file_readable"), False),
            ("authentication", ("service", "api_key_nonempty"), False),
        ]
        for name, path, value in cases:
            with self.subTest(name=name, path=path):
                reports = copy.deepcopy(self.reports)
                rank = 0 if name in ("ports", "authentication") else 3
                target = reports[rank]
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                result = self.assess(reports)
                self.assertEqual(result["plan_id"], self.base["plan_id"])
                self.assertFalse(result["preflight"]["offline_checks_passed"])
                self.assertEqual({key for key, status in outcomes(result).items() if status != "pass"}, {(rank, name)})

    def test_reference_image_and_seccomp_are_checked_independently(self):
        for path, value in ((("Os",), "other"), (("Architecture",), "amd64"), (("Id",), "none"),
                            (("RepoDigests",), ["other/flare@sha256:" + "b" * 64]),
                            (("Descriptor", "digest"), "sha256:" + "0" * 64),
                            (("Config", "Entrypoint"), ["/bin/sh"]), (("Config", "User"), "root"),
                            (("Config", "StopSignal"), "SIGKILL"),
                            (("Config", "Volumes"), {"/run": {}}),
                            (("Config", "Healthcheck"), {"Test": ["CMD", "false"]})):
            with self.subTest(path=path):
                other = image_inspection()
                target = other
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                result = self.assess(self.reports, image=[other])
                self.assertEqual(outcomes(result)[None, "image"], "fail")
                self.assertFalse(result["preflight"]["offline_checks_passed"])
                self.assertEqual(result["plan_id"], self.base["plan_id"])
        for malformed in ([], [image_inspection()] * 2, [None]):
            with self.assertRaises(ReleaseSpecError):
                self.assess(image=malformed)
        changed = self.assess(self.reports, seccomp=self.filter + b" ")
        self.assertFalse(changed["preflight"]["offline_checks_passed"])
        self.assertEqual(outcomes(changed)[None, "seccomp"], "fail")
        self.inputs[0]["recipe"]["container"]["memory_limit_bytes"] = 1024**3 + 112
        self.assertEqual(outcomes(self.assess())[None, "memory-limit"], "fail")

    def test_saved_observations_cannot_mask_failed_probes(self):
        doc = {"schema_version": 1, "kind": "pulsar-topology-observation", "status": "saved",
               "issues": [], "nodes": [], "topology": self.ring}
        self.assertEqual(self.base, self.assess(ring=doc))
        rows = [dict(node_id=node["node_id"], rank=node["rank"], status="ready", issues=[])
                for node in self.ring["nodes"]]
        ready = dict(doc, status="ready", nodes=rows)
        self.assertEqual(self.base, self.assess(ring=ready))
        for invalid in (dict(doc, status="blocked"), dict(doc, status="ready"), dict(ready, issues=["failure"]),
                        dict(ready, nodes=rows[:-1]), dict(ready, nodes=list(reversed(rows))),
                        dict(ready, fabric_failures=[{}]), dict(ready, kind="other")):
            with self.assertRaises(ReleaseSpecError):
                self.assess(ring=invalid)
        multicast = str(ipaddress.IPv4Address(0xEF000001))
        for address in ("0.0.0.0", "127.0.0.1", multicast, rows[0]["node_id"],
                        self.ring["links"][0]["rails"][0]["a"]["ip"]):
            ring = copy.deepcopy(self.ring)
            ring["nodes"][1]["control"]["ip"] = address
            ring["topology_id"] = topology.topology_digest(ring)
            with self.assertRaises(ValueError):
                self.assess(ring=ring)
        ring = copy.deepcopy(self.ring)
        ring["nodes"][0]["control"]["interface"] = ring["nodes"][0]["rdma"][0]["netdev"]
        ring["topology_id"] = topology.topology_digest(ring)
        with self.assertRaises(ReleaseSpecError):
            self.assess(ring=ring)

    def test_an_extra_cable_in_the_saved_topology_or_probes_cannot_pass(self):
        ring, reports = copy.deepcopy((self.ring, self.reports))
        for index in (0, 2):
            extra = dict(hca="spare", netdev="spare", cidrs=[f"203.0.113.{index + 1}/28"])
            ring["nodes"][index]["rdma"].append(extra)
            reports[index]["probe"]["rdma"].append(extra)
        ring["topology_id"] = topology.topology_digest(ring)
        with self.assertRaisesRegex(ReleaseSpecError, "outside the saved ring"):
            self.assess(ring=ring)
        bad = self.assess(reports)
        self.assertFalse(bad["preflight"]["offline_checks_passed"])
        self.assertEqual(outcomes(bad)[None, "cabling"], "fail")
        self.assertEqual(outcomes(self.assess(self.reports))[None, "cabling"], "pass")

    def test_pinned_recipe_required_with_selected_signed_inspection_and_finite_sizes(self):
        for path, value in (
            ((3, "core", "signatures_verified"), False), ((3, "core", "envelope_sha256"), "x"),
            ((3, "core", "publisher", "name"), "other"), ((3, "engram", "tables", 0, "scale_bytes"), 11),
            ((3, "ranks", 2, "device_bytes"), True), ((3, "ranks", 0, "mapped_host_bytes"), -1),
            ((3, "ranks", 1, "mapped_host_bytes"), 2**64),
            ((3, "engram"), None), ((3, "engram", "tables"), []), ((3, "engram", "tables", 0, "shards"), 1),
            ((3, "engram", "tables", 0, "scale_bytes"), 1.25),
            ((3, "core", "companions", 0, "bytes"), 11), ((3, "ranks", 2, "roce", "proxy_abi"), 15),
        ):
            with self.subTest(path=path):
                args = copy.deepcopy(self.inputs)
                target = args
                for k in path[:-1]:
                    target = target[k]
                target[path[-1]] = value
                with self.assertRaises(ReleaseSpecError):
                    flare_plan.assess(*args)
        self.inputs[0]["source"]["image_repository"] = self.inputs[0]["recipe"]["image_digest"] = None
        with self.assertRaisesRegex(ReleaseSpecError, "pin the image"):
            self.assess()
        with self.assertRaisesRegex(ReleaseSpecError, "64 KiB"):
            flare_plan.assess(self.inputs[0], self.inputs[1], b" " * 65537, self.inputs[3])

    def test_snapshot_check_hashes_every_file_without_satisfying_node_reports(self):
        directory = self.root / "private-snapshot"
        draft, manifest, publisher, saved = self.inputs
        files = copy.deepcopy(manifest["files"])
        for row in files:
            path = directory / row["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            data = publisher if path.name.endswith(".json") else b"0" * row["size"]
            path.write_bytes(data)
            row["sha256"] = hashlib.sha256(data).hexdigest()
        self.inputs = draft, snapshot(files), publisher, saved
        args = self.command("--topology", "topology.json", "--snapshot", str(directory))
        before = self.cli(*args[:-2])
        self.assertNotIn((None, "local-snapshot"), outcomes(before))
        good = self.cli(*args)
        self.assertEqual(outcomes(good)[None, "local-snapshot"], "pass")
        self.assertEqual(good["plan_id"], before["plan_id"])
        self.assertEqual(outcomes(good)[0, "report"], "not_run")
        self.assertFalse(good["preflight"]["offline_checks_passed"])
        self.assertNotIn("private-snapshot", json.dumps(good))
        link = self.root / "shortcut"
        link.symlink_to(directory, target_is_directory=True)
        self.assertEqual(outcomes(self.assess(snapshot=link))[None, "local-snapshot"], "fail")
        with patch.object(flare_plan, "require_serving_filesystem", side_effect=flare_plan.StorageError("nfs")), \
                patch.object(flare_plan, "verify_tree") as verify:
            self.assertEqual(outcomes(self.assess(snapshot=directory))[None, "local-snapshot"], "fail")
            verify.assert_not_called()
        (directory / "model.safetensors").write_bytes(b"1" * 10)
        corrupt = self.cli(*args)
        self.assertEqual(outcomes(corrupt)[None, "local-snapshot"], "fail")
        self.assertEqual(corrupt["plan_id"], good["plan_id"])
        self.assertNotIn("private-snapshot", json.dumps(corrupt))
        bad = self.assess(node_reports(self.assess(), self.cluster), snapshot=directory)
        self.assertFalse(bad["preflight"]["offline_checks_passed"])
        self.assertEqual({k for k, status in outcomes(bad).items() if status != "pass"}, {(None, "local-snapshot")})

    def test_placement_roles_cache_mount_and_known_memory_are_bound(self):
        plan = self.base
        self.assertEqual(plan["recipe_id"], flare_preview.preview(*self.inputs[:3])["recipe_id"])
        self.assertEqual(plan["topology_id"], self.ring["topology_id"])
        self.assertEqual(plan["snapshot_bytes_total"], self.inputs[1]["total_bytes"] * 4)
        self.assertEqual(plan["plan_id"], canonical_json_digest({
            k: v for k, v in plan.items() if k not in ("plan_id", "preflight")}))
        self.assertEqual(plan["runtime"]["pull"], "never")
        self.assertTrue(plan["runtime"]["read_only_root"])
        self.assertEqual(plan["runtime"]["api_port"], 8000)
        self.assertEqual(plan["startup"]["rank_groups"], [[0], [1, 2, 3]])
        self.assertTrue(plan["startup"]["wait_for_api_after_all_ranks"])
        self.assertEqual(plan["startup"]["temporary_tcp_bind_per_rank"], {"address": "0.0.0.0", "port": 0})
        self.assertEqual(plan["runtime"]["stop_signal"], "SIGTERM")
        self.assertEqual(plan["runtime"]["stop_timeout_seconds"], 60)
        for i, row in enumerate(plan["ranks"]):
            self.assertEqual(row["rank"], i)
            self.assertEqual(row["role"], "peer" if i else "api")
            self.assertEqual(row["placement"]["node_id"], self.ring["nodes"][i]["node_id"])
            self.assertEqual(row["placement"]["devices"], sorted(d["hca"] for d in self.ring["nodes"][i]["rdma"]))
            self.assertEqual(row["memory"]["subtotal_bytes"], 1024**3 + 109 + i)
            self.assertFalse(row["memory"]["excludes_sharded_scales"])
            argv = row["argv"]
            self.assertEqual(argv[0], "/usr/local/bin/flare")
            self.assertEqual(argv[argv.index("--rank") + 1], str(i))
            self.assertEqual(argv[argv.index("--rendezvous") + 1], self.ring["nodes"][0]["control"]["ip"] + ":29800")
            self.assertIn("--prestaged", argv)
            self.assertIn("--verify-weights", argv)
            self.assertIn("--roce-ring", argv)
            self.assertIn("--roce-proxy", argv)
            self.assertNotIn("--hosts", argv)
            self.assertFalse(any(arg.startswith("--dangerously") for arg in argv))
            self.assertEqual("--api-key-file" in argv, not i)
            self.assertEqual("site_api_key" in row["read_only_mount_targets"], not i)
            self.assertEqual(argv[argv.index("--core-cache") + 1], row["writable_mount_targets"]["core_cache"])
            self.assertNotIn(row["read_only_mount_targets"]["local_snapshot"], row["writable_mount_targets"]["core_cache"])
        self.assertEqual(outcomes(plan)[3, "report"], "not_run")

    def test_aggregate_shard_scales_are_never_counted_as_rank_local(self):
        self.inputs = inputs(sharded=True)
        plan = self.assess()
        for i, row in enumerate(plan["ranks"]):
            memory = row["memory"]
            self.assertEqual(memory["shared_scale_bytes"], 0)
            self.assertEqual(memory["subtotal_bytes"], 22 * 1024**3 + 105 + i)
            self.assertTrue(memory["excludes_sharded_scales"])
        reports = node_reports(plan, self.cluster)
        self.assertEqual(outcomes(self.assess(reports))[0, "publisher"], "pass")
        reports[0]["trust"]["trusted_entry"]["identity"] = "profile"
        self.assertEqual(outcomes(self.assess(reports))[0, "publisher"], "fail")
        self.inputs[3]["engram"]["tables"][0]["shards"] = 2
        with self.assertRaises(ReleaseSpecError):
            self.assess()

    def test_reports_cannot_change_plan_identity_or_enable_launch(self):
        complete = self.assess(self.reports)
        self.assertTrue(complete["preflight"]["offline_checks_passed"])
        self.assertEqual(complete["plan_id"], self.base["plan_id"])
        self.assertEqual(complete, self.assess(reversed(self.reports)))
        self.assertFalse(complete["launch_supported"])
        self.assertNotIn("spec_id", complete)
        self.assertIn("live_service_ownership", complete["preflight"]["unchecked"])
        self.assertIn("publisher_identity_and_revocation", complete["preflight"]["unchecked"])
        for value in ("ssh_host_keys", "public_key", "do-not-echo", "fixture-private-path", "private-gpu-",
                      self.ring["nodes"][1]["hostname"], "PRIVATE="):
            self.assertNotIn(value, json.dumps(complete))
        for check in (serving.verify_spec, container_runtime.validate_plan):
            with self.assertRaises(ValueError):
                check(complete)
        with self.assertRaises(ReleaseSpecError):
            container_runtime.build_plan(complete, complete["plan_id"], {}, {})
        with self.assertRaises(ReleaseSpecError):
            serving.freeze(complete, self.inputs[1])
        file = self.root / (complete["plan_id"] + ".json")
        file.write_text(json.dumps(complete))
        with self.assertRaises(release_consumer.SpecCatalogError):
            release_consumer.load_spec_file_for_id(file, complete["plan_id"])

    def test_changed_placement_source_or_settings_invalidate_reports(self):
        for subject in ("topology", "mirror", "cache", "envelope", "device_bytes"):
            with self.subTest(subject=subject):
                self.inputs = inputs()
                ring = copy.deepcopy(self.ring)
                if subject == "topology":
                    ring["nodes"][0]["control"]["ip"] = "192.0.2.90"
                    ring["topology_id"] = topology.topology_digest(ring)
                elif subject == "mirror":
                    self.inputs[0]["source"]["image_repository"] = "elsewhere/flare"
                elif subject == "cache":
                    self.inputs[0]["recipe"]["engine"]["embedding_table_cache_bytes"] = 0
                elif subject == "envelope":
                    self.inputs[3]["core"]["envelope_sha256"] = "1" * 64
                else:
                    self.inputs[3]["ranks"][1]["device_bytes"] += 1
                different = self.assess(ring=ring)
                self.assertNotEqual(different["plan_id"], self.base["plan_id"])
                self.assertEqual(self.base["recipe_id"] == different["recipe_id"], subject != "cache")
                with self.assertRaisesRegex(ReleaseSpecError, "plan_id"):
                    self.assess(self.reports, ring=ring)

    def test_reject_bad_report_bindings_and_closed_fields(self):
        for key, value in (("schema_version", True), ("kind", "arbitrary"), ("plan_id", "f" * 64),
                           ("node_id", self.reports[1]["node_id"]), ("rank", False), ("rank", 4),
                           ("rank", -1), ("rank", 0.0), ("rank", 1), ("observed_at", "bad"),
                           ("observed_at", "9999-01-01T00:00:00Z"), ("observed_at", "2025-05-01"),
                           ("ok", True), ("mem_available_bytes", True)):
            with self.subTest(key=key, value=value):
                with self.assertRaises(ReleaseSpecError):
                    self.assess([{**self.reports[0], key: value}])
        with self.assertRaises(ReleaseSpecError):
            self.assess(self.reports + [self.reports[0]])
        duplicate = copy.deepcopy(self.reports)
        duplicate[2]["doctor"]["gpus"] = duplicate[0]["doctor"]["gpus"]
        with self.assertRaisesRegex(ReleaseSpecError, "same GPU"):
            self.assess(duplicate)
        for key in ("service", "trust", "runtime", "snapshot"):
            report = copy.deepcopy(self.reports[0])
            report[key]["extra"] = "value"
            with self.assertRaises(ReleaseSpecError):
                self.assess([report])

    def test_unknown_never_satisfies_a_check_and_cannot_hide_a_known_failure(self):
        incomplete = self.assess(self.reports[:3])
        self.assertFalse(incomplete["preflight"]["offline_checks_passed"])
        self.assertEqual(outcomes(incomplete)[3, "report"], "not_run")
        blank = self.assess(self.base["preflight"]["node_report_templates"])
        self.assertFalse(blank["preflight"]["offline_checks_passed"])
        self.assertEqual({status for (rank, _), status in outcomes(blank).items() if rank is not None}, {"not_run"})
        self.reports[1]["runtime"].update(io_uring_setup=None, io_uring_register=False)
        self.reports[1]["service"]["gpu_idle"] = None
        result = self.assess(self.reports)
        self.assertEqual(outcomes(result)[1, "io-uring"], "fail")
        self.assertEqual(outcomes(result)[1, "service"], "not_run")
        self.assertFalse(result["preflight"]["offline_checks_passed"])

    def write(self, filename, data):
        (self.root / filename).write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())

    def command(self, *args):
        for path, value in zip(("draft.json", "manifest.json", "publisher.json", "inspection.json"), self.inputs):
            self.write(path, value)
        self.write("image.json", [image_inspection()])
        self.write("filter.json", self.filter)
        return ("spec", "plan", "--draft", "draft.json", "--manifest", "manifest.json", "--publisher", "publisher.json",
                "--inspection", "inspection.json", "--image-inspection", "image.json", "--seccomp-profile", "filter.json",
                *args)

    def cli(self, *args, status=0):
        result = self.cluster.run(*args, "--json", cwd=self.root)
        self.assertEqual(result.returncode, status, result.stderr + result.stdout[:400])
        self.assertNotIn("Traceback", result.stderr)
        doc = json.loads(result.stdout)
        self.assertEqual(doc["ok"], status == 0)
        return doc["result"] if status == 0 else doc["error"]

    def test_contract_and_cli_replay_use_only_named_files(self):
        contract = self.cli("contract")
        self.assertIn("spec.plan", contract["operations"])
        self.assertEqual(contract["operation_outputs"]["spec.plan"], {"form": "envelope", "kind": None})
        self.assertEqual(contract["spec_schema_versions"], [2, 3])
        self.assertFalse(contract["engine_previews"]["flare"]["launch_supported"])
        self.cluster.env.update(API_KEY="private-site-marker", VLLM_API_KEY="vllm-site-marker")
        bare = self.command()
        unbound = self.cli(*bare)
        self.assertIsNone(unbound["plan_id"])
        args = (*bare, "--topology", "topology.json")
        plan = self.cli(*args)
        self.assertEqual(plan["kind"], contract["engine_previews"]["flare"]["plan_kind"])
        self.assertEqual(plan["schema_version"], contract["engine_previews"]["flare"]["plan_schema_version"])
        self.assertEqual(plan["runtime"]["seccomp_sha256"],
                         "40bd80bd0c7a67076ea6e89a174518f338fe54e4bc05f640c371a911d2fcb652")
        for row in node_reports(plan, self.cluster):
            path = f"node-{row['rank']}.json"
            self.write(path, row)
            args += ("--node-report", path)
        before = {p: p.read_bytes() for p in self.root.glob("*.json")}
        observed = self.cli(*args)
        self.assertEqual(observed, self.cli(*args))
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.glob("*.json")})
        self.assertEqual(observed["plan_id"], plan["plan_id"])
        self.assertFalse(observed["preflight"]["offline_checks_passed"])
        self.assertEqual({k for k, value in outcomes(observed).items() if value != "pass"}, {(None, "seccomp")})
        self.assertNotIn("site-marker", json.dumps(observed))
        self.assertNotIn("do-not-echo", json.dumps(observed))
        self.assertFalse((self.root / "model-library").exists())

    def test_cli_never_starts_a_plan_even_with_all_offline_checks_passing(self):
        plan = self.assess(self.reports)
        self.assertTrue(plan["preflight"]["offline_checks_passed"])
        self.write("plan.json", plan)
        self.cli("spec", "verify", "--file", "plan.json", status=2)
        self.cli("spec", "show", "--file", "plan.json", "--historical", status=2)
        self.cli("spec", "compare", "--before", "plan.json", "--after", "plan.json", status=2)
        self.write("manifest.json", self.inputs[1])
        self.cli("spec", "freeze", "--draft", "plan.json", "--manifest", "manifest.json", status=2)
        self.cli("guarded", "validate", "--spec-file", "plan.json", status=2)
        failure = self.cli("start", plan["plan_id"], "--spec-file", "plan.json", "--dry-run", status=1)
        self.assertEqual(failure["code"], "prerequisite_failed")
        self.assertIn("offline checks only", failure["message"])
        self.assertEqual(failure["checks"], [])

    def test_cli_rejects_unnamed_actions_duplicate_options_and_unstable_files(self):
        command = self.command()
        self.write("null.json", None)
        self.write("duplicate.json", b'{"topology":null,"topology":null}')
        (self.root / "link.json").symlink_to(self.root / "filter.json")
        for option in ("--draft", "--manifest", "--publisher", "--image-inspection", "--inspection", "--seccomp-profile"):
            result = self.cli(*command, option, "other", status=2)
            self.assertEqual(result["code"], "usage_error")
        for option in ("--replace", "--pull-image", "--execute", "--accept", "--skip-preflight", "--topo"):
            self.assertEqual(self.cli(*command, option, status=2)["code"], "usage_error")
        self.assertEqual(self.cli(*command[:8], status=2)["code"], "usage_error")
        for option in ("--snapshot", "--topology"):
            self.assertEqual(self.cli(*command, option, "one", option, "two", status=2)["code"], "usage_error")
        self.assertEqual(self.cli(*command, "--node-report", "null.json", status=2)["code"], "invalid_spec")
        self.assertEqual(self.cli(*command, "--topology", "duplicate.json", status=2)["code"], "invalid_spec")
        self.assertEqual(self.cli(*command, "--topology", "null.json", status=2)["code"], "invalid_spec")
        self.assertEqual(self.cli(*command[:-1], "link.json", status=2)["code"], "file_error")
        self.assertEqual(self.cli(*command[:-1], "missing.json", status=2)["code"], "file_error")
        self.assertEqual(self.cli(*command[:10], "--image-inspection", "null.json", status=2)["code"], "invalid_spec")

    def test_plain_help_and_report_fit_narrow_terminals(self):
        args = self.command("--topology", "topology.json")
        plan = self.cli(*args)
        first = node_reports(plan, self.cluster)[0]
        first["runtime"]["io_uring_setup"] = False
        first["doctor"]["checks"].append({"status": "warn", "actual": "do-not-echo"})
        self.write("report.json", first)
        for width in (32, 44, 80):
            self.cluster.env.update(COLUMNS=str(width), NO_COLOR="1")
            for command, status in ((("spec", "plan", "--help"), 0), ((*args, "--node-report", "report.json"), 1)):
                result = self.cluster.run(*command, cwd=self.root)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertLessEqual(max(map(len, result.stdout.splitlines())), width, result.stdout)
                self.assertNotIn("\x1b", result.stdout)
                self.assertNotIn("do-not-echo", result.stdout)
                if status:
                    self.assertIn("Blocked", result.stdout)
                    self.assertIn("FAIL", result.stdout)
                    self.assertIn("Rank 0", result.stdout)
                    self.assertIn("warning", result.stdout)
                    self.assertIn("ago", result.stdout)
                    self.assertNotIn("READY", result.stdout)
                else:
                    self.assertTrue(result.stdout.startswith("usage: pulsar spec plan"))
