"""Flare host checks use only synthetic node observations and a private test ring."""
import base64
import os
import subprocess
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from release_spec import flare, flare_requirements as requirements
from release_spec.normalize import canonical_json_digest
from scripts import flare_live, flare_node, flare_plan, flare_prerequisites, launch_review, release_consumer
from tests.support.topology_fixture import Fixture, ring_probes, shuffled
from tests.test_flare_plan import inputs, image_inspection
from tests.test_launch_settings import document


def host(rank):
    return {"rank": rank, "image": image_inspection(), "image_status": "inspected",
            "running_containers": 0, "managed_containers": 0,
            "gpu": {"count": 1, "compute_processes": 0, "driver_version": "1.0", "compute_capability": "12.1"},
            "mem_available_bytes": 100 * 1024**3, "mem_total_bytes": 120 * 1024**3,
            "host_memlock": [65536, 65536], "io_uring_disabled": 0, "kernel": "6.8.0",
            "rails": [{"gid_index": 3, "mtu": 1500, "active": True, "matches_endpoint": True,
                       "cx7": True, "uverbs_present": True} for _ in range(4)],
            "storage": {"filesystem": "ext4", "free_bytes": 1024**4, "total_bytes": 2 * 1024**4,
                        "read_only": False, "root_exists": True},
            "route_to_rank_zero": True if rank else None,
            "api_port_in_use": None if rank else False, "rendezvous_port_in_use": None if rank else False}


def outcomes(result):
    return {(c["rank"], c["id"]): c["outcome"] for c in result["checks"] + result["host_checks"]}


class LiveFlare(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.cluster = Fixture(self.root, probes=shuffled(ring_probes(4)))
        self.cluster.env.update(API_KEY="site-private", VLLM_API_KEY="vllm-private", COLUMNS="44")
        self.args = []
        for key, value in zip(("draft", "manifest", "publisher", "inspection", "image-inspection"),
                              (*inputs(), image_inspection()), strict=True):
            self.write(key, value)
            self.args.extend(["--" + key, key])
        self.mapping = {p["node_id"]: i for i, p in enumerate(self.cluster.probes)}
        for rank in range(4):
            self.save(rank, host(rank))

    def write(self, name, value):
        (self.root/name).write_bytes(value if isinstance(value, bytes) else json.dumps(value).encode())

    def physical(self, rank):
        return self.mapping[self.cluster.topology["nodes"][rank]["node_id"]]

    def save(self, rank, data):
        self.write(f"flare-{self.physical(rank)}.json", data)

    def cli(self, *extra, status=0, command=("flare", "check")):
        result = self.cluster.run(*command, *self.args, *extra, "--json", cwd=self.root)
        self.assertEqual(result.returncode, status, result.stderr + result.stdout[:300])
        for private in ("site-private", "vllm-private", "do-not-echo", "ssh_host_keys", "public_key", "Traceback"):
            self.assertNotIn(private, result.stderr + result.stdout)
        envelope = json.loads(result.stdout)
        self.assertIs(envelope["ok"], not status)
        return envelope["error" if status else "result"]

    def frozen(self, *, private=False):
        spec = flare.freeze(*inputs())
        self.args = ["--spec", spec["spec_id"]]
        self.cluster.env["PULSAR_RELEASES_ROOT"] = str(self.root/"catalog")
        if private:
            self.write("candidate.json", spec)
            self.args.extend(["--spec-file", "candidate.json"])
        else:
            (self.root/"catalog").mkdir()
            self.write("catalog/" + spec["spec_id"] + ".json", spec)
        return spec

    def test_frozen_catalog_check_uses_only_the_spec_and_preserves_draft_replay(self):
        draft = self.cli()
        spec = self.frozen()
        for name in ("draft", "manifest", "publisher", "inspection", "image-inspection"):
            (self.root/name).unlink()
        result = self.cli()
        engine = json.loads(self.cluster.run("contract", "--json").stdout)["result"]["serving_engines"]["flare"]
        self.assertEqual(result["kind"], engine["spec_check"]["kind"])
        self.assertEqual(result["schema_version"], engine["spec_check"]["schema_version"])
        self.assertEqual(result["selected_spec_id"], result["effective_spec_id"])
        self.assertEqual(result["selected_spec_id"], spec["spec_id"])
        self.assertEqual(result["ordered_node_ids"], [n["node_id"] for n in self.cluster.topology["nodes"]])
        self.assertEqual(result["memory_subtotals"], spec["recipe"]["package"]["memory_subtotals"])
        self.assertEqual(result["ports"], {"api_port": 8000, "rendezvous_port": 29800})
        self.assertNotIn("launch_settings", result)
        self.assertNotIn("settings_id", result)
        self.assertNotIn("site_checks", result)
        self.assertFalse(result["offline_checks_passed"])
        self.assertFalse(result["launch_supported"])
        self.assertNotEqual(result["plan_id"], draft["plan_id"])
        for key in ("recipe_id", "image", "topology_id", "model_id", "snapshot_manifest_id", "host_checks"):
            self.assertEqual(result[key], draft[key], key)
        for key in ("inspection", "seccomp", "image"):
            self.assertEqual(outcomes(result)[None, key], "not_run")
        self.assertEqual(result["seccomp_sha256"], flare.SECCOMP_SHA256)
        saved = flare_plan.compile_plan(*inputs(), self.cluster.topology)
        for rank, report in enumerate(result["node_reports"]):
            config = result["rank_configs"][rank]
            self.assertEqual(config, {key: saved["ranks"][rank][key]
                                      for key in ("rank", "rank_config_toml", "rank_config_sha256")})
            self.assertEqual(report["plan_id"], result["plan_id"])
            self.assertEqual(outcomes(result)[rank, "image"], "pass")
        self.write("report", result)
        verify = self.cluster.run("spec", "verify", "--file", "report", "--json", cwd=self.root)
        self.assertEqual(verify.returncode, 2)
        self.assertIn("Flare observation", verify.stdout)

    def test_frozen_plan_excludes_host_facts_and_includes_the_locator(self):
        spec = self.frozen(private=True)
        before = self.cli()
        self.save(1, dict(host(1), image=None, image_status="unknown"))
        self.save(2, dict(host(2), image={}, image_status="missing"))
        after = self.cli("--check-site")
        self.assertEqual(after["plan_id"], before["plan_id"])
        self.assertEqual(outcomes(after)[1, "image"], "not_run")
        self.assertEqual(outcomes(after)[2, "image"], "fail")
        spec["source"]["image_repository"] = "example/mirror"
        self.write("candidate.json", spec)
        moved = self.cli()
        self.assertNotEqual(moved["plan_id"], before["plan_id"])
        self.assertEqual(moved["selected_spec_id"], before["selected_spec_id"])
        self.assertEqual(outcomes(moved)[0, "image"], "fail")

    def test_frozen_settings_bind_the_review_and_host_probes_to_the_effective_recipe(self):
        selected = self.frozen(private=True)
        overlay = release_consumer.default_overlay()
        overlay["defaults"]["port"] = 8111
        self.write("overlay.json", overlay)
        settings = document(selected, api_port=8123, max_concurrency=8,
                            kv_cache={"mode": "shared_tokens", "tokens": 16384})
        self.write("settings.json", settings)
        self.args.extend(["--settings-file", "settings.json"])
        self.cluster.env["PULSAR_FLARE_DIR"] = str(self.root/"missing")
        self.save(0, dict(host(0), api_port_in_use=True))
        result = self.cli("--check-site")
        ring = self.cluster.topology
        entry = release_consumer.overlay_for_spec(overlay, selected)
        def expected(directory):
            with patch.dict(os.environ, PULSAR_FLARE_DIR=directory):
                return launch_review.review(selected, settings, entry, ring["topology_id"],
                                            [node["node_id"] for node in ring["nodes"]], master_port=29800, api_auth=True)

        directory = self.cluster.env["PULSAR_FLARE_DIR"]
        review = expected(directory)
        self.assertNotIn(directory, json.dumps(review))
        self.assertNotEqual(review["settings_id"], expected(directory + "-other")["settings_id"])
        self.assertEqual(result["launch_settings"], review)
        self.assertEqual(result["settings_id"], review["settings_id"])
        self.assertEqual(review["launch_defaults"]["api_port"], 8111)
        self.assertEqual(result["ports"], {"api_port": 8123, "rendezvous_port": 29800})
        self.assertIn("site_checks", result)
        requests = [json.loads(base64.b64decode(args[-1].split()[-1]))
                    for tool, args in self.cluster.calls() if tool == "ssh" and args[-1].startswith("python3 -I -B - ")]
        self.assertEqual([(item["api_port"], item["site_metadata"]) for item in requests],
                         [(8123, self.cluster.env["PULSAR_FLARE_DIR"])] * 3)
        self.assertEqual(outcomes(result)[0, "ports"], "fail")
        self.assertEqual(result["selected_spec_id"], selected["spec_id"])
        self.assertNotEqual(result["effective_spec_id"], selected["spec_id"])
        effective, _ = launch_review.resolved_profile(selected, settings, entry)
        self.assertEqual(result["effective_spec_id"], effective["spec_id"])
        targets = flare_plan.compile_frozen(effective, ring, api_port=8123, selected_spec_id=selected["spec_id"])
        self.assertEqual(result["plan_id"], canonical_json_digest(targets))
        reselected = flare_plan.compile_frozen(effective, ring, api_port=8123)
        self.assertNotEqual(result["plan_id"], canonical_json_digest(reselected))
        for rank, row in enumerate(targets["ranks"]):
            self.assertEqual(result["node_reports"][rank]["plan_id"], result["plan_id"])
            argv = row["argv"]
            self.assertEqual(argv[argv.index("--max-concurrency") + 1], "8")
            self.assertEqual(argv[argv.index("--kv-cache-limit") + 1], "16384")
            if rank == 0:
                self.assertEqual(argv[argv.index("--port") + 1], "8123")
            else:
                self.assertNotIn("--port", argv)
        human = self.cluster.run("flare", "check", *self.args, cwd=self.root)
        self.assertEqual(human.returncode, 1, human.stderr)
        self.assertIn("8123 in use", human.stdout)
        self.assertIn(result["effective_spec_id"][:12], human.stdout)
        self.assertIn("Shared cache", human.stdout)
        self.assertLessEqual(max(map(len, human.stdout.splitlines())), 44, human.stdout)

    def test_settings_resolve_the_same_site_paths_as_the_shell(self):
        spec = self.frozen(private=True)
        settings = document(spec, max_concurrency=8)
        self.write("settings.json", settings)
        self.args.extend(["--settings-file", "settings.json", "--check-site"])
        overlay = release_consumer.default_overlay()
        overlay["defaults"]["port"] = 8123
        self.write("alternate.json", overlay)
        site = self.root / "absent-site"
        envfile = Path(self.cluster.env["PULSAR_COLD_STORAGE_TEST_DOTENV"])
        envfile.write_text(f'PULSAR_FLARE_DIR="{site}"\nPULSAR_OVERLAY_PATH="{self.root}/alternate.json"\n')
        checked = self.cli()
        self.assertEqual(checked["ports"]["api_port"], 8123)
        self.assertNotIn(str(site), json.dumps(checked))
        requests = [json.loads(base64.b64decode(args[-1].split()[-1]))
                    for tool, args in self.cluster.calls() if tool == "ssh" and args[-1].startswith("python3 -I -B - ")]
        self.assertEqual([r["site_metadata"] for r in requests], [str(site)] * 3)
        ring = self.cluster.topology
        with patch.dict(os.environ, PULSAR_FLARE_DIR=str(site)):
            expected = launch_review.review(spec, settings, release_consumer.overlay_for_spec(overlay, spec),
                                            ring["topology_id"], [node["node_id"] for node in ring["nodes"]], 29800)
        self.assertEqual(checked["settings_id"], expected["settings_id"])

    def test_frozen_port_only_preserves_spec_and_changes_probe_targets(self):
        selected = self.frozen()
        ring = self.cluster.topology
        baseline = flare_plan.compile_frozen(selected, ring, api_port=8000)
        saved = {"schema_version": 1, "kind": "pulsar-topology-observation", "status": "saved",
                 "topology": ring, "nodes": [], "issues": []}
        ports = []

        def execute(script, args, **kwargs):
            if script == "scripts/topology.sh":
                return saved
            self.assertEqual(script, "scripts/flare-check.sh")
            for rank in range(4):
                target = json.loads((args[0]/f"target-{rank}").read_text())
                ports.append((target["api_port"], target["rendezvous_port"]))

        with patch.dict(os.environ, self.cluster.env):
            unchanged = flare_live.observe_spec(selected, execute, settings=document(selected))
            result = flare_live.observe_spec(selected, execute, settings=document(selected, api_port=8123))
        self.assertEqual(ports, [(8000, 29800)] * 4 + [(8123, 29800)] * 4)
        self.assertEqual(unchanged["plan_id"], canonical_json_digest(baseline))
        self.assertEqual(result["effective_spec_id"], selected["spec_id"])
        self.assertEqual(result["recipe_id"], baseline["recipe_id"])
        self.assertNotEqual(result["plan_id"], canonical_json_digest(baseline))

    def test_frozen_settings_reject_invalid_inputs_before_probing(self):
        self.assertEqual(self.cli("--settings-file", "settings.json", status=2)["code"], "usage_error")
        selected = self.frozen()
        flags = ["--settings-file", "settings.json"]
        for bad in (["--settings-file", ""], flags * 2, ["--settings-id", "a"*64]):
            self.assertEqual(self.cli(*bad, status=2)["code"], "usage_error")
        for settings in (document(selected, max_concurrency=33), document(selected, context_tokens=4096),
                         document(selected, api_port=29800), document(selected, served_name="custom"),
                         dict(document(selected), selected_spec_id="a"*64), None):
            with self.subTest(settings=settings):
                self.write("settings.json", settings)
                self.assertEqual(self.cli(*flags, status=2)["code"], "invalid_spec")
        self.assertFalse(self.cluster.calls())

    def test_frozen_selection_rejects_a_stale_plan_or_unsupported_overlay_before_probing(self):
        spec = self.frozen()
        ring = self.cluster.topology
        saved = {"schema_version": 1, "kind": "pulsar-topology-observation", "status": "saved",
                 "topology": ring, "nodes": [], "issues": []}
        def execute(script, args, **kwargs):
            self.assertEqual(script, "scripts/topology.sh")
            return saved

        with patch.dict(os.environ, self.cluster.env):
            with self.assertRaisesRegex(RuntimeError, "plan changed"):
                flare_live.observe_spec(spec, execute, expected_plan="b" * 64)
        overlay = release_consumer.default_overlay()
        overlay["defaults"]["port"] = 29800
        self.write("overlay.json", overlay)
        error = self.cli(status=2)
        self.assertIn("rendezvous port", error["message"])
        self.assertEqual(self.cluster.calls(), [])

    def test_frozen_site_metadata_names_missing_files_on_the_correct_nodes(self):
        self.frozen(private=True)
        site = self.root/"site"
        site.mkdir(mode=0o700)
        rows = self.site_rows(site)
        for rank in range(4):
            for key in requirements.site_files(rank):
                self.assertEqual(rows[rank, key]["reason"], "file_missing")
        self.assertNotIn((1, "api_key"), rows)
        self.assertEqual(rows[0, "api_key"]["blocks"], ["start"])
        result = self.cluster.run("flare", "check", *self.args, "--check-site", cwd=self.root)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertLessEqual(max(map(len, result.stdout.splitlines())), 44, result.stdout)
        text = " ".join(result.stdout.split())
        self.assertIn("private key on rank 0", text)
        self.assertIn("api-key", text)
        self.assertIn("Detailed inspection was not run", text)
        self.assertNotIn(str(site), text)
        self.assertNotIn("without a key", text)
        self.assertEqual(list(site.iterdir()), [])

    def test_frozen_rejects_mixed_and_ambiguous_inputs_before_observation(self):
        draft = self.args
        spec = self.frozen(private=True)
        sid = spec["spec_id"]
        for bad in (draft, ["--spec", sid], ["--spec-file", "candidate.json"],
                    ["--image-inspection", "absent"], ["--seccomp-profile", "absent"],
                    ["--node", "0"], ["--placement-nodes", "wrong"], ["--yes"]):
            with self.subTest(flags=bad):
                self.assertEqual(self.cli(*bad, status=2)["code"], "usage_error")
        for args in (["--spec", sid[:12]], ["--spec-file", "candidate.json"], [], ["--spec=" + sid[:12]]):
            self.args = args
            self.assertEqual(self.cli(status=2)["code"], "usage_error")
        self.args = ["--spec", "a"*64, "--spec-file", "candidate.json"]
        self.assertEqual(self.cli(status=2)["code"], "invalid_spec")
        self.args[1] = sid
        spec["recipe"]["package"]["memory_subtotals"][0] += 1
        self.write("candidate.json", spec)
        self.assertEqual(self.cli(status=2)["code"], "invalid_spec")
        self.assertFalse(self.cluster.calls())

    def test_confirmed_hosts_only_no_changes_and_offline_replay(self):
        originals = [path.read_bytes() for path in (self.cluster.config, self.cluster.path)]
        result = self.cli()
        self.assertNotIn("site_checks", result)
        contract = json.loads(self.cluster.run("contract", "--json").stdout)["result"]
        self.assertIn("flare.check", contract["operations"])
        self.assertEqual(contract["operation_outputs"]["flare.check"]["form"], "envelope")
        details = contract["engine_previews"]["flare"]
        self.assertEqual((details["check_kind"], details["check_schema_version"]),
                         (result["kind"], result["schema_version"]))
        self.assertEqual(result["kind"], "pulsar-flare-check")
        self.assertFalse(result["launch_supported"])
        self.assertFalse(result["offline_checks_passed"])
        self.assertEqual([n["status"] for n in result["nodes"]], ["observed"] * 4)
        self.assertEqual(result["fabric"]["bidirectional"], 8)
        self.assertEqual(len(result["fabric"]["pairs"]), 4)
        self.assertTrue(all(c["outcome"] == "pass" for c in result["host_checks"]))
        checks = outcomes(result)
        replay = ["--topology", self.cluster.path.name]
        for rank, report in enumerate(result["node_reports"]):
            self.assertEqual(report["node_id"], self.cluster.topology["nodes"][rank]["node_id"])
            self.assertEqual(report["plan_id"], result["plan_id"])
            for key in ("observed", "probe", "image", "memory", "service", "route" if rank else "ports"):
                self.assertEqual(checks[rank, key], "pass", key)
            for key in ("runtime", "snapshot", "trust"):
                self.assertEqual(set(report[key].values()), {None})
            for key in ("doctor", "storage", "runtime", "tcp-bind", "io-uring", "disk", "publisher"):
                self.assertEqual(checks[rank, key], "not_run")
            name = f"observation-{rank}"
            self.write(name, report)
            replay.extend(["--node-report", name])
        calls = self.cluster.calls()
        self.assertEqual([path.read_bytes() for path in (self.cluster.config, self.cluster.path)], originals)
        self.assertFalse((self.root/"state").exists())
        self.assertEqual(set(tool for tool, _ in calls), {"ssh", "python3", "ping"})
        remotes = []
        for tool, args in calls:
            if tool == "ssh":
                self.assertIn("StrictHostKeyChecking=yes", args)
                self.assertIn("UpdateHostKeys=no", args)
                self.assertIn(str(self.cluster.config), args)
                self.assertTrue(args[-1].startswith(("python3 - ", "python3 -I -B - ", "ping -I ")))
                if args[-1].startswith("python3 -I -B - "):
                    options = json.loads(base64.b64decode(args[-1].split()[-1]))
                    self.assertEqual(set(options), {"rank", "image", "head", "api_port", "rendezvous_port",
                                                   "control_ip", "control_interface", "rails", "view_root"})
                    self.assertEqual(options["image"], result["image"])
                    self.assertEqual(options["control_ip"], self.cluster.topology["nodes"][options["rank"]]["control"]["ip"])
                    remotes.append(options["rank"])
        self.assertEqual(remotes, [1, 2, 3])
        offline = self.cli(*replay, command=("spec", "plan"))
        self.assertEqual(offline["preflight"]["checks"], result["checks"])
        self.assertEqual(offline["plan_id"], result["plan_id"])
        self.assertEqual(self.cluster.calls(), calls)

    def site_rows(self, directory, *, change=None):
        self.cluster.env["PULSAR_FLARE_DIR"] = str(directory)
        for rank in range(4):
            facts = host(rank)
            with patch.object(flare_node, "read", return_value="0 0 65536"):
                facts.update(flare_node.site_facts({"rank": rank, "site_metadata": str(directory)}))
            if change:
                change(rank, facts)
            self.save(rank, facts)
        response = self.cli("--check-site")
        self.assertEqual(response["site_checks"]["schema_version"], 1)
        blocks = response["site_checks"]["host_blocks"]
        self.assertEqual(blocks["space_for_new_copy"], ["model.prepare"])
        self.assertEqual(blocks["identity"], ["model.acquire", "model.prepare", "start"])
        self.assertNotIn(str(directory), json.dumps(response))
        for report in response["node_reports"]:
            self.assertNotIn("site", report)
            self.assertNotIn("site_metadata", report)
        return {(row["rank"], row["id"]): row for row in response["site_checks"]["checks"]}

    def test_opt_in_site_metadata_all_ranks_and_alternate_site(self):
        site = self.root/"alternate"
        site.mkdir(mode=0o700)
        for key, name in requirements.FILES.items():
            (site/name).write_text("do-not-echo")
            (site/name).chmod(0o640)
        def snapshot():
            return {p: (p.stat().st_mode, p.stat().st_ctime_ns, p.read_bytes()) for p in site.iterdir()}
        saved = snapshot()
        rows = self.site_rows(site)
        self.assertTrue(all(r["outcome"] == "pass" for r in rows.values()), rows)
        for rank in range(4):
            expected = set(requirements.site_files(rank)) | {
                "site_directory", "uid_mapping", "destination_mount_writable", "destination_filesystem"}
            self.assertEqual({key for i, key in rows if i == rank}, expected)
        requests = [json.loads(base64.b64decode(args[-1].split()[-1]))
                    for tool, args in self.cluster.calls() if tool == "ssh" and args[-1].startswith("python3 -I -B - ")]
        self.assertEqual([item["site_metadata"] for item in requests], [str(site)] * 3)
        self.assertFalse(any("site" in item for item in requests))
        self.assertEqual(snapshot(), saved)
        self.assertFalse((self.root/"state").exists())
        (site/"api-key").unlink()
        rows = self.site_rows(site)
        self.assertEqual([key for key, row in rows.items() if row["outcome"] == "fail"], [(0, "api_key")])
        self.assertEqual(rows[0, "api_key"]["reason"], "file_missing")
        self.assertEqual(rows[0, "api_key"]["blocks"], ["start"])

    def test_missing_site_groups_causes_and_suppresses_dependent_checks(self):
        site = self.root/"missing"/"site"
        rows = self.site_rows(site)
        self.assertFalse(site.parent.exists())
        failures = [r for r in rows.values() if r["outcome"] == "fail"]
        self.assertEqual([(r["rank"], r["reason"]) for r in failures], [(i, "parent_missing") for i in range(4)])
        for (rank, name), row in rows.items():
            if name in requirements.FILES:
                self.assertEqual((row["outcome"], row["reason"], row["depends_on"], row["blocks"]),
                                 ("not_run", "prerequisite_failed", ["site_directory"], ["start"]))
        human = self.cluster.run("flare", "check", *self.args, "--check-site", cwd=self.root)
        self.assertEqual(human.returncode, 1)
        self.assertEqual(" ".join(human.stdout.split()).count("parent configuration directory"), 4)
        self.assertNotIn("api-key", human.stdout)
        self.assertLessEqual(max(map(len, human.stdout.splitlines())), 44)

    def test_unavailable_partial_and_untrusted_observations(self):
        def change(rank, facts):
            if rank == 0:
                facts["storage"]["read_only"] = True
                facts["site_metadata"]["uid_mapping"] = "uid_remapped"
            elif rank == 1:
                facts["storage"]["filesystem"] = "unknown"
                facts["site_metadata"]["uid_mapping"] = "uid_unmapped"
                facts["site_metadata"]["rank_config"] = "do-not-echo"
            elif rank == 2:
                facts["site_metadata"]["rank_config"] = "file_missing"
                facts["storage"]["filesystem"] = "nfs"
        self.cluster.env["TOPOLOGY_HOST_ERROR"] = str(self.physical(3))
        rows = self.site_rows(self.root, change=change)
        self.assertEqual(rows[0, "destination_mount_writable"]["reason"], "read_only")
        self.assertEqual(rows[0, "destination_mount_writable"]["blocks"], ["model.prepare"])
        self.assertEqual(rows[1, "destination_filesystem"]["outcome"], "not_run")
        self.assertEqual(rows[2, "destination_filesystem"]["reason"], "network_filesystem")
        for rank, reason in enumerate(("uid_remapped", "uid_unmapped")):
            row = rows[rank, "uid_mapping"]
            self.assertEqual((row["reason"], row["blocks"]), (reason, ["model.prepare", "start"]))
        self.assertEqual(rows[1, "rank_config"]["reason"], "observation_unavailable")
        self.assertEqual(rows[2, "rank_config"]["reason"], "file_missing")
        self.assertTrue(all(row["outcome"] == "not_run" for (rank, _), row in rows.items() if rank == 3))
        self.assertNotIn("start", flare_prerequisites.operations("space_for_new_copy"))
        self.assertIn("model.acquire", flare_prerequisites.operations("identity"))

    def test_no_probe_for_unsupported_arguments_or_bad_documents(self):
        for option in ("--topology", "--snapshot", "--node-report", "--draft", "--yes", "--stage", "--launch"):
            self.assertEqual(self.cli(option, "unused", status=2)["code"], "usage_error")
        self.write("draft", {})
        self.assertEqual(self.cli(status=2)["code"], "invalid_spec")
        self.assertEqual(self.cluster.calls(), [])

    def stage(self, *args, mode="ok", plan_id=None, status=0, tag="example/flare:verified"):
        self.cluster.env["TOPOLOGY_FLARE_EXPORT"] = mode
        expected = flare_plan.assess(*inputs(), ring=self.cluster.topology)["plan_id"]
        command = ("image", "stage", "--flare-plan", plan_id or expected, "--export-tag", tag)
        return self.cli(*args, command=command, status=status)

    def test_stage_preview_apply_and_idempotent_readback(self):
        self.cluster.env["PULSAR_FLARE_DIR"] = str(self.root/"missing"/"site")
        for rank, state in ((1, "missing"), (3, "digest_only")):
            self.save(rank, dict(host(rank), image={}, image_status=state))
        preview = self.stage("--plan")
        self.assertTrue(preview["preview"])
        self.assertEqual(preview["target_ranks"], [1, 3])
        self.assertFalse((self.root/"loaded").exists())
        applied = self.stage("--yes")
        self.assertFalse(applied["preview"])
        self.assertFalse(applied["launch_supported"])
        self.assertEqual(applied["plan_id"], preview["plan_id"])
        self.assertEqual(applied["state"], "ok")
        self.assertEqual([r["ok"] for r in applied["ranks"]], [True] * 4)
        self.assertEqual(self.stage("--yes")["target_ranks"], [])
        self.assertEqual((self.root/"loaded").read_text().splitlines(), [str(self.physical(i)) for i in (1, 3)])
        self.assertFalse(any("pull" in args or "docker pull" in args[-1] for _, args in self.cluster.calls()))

    def test_stage_rejects_other_plans_modes_and_placements(self):
        for args in ((), ("--plan", "--yes"), ("--yes", "--pull"), ("--yes", "--node", "rank-2"),
                     ("--yes", "--topology", "untrusted"), ("--yes", "--export-tag", "another/tag:bad"),
                     ("--plan", "--settings-file", "unused"),
                     ("--yes", "--spec-file", "unused"), ("--yes", "--pull-if-stream-incomplete")):
            self.assertEqual(self.stage(*args, status=2)["code"], "usage_error")
        self.assertEqual(self.stage("--yes", plan_id="a"*64, status=1)["code"], "prerequisite_failed")
        self.assertEqual(self.stage("--yes", tag="wrong/repository:wrong", status=2)["code"], "usage_error")
        self.assertEqual(self.cluster.calls(), [])

    def test_stage_refuses_unidentified_node_unknown_image_or_conflicting_tag(self):
        for rank in (1, 2, 3):
            self.save(rank, dict(host(rank), image={}, image_status="missing"))
        last = self.physical(3)
        self.stage("--yes", mode=f"collision-{last}", status=1)
        self.save(3, dict(host(3), image=None, image_status="unknown"))
        self.stage("--yes", status=1)
        self.save(3, host(3))
        self.cluster.env["TOPOLOGY_UNREACHABLE"] = str(last)
        self.stage("--yes", status=1)
        self.assertFalse((self.root/"loaded").exists())

    def test_stage_checks_reference_after_copy_and_never_falls_back_to_pull(self):
        self.save(2, dict(host(2), image={}, image_status="missing"))
        refused = self.stage("--yes", mode="lost-reference", status=1)
        self.assertIn("readback failed", refused["message"])
        self.assertEqual((self.root/"loaded").read_text().splitlines(), [str(self.physical(2))])

    def test_stage_requires_the_controller_image_and_valid_peer_identity(self):
        self.save(0, dict(host(0), image={}, image_status="missing"))
        self.save(1, dict(host(1), image={}, image_status="missing"))
        self.stage("--yes", status=1)
        self.save(0, host(0))
        other = host(2)
        other["image"]["Config"]["User"] = "root"
        self.save(2, other)
        self.stage("--yes", status=1)
        self.assertFalse((self.root/"loaded").exists())

    def test_stage_stops_before_next_peer_on_source_drift(self):
        for rank in (1, 2, 3):
            self.save(rank, dict(host(rank), image={}, image_status="missing"))
        self.stage("--yes", mode="drift", status=1)
        self.assertEqual((self.root/"loaded").read_text().splitlines(), [str(self.physical(1))])

    def test_untrusted_wrong_or_stale_membership_never_contacts_a_node(self):
        self.cluster.config.write_text("stale")
        self.assertEqual(self.cli(status=3)["code"], "check_incomplete")
        for index, options in enumerate((dict(nodes=2), dict(probes=ring_probes(4), enrolled=False))):
            folder = self.root/f"wrong-{index}"
            folder.mkdir()
            other = Fixture(folder, **options)
            self.cluster.env["CLUSTER_TOPOLOGY_FILE"] = str(other.path)
            self.cluster.env["CLUSTER_SSH_CONFIG_FILE"] = str(other.config)
            self.assertEqual(self.cli(status=1)["code"], "prerequisite_failed")
        self.assertFalse(self.cluster.calls())

    def test_failed_identity_unreachable_and_failed_remote_never_supply_facts(self):
        physical = self.physical(1)
        probe = dict(self.cluster.probes[physical], node_id="other")
        self.write(f"probe-{physical}.json", probe)
        self.cluster.env.update(TOPOLOGY_UNREACHABLE=str(self.physical(2)), TOPOLOGY_HOST_ERROR=str(self.physical(3)))
        result = self.cli()
        self.assertEqual([n["status"] for n in result["nodes"]],
                         ["observed", "identity_mismatch", "unreachable", "host_unavailable"])
        for report in result["node_reports"][1:]:
            self.assertIsNone(report["image"])
            self.assertIsNone(report["observed_at"])
            self.assertIsNone(report["service"]["service_absent"])
        checks = outcomes(result)
        self.assertEqual(checks[1, "identity"], "fail")
        self.assertEqual(checks[None, "fabric"], "not_run")
        self.assertEqual(checks[0, "image"], "pass")
        calls = self.cluster.calls()
        self.assertEqual(sum(tool == "ssh" and args[-1].startswith("python3 -I") for tool, args in calls), 1)
        self.assertNotIn("ping", [tool for tool, _ in calls])

    def test_unmanaged_containers_need_known_counts_and_an_idle_gpu(self):
        self.frozen(private=True)
        self.save(0, dict(host(0), running_containers=3))
        self.save(1, dict(host(1), running_containers=None))
        self.save(2, dict(host(2), running_containers=1, managed_containers=None))
        self.save(3, dict(host(3), running_containers=2, managed_containers=1))
        result = self.cli()
        self.assertEqual([r["service"]["service_absent"] for r in result["node_reports"]],
                         [True, None, None, False])
        self.assertEqual([outcomes(result)[i, "service"] for i in range(4)],
                         ["pass", "not_run", "not_run", "fail"])

        for rank, count in enumerate((0, 1, None, 0)):
            row = dict(host(rank), running_containers=1)
            row["gpu"]["compute_processes"] = count
            self.save(rank, row)
        result = self.cli()
        self.assertEqual([outcomes(result)[i, "service"] for i in range(4)],
                         ["pass", "fail", "not_run", "pass"])

    def test_conflicts_low_capacity_failed_fabric_and_unknowns(self):
        self.cluster.env["TOPOLOGY_PING_FAIL"] = self.cluster.topology["links"][0]["rails"][0]["a"]["ip"]
        row = host(0)
        row.update(running_containers=1, managed_containers=1, api_port_in_use=True, mem_available_bytes=1)
        row["storage"]["free_bytes"] = 1
        self.save(0, row)
        row = host(1)
        row.update(image={}, image_status="missing", running_containers=1, route_to_rank_zero=False)
        row["gpu"]["compute_processes"] = 2
        row["rails"][2]["matches_endpoint"] = False
        self.save(1, row)
        row = host(2)
        row.update(image=None, image_status="unknown", running_containers=None, managed_containers=None, route_to_rank_zero=None)
        row["gpu"]["compute_processes"] = None
        row["storage"]["filesystem"] = "nfs4"
        self.save(2, row)
        self.save(3, dict(host(3), rank=0))
        result = self.cli()
        self.assertEqual(result["fabric"]["bidirectional"], 7)
        checks = outcomes(result)
        for key in [(None, "fabric"), (0, "ports"), (0, "service"), (0, "memory"), (0, "space_for_new_copy"),
                    (1, "service"), (1, "image"), (1, "route"), (1, "roce"), (2, "space_for_new_copy")]:
            self.assertEqual(checks[key], "fail", key)
        for key in [(2, "service"), (2, "route"), (2, "image"), (3, "memory"), (3, "image")]:
            self.assertEqual(checks[key], "not_run", key)
        self.assertEqual(result["nodes"][3]["status"], "invalid_host")

    def test_human_report_fits_narrow_width(self):
        self.save(2, dict(host(2), image={}, image_status="digest_only"))
        response = self.cluster.run("flare", "check", *self.args, cwd=self.root)
        self.assertEqual(response.returncode, 1, response.stderr)
        self.assertIn("Launch disabled", response.stdout)
        for rank in range(4):
            self.assertIn(f"Rank {rank}", response.stdout)
        self.assertIn("image", response.stdout)
        self.assertIn("Digest listed", response.stdout)
        self.assertIn("8000", response.stdout)
        self.assertLessEqual(max(map(len, response.stdout.splitlines())), 44, response.stdout)

    def test_unverified_host_is_incomplete_and_cannot_be_used_as_a_spec(self):
        self.save(1, dict(host(1), image_status="unknown", image=None))
        result = self.cluster.run("flare", "check", *self.args, cwd=self.root)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("Incomplete", result.stdout)
        check = self.cli()
        before = self.cluster.calls()
        for observation in (check, check["node_reports"][0]):
            self.write("live.json", observation)
            for args, status in [(("spec", "verify", "--file", "live.json"), 2),
                                 (("spec", "freeze", "--draft", "live.json", "--manifest", "manifest"), 2),
                                 (("start", check["plan_id"], "--spec-file", "live.json", "--dry-run"), 1)]:
                response = self.cluster.run(*args, "--json", cwd=self.root)
                self.assertEqual(response.returncode, status, response.stderr)
                self.assertIn("Flare observation", json.loads(response.stdout)["error"]["message"])
        self.assertEqual(self.cluster.calls(), before)

    def test_no_silent_success_for_missing_topology_or_failed_validation(self):
        self.cluster.env["CLUSTER_TOPOLOGY_FILE"] = str(self.root/"missing")
        self.assertEqual(self.cli(status=1)["code"], "prerequisite_failed")
        self.assertFalse(self.cluster.calls())

    def test_reserve_and_explicit_budget_do_not_require_a_file_scan(self):
        self.cluster.env["PULSAR_HOT_RESERVE_BYTES"] = "-1"
        self.assertEqual(self.cli(status=3)["code"], "check_incomplete")
        self.assertFalse(self.cluster.calls())
        self.cluster.env.update(PULSAR_HOT_RESERVE_BYTES="128", PULSAR_HOT_BUDGET_BYTES=str(2**40))
        row = host(1)
        row["storage"]["free_bytes"] = 128
        self.save(1, row)
        result = self.cli()
        self.assertEqual(result["nodes"][1]["facts"]["storage"]["reserve_bytes"], 128)
        self.assertEqual(outcomes(result)[1, "space_for_new_copy"], "fail")
        self.assertEqual(outcomes(result)[0, "space_for_new_copy"], "not_run")

    def test_default_reserve_changes_a_tight_disk_result(self):
        row = host(1)
        row["storage"]["free_bytes"] = self.cli()["snapshot_bytes_per_node"]
        self.save(1, row)
        result = self.cli()
        self.assertEqual(result["nodes"][1]["facts"]["storage"]["reserve_bytes"], 2 * 1024**4 * 5 // 100)
        self.assertEqual(outcomes(result)[1, "space_for_new_copy"], "fail")
        self.assertEqual(outcomes(result)[0, "space_for_new_copy"], "pass")


class HostProbe(unittest.TestCase):
    def setUp(self):
        self.reference = image_inspection()["RepoDigests"][0]

    def test_read_only_queries_and_no_private_metadata(self):
        def output(*args):
            if args[:3] == ("docker", "context", "inspect"):
                return "unix:///var/run/docker.sock"
            if args[:2] == ("docker", "ps"):
                return "ab12|true\nfe00|"
            if args[:3] == ("docker", "image", "inspect"):
                self.assertEqual(args[-1], self.reference)
                return json.dumps(image_inspection())
            self.fail(args)

        with patch.object(flare_node, "output", side_effect=output), patch.dict("os.environ", {}, clear=True):
            summary, status, total, managed = flare_node.docker(self.reference)
        self.assertEqual((status, total, managed), ("inspected", 2, 1))
        self.assertNotIn("Env", summary["Config"])
        self.assertEqual(summary["RepoDigests"], [self.reference])
        self.assertNotIn("do-not-echo", json.dumps(summary))
        raw = image_inspection()
        raw["Config"].update(Entrypoint=["secret-command"], Healthcheck={"Test": "secret-data"},
                             Volumes={"secret-path": {}}, User="secret-user", StopSignal="secret-signal")
        self.assertNotIn("secret", json.dumps(flare_node.image_summary(raw, self.reference)))

    def test_missing_digest_alternate_name_failed_daemon_and_bad_image(self):
        other = "sha256:" + "a" * 64
        digest = self.reference.split("@")[1]
        for rows, status in [("", "missing"), (other + "|other@<none>", "missing"),
                             (other + "|other@" + digest, "digest_only"), (digest + "|<none>@<none>", "digest_only"),
                             (None, "unknown"), ("bad", "unknown"), (other + "|" + self.reference, "unknown")]:
            with self.subTest(rows=rows), patch.object(flare_node, "output", side_effect=[None, rows]) as run:
                self.assertEqual(flare_node.image(self.reference), (None if status == "unknown" else {}, status))
                self.assertEqual([call.args[:3] for call in run.call_args_list],
                                 [("docker", "image", "inspect"), ("docker", "image", "ls")])
        for raw in ("{}", "null", "not-json"):
            with patch.object(flare_node, "output", return_value=raw):
                self.assertEqual(flare_node.image(self.reference), (None, "unknown"))
        with patch.dict("os.environ", {"DOCKER_HOST": "tcp://example.invalid"}, clear=True), \
                patch.object(flare_node, "output") as run:
            self.assertEqual(flare_node.docker(self.reference), (None, "unknown", None, None))
            run.assert_not_called()

    def test_observed_process_count_and_missing_query(self):
        for pids, expected in [(None, None), ("N/A", None), ("", 0), ("234\n123", 2)]:
            with patch.object(flare_node, "output", side_effect=["123.4, 12.1", pids]) as run:
                gpu = flare_node.gpu()
                self.assertEqual(gpu["compute_processes"], expected)
                self.assertEqual(gpu["count"], 1)
                self.assertEqual(gpu["compute_capability"], "12.1")
                self.assertTrue(all(call.args[0] == "nvidia-smi" and call.args[1].startswith("--query-")
                                    for call in run.call_args_list))

    def test_gid_selection_prefers_3_then_first_mapped_ipv4_with_rocev2(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            port = root/"infiniband/roce0/ports/1"

            def put(file, text):
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(text)

            def add(index, kind, text):
                put(port/f"gid_attrs/types/{index}", kind)
                put(port/f"gid_attrs/ndevs/{index}", "fab0")
                put(port/f"gids/{index}", text)

            endpoint = {"hca": "roce0", "netdev": "fab0", "ip": "192.0.2.1"}
            put(port/"state", "4: ACTIVE")
            put(root/"net/fab0/mtu", "1500")
            put(root/"infiniband/roce0/device/vendor", "0x15b3")
            put(root/"infiniband/roce0/device/device", "0x1021")
            good = "0000:0000:0000:0000:0000:ffff:c000:0201"
            add(3, "RoCE v1", good)
            add(1, "RoCE v2", "2001:0db8:0000:0000:0000:0000:0000:0001")
            add(4, "RoCE v2", good)
            result = flare_node.rail(endpoint, root, root)
            self.assertEqual((result["active"], result["gid_index"], result["matches_endpoint"]), (True, 4, True))
            self.assertEqual((result["mtu"], result["cx7"]), (1500, True))
            add(2, "RoCE v2", good)
            self.assertEqual(flare_node.rail(endpoint, root, root)["gid_index"], 2)
            add(3, "RoCE v2", good[:-1] + "2")
            result = flare_node.rail(endpoint, root, root)
            self.assertEqual((result["gid_index"], result["matches_endpoint"]), (3, False))
            with self.assertRaises(ValueError):
                flare_node.rail(dict(endpoint, hca=".."), root, root)

    def test_passive_ports_distinguish_only_complete_time_wait_evidence(self):
        header = "sl local_address rem_address st"
        closing = "\n0: 00000000:1F40 00000000:0000 06"
        listener = closing[:-2] + "0A"
        other = listener.replace("1F40", "1F41")
        cases = [
            (header, header, "free"),
            (header + other, header, "free"),
            (header + closing * 3, header, "closing"),
            (header, header + closing, "closing"),
            (header + closing + listener, header, "busy"),
            (header + closing, header + listener, "busy"),
            (header, header + closing[:-2] + "01", "busy"),
            (header + closing, None, "busy"),
            (header, "invalid", "unknown"),
            (header + closing + "\nbad", header, "busy"),
            (header + closing[:-2] + "XX", header, "busy"),
        ]
        for ipv4, ipv6, expected in cases:
            with self.subTest(expected=expected, tables=(ipv4, ipv6)), patch.object(
                    flare_node, "read", side_effect=[ipv4, ipv6] * 2), patch("socket.socket") as sock:
                self.assertEqual(flare_node.tcp_port_state(8000), expected)
                self.assertIs(flare_node.tcp_in_use(8000), None if expected == "unknown" else expected != "free")
                sock.assert_not_called()

    def test_tcp_observations_require_both_families_and_never_bind(self):
        header = "sl local_address rem_address st"
        listener = header + "\n0: 00000000:1F40 00000000:0000 0A"
        for files, expected in [([header, header], False), ([header, listener], True),
                                ([None, header], None), ([header, "malformed"], None), ([None, listener], True)]:
            with patch.object(flare_node, "read", side_effect=files), patch("socket.socket") as sock:
                self.assertIs(flare_node.tcp_in_use(8000), expected)
                sock.assert_not_called()

    def test_route_requires_matching_source_address_interface_and_target(self):
        query = dict(head="192.0.2.1", control_ip="192.0.2.2", control_interface="control0")
        route = dict(dev="control0", prefsrc=query["control_ip"], dst=query["head"])
        for reply, expected in [([route], True), ([dict(route, dev="other")], False),
                                ([dict(route, prefsrc=query["head"])], False), ([], None), (None, None)]:
            with patch.object(flare_node, "output", return_value=json.dumps(reply)) as run:
                self.assertIs(flare_node.route(query), expected)
                run.assert_called_once_with("ip", "-j", "-4", "route", "get", query["head"])

    def test_storage_observation_never_creates_the_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"nested"/"views"
            with patch.object(flare_node, "output", return_value="ext4"):
                storage = flare_node.storage(str(path))
            self.assertFalse(storage["root_exists"])
            self.assertFalse(path.parent.exists())
            self.assertEqual(storage["filesystem"], "ext4")
            self.assertIsNone(flare_node.storage("relative"))

    def test_host_evidence_cannot_override_unknown_or_failed_conditions(self):
        links = {"bidirectional": 8, "expected": 8}
        for count, cap, disabled, expected, kernel in [(1, None, 1, "not_run", "not_run"),
                                                      (2, "12.1", 2, "fail", "fail"),
                                                      (1, "12.0", 0, "fail", "pass")]:
            data = host(1)
            data["gpu"].update(count=count, compute_capability=cap)
            data["io_uring_disabled"] = disabled
            facts = flare_live._facts(data, 1)
            checks = flare_live.host_checks({"snapshot_bytes_per_node": 1},
                [{"rank": 1, "status": "observed", "facts": facts}], links)
            result = {c["id"]: c["outcome"] for c in checks}
            self.assertEqual((result["gpu_architecture"], result["host_io_uring"]), (expected, kernel))
        for key, value in [("managed_containers", 1), ("mem_available_bytes", True),
                           ("rails", []), ("rank", False), ("kernel", "invalid\n")]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                flare_live._facts(dict(host(0), **{key: value}), 0)


class SiteMetadata(unittest.TestCase):
    def test_standalone_program_and_default_skip(self):
        root = Path(__file__).resolve().parents[1]
        code = (root/"release_spec/flare_requirements.py").read_text() + (root/"scripts/flare_node.py").read_text()
        # Run only the site helper in isolation. Never perform real host discovery.
        code = code[:code.rindex('if __name__ == "__main__":')]
        with tempfile.TemporaryDirectory() as raw:
            code += "print(json.dumps(site_observations(1, sys.argv[1])))"
            probe = subprocess.run(["python3", "-I", "-B", "-", raw], input=code, cwd=raw,
                                   capture_output=True, text=True, timeout=10)
            self.assertEqual(probe.returncode, 0, probe.stderr)
            self.assertEqual(json.loads(probe.stdout), dict(site_directory="ok", rank_config="file_missing",
                                                           publisher_trust="file_missing", seccomp="file_missing"))
        with patch.object(flare_node, "site_observations", side_effect=AssertionError), \
                patch.object(flare_node, "read", side_effect=AssertionError):
            self.assertEqual(flare_node.site_facts({"rank": 0}), {})

    def test_stat_only_and_fail_closed_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def check():
                return flare_node.site_observations(0, str(root/"site"))
            self.assertEqual(check()["site_directory"], "directory_missing")
            site = root/"site"
            site.symlink_to(root)
            self.assertEqual(check()["site_directory"], "unsafe_path")
            site.unlink()
            site.mkdir(mode=0o700)
            with patch.object(os, "access", return_value=False):
                self.assertEqual(check()["site_directory"], "access_denied")
            site.chmod(0o777)
            self.assertEqual(check()["site_directory"], "unsafe_permissions")
            site.chmod(0o700)
            (site/"api-key").write_text("do-not-echo")
            (site/"api-key").chmod(0o644)
            (site/"flare.toml").symlink_to(site/"api-key")
            os.mkfifo(site/"trust.toml")
            (site/"seccomp-io-uring.json").write_text("do-not-echo")
            (site/"seccomp-io-uring.json").chmod(0o644)
            with patch.object(os, "open", wraps=os.open) as opened, patch("builtins.open", side_effect=AssertionError), \
                    patch.object(flare_node, "site_file", side_effect=AssertionError):
                reasons = check()
            self.assertTrue(all(call.args[1] & os.O_DIRECTORY and call.args[1] & os.O_PATH
                                for call in opened.call_args_list))
            self.assertEqual(reasons, dict(site_directory="ok", api_key="unsafe_permissions",
                                           rank_config="unsafe_path", publisher_trust="invalid_file_type", seccomp="ok"))
            self.assertNotIn("api_key", flare_node.site_observations(3, str(site)))
            (site/"api-key").write_bytes(b"")
            (site/"api-key").chmod(0o640)
            (site/"trust.toml").unlink()
            (site/"trust.toml").mkdir()
            self.assertEqual(check()["api_key"], "file_empty")
            self.assertEqual(check()["publisher_trust"], "invalid_file_type")

    def test_full_validation_refuses_a_replaced_file_before_reading(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp)/"api-key"
            key.write_bytes(b"old")
            key.chmod(0o640)
            original = os.access

            def swap(name, *args, **kwargs):
                if name == key.name:
                    key.rename(key.with_suffix(".old"))
                    key.write_bytes(b"new")
                    key.chmod(0o640)
                return original(name, *args, **kwargs)

            with patch.object(os, "access", side_effect=swap), patch("builtins.open", side_effect=AssertionError):
                result = flare_node.site_observations(0, tmp, site={"directory": tmp})
            self.assertEqual(result["api_key"], "observation_unavailable")
