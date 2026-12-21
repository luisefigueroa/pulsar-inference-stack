"""The real Flare lifecycle on synthetic hosts, containers, files and HTTP."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from release_spec import flare
from scripts import container_runtime, flare_plan, service_verification
from tests.support.service_cluster import ROOT, ServiceCluster
from tests.test_flare_live import host
from tests.test_flare_plan import inputs, image_inspection, node_reports
from tests.test_flare_preview import responses


# Only the temporary copy of the Stack imports this fixture. Keep the HTTP
# transport in-process. Docker's simulated filter is a tiny JSON document.
HTTP_DOUBLE = r'''
import http.client
import json
import os
from pathlib import Path
import urllib.request

root = Path(os.environ["SERVICE_FIXTURE"])


class Answer:
    def __init__(self, status, body=None):
        self.status = status
        self.body = json.dumps(body).encode()

    def read(self, count):
        return self.body[:count]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


class Connection(http.client.HTTPConnection):
    sock = None

    def __init__(self, address, port, timeout):
        assert address == os.environ["SERVICE_HEALTHY"] and port == int(os.environ.get("FIXTURE_API_PORT", "8000")) and timeout == 3

    def request(self, method, path, body, headers):
        auth = headers.get("Authorization")
        if auth is not None:
            assert auth == "Bearer fixture-only-marker"
        with (root / "trace.log").open("a") as f:
            print("api", method, path, "private" if auth else "public", file=f)
        sample = json.loads((root / "responses").read_text())
        fail = os.environ.get("SERVICE_API_FAILS")
        if path == "/health":
            assert not auth
            self.answer = Answer(200, sample["health"]["body"])
        elif path == "/v1/models":
            self.answer = Answer(200, sample["models"]["body"]) if auth or fail == "public" else Answer(401)
        else:
            assert (method, path) == ("POST", "/v1/completions") and auth
            payload = json.loads(body)
            assert payload["max_tokens"] == 4 and not payload["stream"] and "temperature" not in payload
            self.answer = Answer(500 if fail == "completion" else 200, {
                "object": "text_completion", "model": payload["model"],
                "choices": [{"text": "4", "finish_reason": "stop"}]})

    def getresponse(self):
        return self.answer

    def close(self):
        pass


http.client.HTTPConnection = Connection


def public_health(opener, request, *, timeout):
    assert timeout == 3 and request.get_method() == "GET"
    port = os.environ.get("FIXTURE_API_PORT", "8000")
    assert request.full_url == "http://" + os.environ["SERVICE_HEALTHY"] + ":" + port + "/health"
    assert not request.has_header("Authorization")
    with (root / "trace.log").open("a") as f:
        print("api GET /health public", file=f)
    return Answer(200)


urllib.request.OpenerDirector.open = public_health
'''

SITE_DOUBLE = r'''
import os
import socket
import sys


def no_network(*args, **kwargs):
    raise AssertionError("physical connection attempted")


socket.socket.connect = no_network
if sys.argv[0].endswith("runtime_binding.py"):
    sys.path.insert(0, os.environ["SERVICE_STACK"])
    from scripts import flare_runtime
    flare_runtime.SECCOMP_JSON_SHA256 = flare_runtime.canonical_json_digest({})
if sys.argv[0] == "-m" or sys.argv[0].endswith("service_status.py"):
    import fixture_api
'''


def install(cluster, *, version="0.7.4"):
    root = cluster.root
    stack = cluster.install()
    # Use actual all-rank readback. Only collection of host facts is replaced.
    shutil.copy2(ROOT / "scripts" / "observe-serving.sh", stack / "scripts" / "observe-serving.sh")
    (stack / "scripts" / "flare-check.sh").write_text('set -eu\ncp "$SERVICE_FIXTURE"/host-data/* "$1"/\n')
    site = root / "site"
    site.mkdir(mode=0o700)
    (site / "api-key").write_text("fixture-only-marker\n")
    (site / "api-key").chmod(0o600)
    doubles = root / "doubles"
    doubles.mkdir()
    (doubles / "sitecustomize.py").write_text(SITE_DOUBLE)
    (doubles / "fixture_api.py").write_text(HTTP_DOUBLE)
    cluster.env.update(SERVICE_FLARE="1", SERVICE_HEALTHY=cluster.nodes[0]["control"]["ip"],
                       SERVICE_STACK=str(stack), PULSAR_FLARE_DIR=str(site), PYTHONPATH=str(doubles),
                       VLLM_API_KEY="vllm-private", API_KEY="site-private")
    data = inputs(sharded=True, version=version)
    spec = flare.freeze(*data)
    (root / "spec.json").write_text(json.dumps(spec))
    plan = flare_plan.assess(*data, ring=cluster.topology)
    image = image_inspection(spec["recipe"]["image_digest"])
    image["Id"] = "sha256:" + "e" * 64
    image["Config"]["Env"] = []
    (root / "flare-image.json").write_text(json.dumps(image))
    (root / "responses").write_text(json.dumps(responses()))
    directory = root / "host-data"
    directory.mkdir()
    (directory / "storage-policy").write_text("\n\n")
    (directory / "fabric-checked").touch()
    (directory / "links").write_text("".join("pair\t{}\t{}\t2\t2\n".format(*link["ranks"])
                                             for link in cluster.topology["links"]))
    for i, report in enumerate(node_reports(plan, cluster.fixture)):
        observation = dict(host(i), image=image, site=dict(seccomp=True, rank_config=True, snapshot_access=True,
                                                          publisher_trust=True, api_key=True))
        if i:
            del observation["site"]["api_key"]
        observation["site_reasons"] = dict.fromkeys(
            (set(observation["site"]) - {"snapshot_access"}) | {"site_directory", "uid_mapping"}, "ok")
        (directory / f"host-{i}").write_text(json.dumps(observation))
        (directory / f"probe-{i}").write_text(json.dumps(report["probe"]))
        (directory / f"answered-{i}").touch()
        (directory / f"time-{i}").write_text(report["observed_at"])
        (root / f"doctor-{cluster.node_id(i)}.json").write_text(json.dumps(report["doctor"]))
        (root / f"inspect-{cluster.node_id(i)}.json").write_text(json.dumps(data[-1]))
    cluster.write()
    return spec


class FlareServing(unittest.TestCase):
    def setUp(self, *, version="0.7.4"):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.cluster = ServiceCluster(self.root)
        self.spec = install(self.cluster, version=version)
        self.name = self.spec["spec_id"]

    def start(self, *args, **env):
        return self.cluster.start(self.name, "--spec-file", str(self.root / "spec.json"), *args, **env)

    def edited_start(self, *args, **env):
        from tests.test_launch_settings import document
        self.cluster.env["FIXTURE_API_PORT"] = "8123"
        sample = responses()
        sample["models"]["body"]["data"][0]["flare"]["max_concurrency"] = 8
        (self.root / "responses").write_text(json.dumps(sample))
        path = self.root / "settings.json"
        edits = document(self.spec, max_concurrency=8, api_port=8123,
                         kv_cache={"mode": "shared_tokens", "tokens": 131072})
        path.write_text(json.dumps(edits))
        flags = ("--settings-file", str(path))
        dry = self.start(*flags, "--dry-run", "--json")
        self.success(dry)
        return self.start(*flags, "--settings-id", json.loads(dry.stdout)["result"]["settings_id"], *args, **env)

    def menu(self, script, *args, **env):
        stack = self.cluster.install()
        return subprocess.run([stack / "scripts" / script, *args], cwd=stack, text=True,
                              env={**self.cluster.env, "BASH_ENV": str(self.root / "start-env.sh"), **env},
                              capture_output=True, timeout=120)

    def observe(self, command, *args, **env):
        result = self.cluster.pulsar(command, self.name, *args, "--json",
                                     BASH_ENV=str(self.root / "start-env.sh"), **env)
        self.success(result)
        return json.loads(result.stdout)["result"]

    def success(self, result):
        self.assertEqual(result.returncode, 0, result.stderr[-2000:] + result.stdout[-1200:])
        for secret in ("fixture-only-marker", "vllm-private", "site-private", "Traceback", "Error in sitecustomize"):
            self.assertNotIn(secret, result.stderr + result.stdout)

    def test_dry_run_does_not_start_diagnostics_or_model(self):
        result = self.start("--dry-run", "--json")
        self.success(result)
        document = json.loads(result.stdout)["result"]
        self.assertEqual(document["lifecycle_action"], "dry-run")
        self.assertEqual(document["effective_spec"], self.spec)
        for check in ("memory", "plan", "preflight", "image", "model-files"):
            self.assertEqual([c["outcome"] for c in document["checks"] if c["id"] == check], ["pass"])
        self.assertFalse(self.cluster.remaining())
        self.assertFalse(any(args[0] == "run" for _, args in self.cluster.calls()["docker"]))
        self.assertFalse(any(line.startswith("api ") for line in self.cluster.trace()))

    def test_cluster_dry_run_prints_both_plan_formats_without_launching(self):
        from tests.test_launch_settings import resolve
        edited, _ = resolve(self.spec, kv_cache={"mode": "context"})
        path = self.root / "preview-spec.json"
        for spec in (self.spec, edited):
            with self.subTest(spec=spec["spec_id"]):
                path.write_text(json.dumps(spec))
                result = self.menu("../cluster/start-cluster.sh", spec["spec_id"], "--spec-file", str(path),
                                   "--dry-run")
                self.success(result)
                self.assertIn("RANKS", result.stdout)
                self.assertEqual(result.stdout.count("docker run "), 4)
                self.assertIn("API key file on rank 0", result.stdout)
                self.assertFalse(self.cluster.store.records("services") or self.cluster.remaining())
                self.assertFalse(any("diagnostic " in line for line in self.cluster.trace()))
                self.assertFalse(any(cmd[0] == "run" for _, cmd in self.cluster.calls()["docker"]))

    def test_edited_dry_run_uses_the_reviewed_ports_and_never_writes_a_service(self):
        self.check_edited_preview()

    def check_edited_preview(self):
        from tests.test_launch_settings import document
        from scripts import launch_review
        path = self.root / "settings.json"
        edits = document(self.spec, max_concurrency=8, api_port=8123,
                         kv_cache={"mode": "shared_tokens", "tokens": 131072})
        path.write_text(json.dumps(edits))
        args = ("--settings-file", str(path), "--json")
        plan = self.root / "preview.json"
        result = self.start(*args, "--dry-run", PULSAR_LAUNCH_PLAN_OUT=str(plan))
        self.success(result)
        outcome = json.loads(result.stdout)["result"]
        saved = container_runtime.validate_plan(json.loads(plan.read_text()))
        self.assertEqual(outcome["api_port"], 8123)
        self.assertEqual(saved["schema_version"], 8)
        self.assertEqual(saved["port"], 8123)
        self.assertEqual(saved["master_port"], 29800)
        self.assertEqual(outcome["effective_spec"], saved["spec"])
        self.assertEqual(outcome["spec_id"], saved["spec_id"])
        self.assertNotEqual(outcome["spec_id"], self.name)
        stack = self.cluster.install()
        with patch.dict("os.environ", PULSAR_FLARE_DIR=self.cluster.env["PULSAR_FLARE_DIR"]):
            review = launch_review.review(self.spec, edits, launch_review.site_entry(self.spec, stack),
                                          saved["topology_id"], [r["node_id"] for r in saved["ranks"]], 29800)
        self.assertEqual(outcome["launch_settings"], review)
        self.assertNotIn("preview_only", review)
        self.assertTrue(review["api_auth"])
        self.assertEqual(outcome["settings_id"], review["settings_id"])
        self.assertEqual([msg for msg in self.cluster.trace() if msg.startswith("port ")],
                         ["port 8123 on local", "port 29800 on local"])
        blocked = self.start(*args, "--dry-run", SERVICE_BUSY_PORT="8123:local")
        self.refused(blocked)
        self.assertIn("port_in_use", blocked.stdout)
        self.assertEqual(json.loads(blocked.stdout)["error"]["settings_id"], outcome["settings_id"])
        for flags in ((), ("--settings-id", "f"*64), ("--settings-id", "f"*64, "--dry-run")):
            result = self.start(*args, *flags)
            self.refused(result)
            self.assertIn("settings_id" if flags else "settings-id", result.stderr + result.stdout)
        self.assertEqual(self.cluster.remaining(), [])
        self.assertFalse(any(args[0] == "run" for _, args in self.cluster.calls()["docker"]))
        self.assertFalse(any(line.startswith("api ") for line in self.cluster.trace()))

    def test_defaults_in_a_settings_file_still_require_a_dry_run(self):
        from tests.test_launch_settings import document
        path = self.root / "defaults.json"
        path.write_text(json.dumps(document(self.spec, api_port=8000, kv_cache={"mode": "memory"})))
        args = ("--settings-file", str(path), "--json")
        result = self.start(*args, "--dry-run")
        self.success(result)
        data = json.loads(result.stdout)["result"]
        self.assertTrue(data["matches_selected_spec"])
        self.refused(self.start(*args))
        self.assertFalse(any(args[0] == "run" for _, args in self.cluster.calls()["docker"]))
        self.success(self.start(*args, "--settings-id", data["settings_id"]))
        self.assertEqual(self.cluster.store.records("service-plans")[0]["schema_version"], 7)

    def test_site_port_without_settings_uses_the_site_default(self):
        from scripts.release_consumer import default_overlay
        overlay = default_overlay()
        path = self.root / "alternate-site.json"
        overlay["defaults"]["port"] = 29800
        path.write_text(json.dumps(overlay))
        result = self.start("--json", PULSAR_OVERLAY_PATH=str(path))
        self.refused(result)
        self.assertIn("rendezvous port", result.stdout + result.stderr)
        self.assertFalse(self.cluster.calls()["docker"])
        overlay["defaults"]["port"] = 8181
        path.write_text(json.dumps(overlay))
        for flags in (("--dry-run",), ()):
            result = self.start(*flags, "--json", PULSAR_OVERLAY_PATH=str(path), FIXTURE_API_PORT="8181")
            self.success(result)
            data = json.loads(result.stdout)["result"]
            self.assertEqual(data["api_port"], 8181)
            self.assertTrue(data["matches_selected_spec"])
        self.assertIn("port 8181 on local", self.cluster.trace())

    def test_reviewed_port_taken_between_start_checks_and_launch(self):
        with (self.root / "start-env.sh").open("a") as script:
            script.write('\nif [[ ${0##*/} = start-cluster.sh ]]; then SERVICE_BUSY_PORT=8123:local; fi\n')
        result = self.edited_start("--json")
        self.refused(result)
        detail, = json.loads(result.stdout)["error"]["details"]
        self.assertEqual((detail["blocker"], detail["port"]), ("port_in_use", 8123))
        self.assertFalse(self.cluster.store.records("services") or self.cluster.remaining())

    def test_extended_cache_spec_uses_the_new_plan_even_at_defaults(self):
        from tests.test_launch_settings import resolve
        spec, _ = resolve(self.spec, kv_cache={"mode": "context"})
        (self.root / "spec.json").write_text(json.dumps(spec))
        self.name = spec["spec_id"]
        self.success(self.start("--json"))
        self.assertEqual(self.cluster.store.records("service-plans")[0]["schema_version"], 8)

    def test_start_observe_status_and_stop(self):
        self.check_lifecycle()

    def check_lifecycle(self):
        receipt = self.root / "started.ids"
        result = self.start("--json", _PULSAR_START_IDS_OUT=str(receipt))
        self.success(result)
        start = json.loads(result.stdout)["result"]
        self.assertEqual(start["lifecycle_action"], "start")
        self.assertEqual(start["effective_spec"], self.spec)
        containers = self.cluster.remaining()
        self.assertEqual([c["node"] for c in containers], [self.cluster.node_id(i) for i in range(4)])
        self.assertEqual(receipt.read_text().splitlines(), [c["id"] for c in containers])
        self.assertEqual([line for line in self.cluster.trace() if line.startswith("api ")], [
            "api GET /health public", "api GET /v1/models public", "api GET /v1/models private",
            "api POST /v1/completions private"])
        self.assertEqual(sum("diagnostic " in line for line in self.cluster.trace()), 8)
        self.assertLess(self.cluster.trace().index("verify all snapshot bytes"),
                        self.cluster.trace().index("node-0 diagnostic doctor"))
        for marker in ("fixture-only-marker", "vllm-private", "site-private"):
            self.assertNotIn(marker, json.dumps(self.cluster.calls()))
        inventory = self.cluster.pulsar("inventory", "--json")
        self.success(inventory)
        services = json.loads(inventory.stdout)["services"]
        self.assertEqual([s["state"] for s in services], ["running"])
        self.assertTrue(services[0]["safe_to_stop"])
        logs = self.cluster.pulsar("logs", self.name, "--tail", "1")
        self.success(logs)
        self.assertEqual(logs.stdout.count("fixture engine log line"), 4)
        # The internal Status switch must have no effect on public Observe.
        observed = self.observe("observe", "--full", PULSAR_STATUS_CHECK="1")
        self.assertEqual(observed["service_id"], start["service_id"])
        self.assertEqual(observed["launch_plan_id"], self.cluster.store.records("services")[0]["plan_id"])
        plan = self.cluster.store.get("service-plans", observed["launch_plan_id"])
        ids = [c["id"] for c in containers]
        ranks = observed["ranks"]
        for key, value in (("launch_plan_id", "a" * 64), ("api_url", "http://127.0.0.1:8000"),
                           ("ranks", [*ranks[:-1], {**ranks[-1], "container_id": "a" * 64}])):
            with self.subTest(changed=key), self.assertRaises(service_verification.Unverified):
                service_verification.confirm(plan, {**observed, key: value}, ids)
        self.assertEqual(self.cluster.trace().count("api GET /v1/models private"), 1)
        self.assertNotIn(str(self.root / "site"), json.dumps(observed))
        status = self.observe("status")
        self.assertTrue(status["verified"] and status["healthy"], str(status)[:500])
        self.assertEqual(status["state"], "running")
        self.assertEqual([r["container_id"] for r in status["ranks"]], [c["id"] for c in self.cluster.remaining()])
        self.assertEqual(self.cluster.trace().count("api GET /v1/models private"), 2)
        self.assertEqual(self.cluster.trace().count("api POST /v1/completions private"), 1)
        self.success(self.cluster.pulsar("stop", self.name, "--json"))
        self.assertEqual(self.cluster.remaining(), [])
        self.assertEqual(self.cluster.store.records("services"), [])
        stops = [(node, args) for node, args in self.cluster.calls()["docker"] if args[0] == "stop"]
        self.assertEqual(len(stops), 4)
        self.assertEqual(stops[0], (containers[0]["node"], ["stop", "--time", "60", containers[0]["id"]]))
        self.assertCountEqual(self.cluster.removed(), [(c["node"], c["id"]) for c in containers])

    def host_ipc_labels(self, *ranks):
        return {self.cluster.node_id(rank): "disable" for rank in ranks}

    def assert_label_reports(self, labels):
        expected = {f"node-{self.cluster.position_of(node)} docker reports label={label}"
                    for node, label in labels.items()}
        actual = {line.removesuffix(" over ssh") for line in self.cluster.trace() if "docker reports label=" in line}
        self.assertEqual(actual, expected)

    def test_host_ipc_label_on_every_rank_through_stop(self):
        labels = self.host_ipc_labels(0, 1, 2, 3)
        self.cluster.env["SERVICE_FLARE_LABELS"] = json.dumps(labels)
        self.success(self.start("--json"))
        self.assert_label_reports(labels)
        containers = self.cluster.remaining()
        self.assertEqual([c["node"] for c in containers], list(labels))
        for c in containers:
            options = c["argv"][:c["argv"].index(c["image"])]
            self.assertNotIn("label=disable", [arg.removeprefix("--security-opt=") for arg in options])
        for command in ("observe", "status"):
            self.cluster.forget_calls()
            result = self.observe(command)
            self.assertEqual([r["container_id"] for r in result["ranks"]], [c["id"] for c in containers])
            if command == "status":
                self.assertTrue(result["verified"] and result["healthy"])
            self.assert_label_reports(labels)
        self.success(self.cluster.pulsar("stop", self.name, "--json"))
        removals = [(node, args) for node, args in self.cluster.calls()["docker"] if args[0] == "rm"]
        self.assertCountEqual(removals, [(c["node"], ["rm", c["id"]]) for c in containers])
        self.assertCountEqual(self.cluster.removed(), [(c["node"], c["id"]) for c in containers])
        self.assertFalse(self.cluster.remaining())
        self.assertFalse(self.cluster.store.records("services"))

    def test_mixed_daemons_and_failed_inspection_leave_the_same_service(self):
        labels = self.host_ipc_labels(0, 2)
        self.cluster.env["SERVICE_FLARE_LABELS"] = json.dumps(labels)
        self.success(self.start("--json"))
        self.assert_label_reports(labels)
        before = self.cluster.remaining()
        records = self.cluster.store.records("services")
        self.cluster.forget_calls()
        invalid = {**labels, self.cluster.node_id(3): "type:other"}
        failed = self.cluster.pulsar("observe", self.name, "--json", SERVICE_FLARE_LABELS=json.dumps(invalid),
                                     BASH_ENV=str(self.root / "start-env.sh"))
        self.refused(failed)
        self.assertEqual(json.loads(failed.stdout)["error"]["code"], "prerequisite_failed")
        self.assertIn("rank 3: Flare security options differ", failed.stdout + failed.stderr)
        status = self.observe("status", SERVICE_FLARE_LABELS=json.dumps(invalid))
        self.assert_label_reports(invalid)
        self.assertFalse(status["verified"])
        self.assertIsNone(status["api_url"])
        self.assertIsNone(status["healthy"])
        self.assertFalse(any(line.startswith("api ") for line in self.cluster.trace()))
        self.assertFalse(any(args[0] in ("run", "start", "restart", "stop", "rm", "kill")
                             for _, args in self.cluster.calls()["docker"]))
        self.assertEqual(self.cluster.remaining(), before)
        self.assertEqual(self.cluster.store.records("services"), records)
        recovered = self.observe("status")
        self.assertTrue(recovered["verified"] and recovered["healthy"])
        self.assertEqual([r["container_id"] for r in recovered["ranks"]], [c["id"] for c in before])

    def test_unexpected_daemon_label_during_start_rolls_back_the_started_ids(self):
        labels = self.host_ipc_labels(0, 1, 2)
        labels[self.cluster.node_id(3)] = "type:other"
        receipt = self.root / "started.ids"
        result = self.start("--json", SERVICE_FLARE_LABELS=json.dumps(labels), _PULSAR_START_IDS_OUT=str(receipt))
        self.refused(result)
        self.assert_label_reports(labels)
        record, = json.loads(result.stdout)["error"]["details"]
        self.assertEqual((record["blocker"], record["cleanup"]), ("flare_readiness_failed", "removed"))
        self.assertFalse(any(line.startswith("api ") for line in self.cluster.trace()))
        ids = receipt.read_text().splitlines()
        self.assertEqual(len(ids), 4)
        started = [(self.cluster.node_id(rank), cid) for rank, cid in enumerate(ids)]
        removals = [(node, args) for node, args in self.cluster.calls()["docker"] if args[0] == "rm"]
        self.assertCountEqual(removals, [(node, ["rm", "-f", cid]) for node, cid in started])
        self.assertCountEqual(self.cluster.removed(), started)
        self.assertFalse(self.cluster.remaining())
        self.assertFalse(self.cluster.store.records("services"))

    def test_menu_dry_run_checks_flare_ports_without_replacing_an_existing_service(self):
        c = self.cluster
        self.success(self.start())
        before = c.remaining()
        c.forget_calls()
        result = self.start("--dry-run", "--json", _PULSAR_CHECK_BLOCKED_PORTS="1", SERVICE_BUSY_PORT="29800:local")
        self.refused(result)
        details = json.loads(result.stdout)["error"]["details"]
        self.assertEqual([item["blocker"] for item in details], ["service_exists", "port_in_use"])
        self.assertNotIn("--replace", result.stdout)
        self.assertEqual([msg for msg in c.trace() if msg.startswith("port ")],
                         ["port 8000 on local", "port 29800 on local"])
        self.assertEqual(c.remaining(), before)
        self.assertFalse(c.removed() or c.calls()["runs"])

    def test_service_menu_uses_the_recorded_flare_endpoint_and_public_health(self):
        c = self.cluster
        self.success(self.start())
        selection = self.root / "selected.json"
        status = self.root / "health.json"
        inventory = c.pulsar("inventory", "--json")
        self.success(inventory)
        selection.write_text(inventory.stdout)
        url = "http://" + c.nodes[0]["control"]["ip"] + ":8000"
        c.forget_calls()
        with self.subTest(action="request"):
            result = self.menu("service-check.sh", "request", self.name, selection, COLUMNS="44")
            self.success(result)
            self.assertIn(url + "/v1/completions", result.stdout)
            self.assertIn("FLARE_API_KEY", result.stdout)
            self.assertNotIn("VLLM_API_KEY", result.stdout)
            self.assertIn("-H @-", result.stdout)
        with self.subTest(action="health"):
            self.success(self.menu("service-check.sh", "health", self.name, selection, status))
            data = json.loads(status.read_text())
            self.assertEqual(data["endpoint"]["api_url"], url)
            self.assertTrue(data["healthy"])
            self.assertTrue(data["endpoint"]["api_auth"])
            self.assertEqual([s for s in c.trace() if s.startswith("api ")], ["api GET /health public"])
        with self.subTest(action="verify"):
            c.forget_calls()
            self.success(self.menu("service-check.sh", "verify", self.name, selection))
            self.assertFalse(any(s.startswith("api ") for s in c.trace()))

    def test_menu_stop_uses_only_reviewed_ids_and_keeps_the_record_on_failure(self):
        c = self.cluster
        self.success(self.start())
        before = c.remaining()
        script = "stop-reviewed.sh"
        preview = self.menu(script, "preview", "stop", self.name)
        self.success(preview)
        args = ("apply", preview.stdout.splitlines()[0], "stop", self.name)
        c.containers = c.remaining()
        c.containers[-1]["id"] = "a" * 64
        c.write()
        self.refused(self.menu(script, *args))
        self.assertFalse(c.removed())
        c.containers = before
        c.write()
        # The plan and labels stay the same when a container changes during Stop.
        changed = self.menu(script, *args, SERVICE_CHANGE_AT_LOOKUP=c.node_id(3))
        self.refused(changed)
        self.assertIn("reviewed Flare containers changed", changed.stderr + changed.stdout)
        self.assertFalse(any(cmd[0] in ("stop", "rm") for _, cmd in c.calls()["docker"]))
        self.assertNotEqual(c.remaining()[-1]["id"], before[-1]["id"])
        c.write()
        c.forget_calls()
        result = self.menu(script, *args, SERVICE_STOP_FAILS=c.node_id(1))
        self.refused(result)
        self.assertEqual(c.remaining(), before[1:])
        self.assertTrue(c.store.records("services"))
        self.refused(self.menu(script, *args))
        preview = self.menu(script, "preview", "stop-all")
        self.success(preview)
        self.success(self.menu(script, "apply", preview.stdout.splitlines()[0], "stop-all"))
        self.assertFalse(c.remaining() or c.store.records("services"))
        removals = [(node, args) for node, args in c.calls()["docker"] if args[0] in ("stop", "rm")]
        expected = [(row["node"], cmd) for row in before
                    for cmd in (["stop", "--time", "60", row["id"]], ["rm", row["id"]])]
        # The interrupted peer received Stop again with the new approval.
        self.assertEqual(removals, expected[:3] + expected[2:])

    def test_reviewed_stop_returns_interrupt_and_retries_only_remaining_ranks(self):
        c = self.cluster
        self.success(self.start())
        before = c.remaining()
        script = "stop-reviewed.sh"
        for operation, rank in (("stop", 1), ("rm", 2)):
            preview = self.menu(script, "preview", "stop", self.name)
            self.success(preview)
            result = self.menu(script, "apply", preview.stdout.splitlines()[0], "stop", self.name,
                               SERVICE_FAIL_AT=operation, SERVICE_FAIL_NODE=c.node_id(rank))
            self.refused(result)
            self.assertEqual(result.returncode, 130, result.stderr)
            self.assertTrue(c.store.records("services"))
            self.assertEqual(c.removed(), [(row["node"], row["id"]) for row in before[:rank]])
            expected = before[rank:]
            if operation == "rm":
                expected[0] = dict(expected[0], state="exited")
            self.assertEqual(c.remaining(), expected)
        self.success(c.pulsar("stop", self.name))
        self.assertEqual(c.removed(), [(row["node"], row["id"]) for row in before])
        self.assertFalse(c.remaining() or c.store.records("services"))

    def test_stop_requires_inspection_of_every_listed_flare_rank(self):
        c = self.cluster
        self.success(self.start())
        before = c.remaining()
        records = c.store.records("services")
        c.forget_calls()
        for node, status in ((3, 1), (3, 130), (0, 130)):
            with self.subTest(node=node, status=status):
                result = c.pulsar("stop", self.name, SERVICE_FAIL_NODE=c.node_id(node),
                                  SERVICE_FAIL_AT="inspect", SERVICE_FAIL_STATUS=str(status))
                self.refused(result)
                self.assertFalse(any(cmd[0] in ("stop", "rm") for _, cmd in c.calls()["docker"]))
                self.assertEqual(c.remaining(), before)
                self.assertEqual(c.store.records("services"), records)
                self.assertEqual(result.returncode, status, result.stderr)

    def test_stop_checks_the_last_flare_launch_label_before_stopping_any_rank(self):
        c = self.cluster
        self.success(self.start())
        before = c.remaining()
        records = c.store.records("services")
        preview = self.menu("stop-reviewed.sh", "preview", "stop", self.name)
        self.success(preview)
        approved = preview.stdout.splitlines()[0]
        # The name and plan searches agree. The final inspect can still disagree,
        # or its label reader can fail after printing the correct plan.
        hook = self.root / "last-label.sh"
        hook.write_text(r'''
. "$SERVICE_FIXTURE/start-env.sh"
eval "_read_plan() $(declare -f container_launch_plan_field | tail -n +2)"
container_launch_plan_field() {
  if [[ $1 != *"$LAST_ID"* ]]; then _read_plan "$@"; return; fi
  if [ "$READ_STATUS" = 0 ]; then printf '%064d\n' 1; return; fi
  _read_plan "$@" || return $?
  return "$READ_STATUS"
}
''')
        c.forget_calls()
        for action, status, message in (
                ("named", 0, "has a different launch plan"),
                ("named", 1, "cannot read the launch plan label"),
                ("named", 130, ""),
                ("all", 130, ""),
                ("reviewed", 130, "")):
            with self.subTest(action=action, status=status):
                env = dict(BASH_ENV=str(hook), LAST_ID=before[-1]["id"], READ_STATUS=str(status))
                if action == "reviewed":
                    result = self.menu("stop-reviewed.sh", "apply", approved, "stop", self.name, **env)
                else:
                    args = ("--all", "--yes") if action == "all" else (self.name,)
                    result = c.pulsar("stop", *args, **env)
                self.refused(result)
                self.assertEqual(c.remaining(), before)
                self.assertEqual(c.store.records("services"), records)
                self.assertFalse(any(cmd[0] in ("stop", "rm") for _, cmd in c.calls()["docker"]))
                self.assertEqual(result.returncode, status or 1, result.stderr)
                if message:
                    self.assertIn(message, result.stderr + result.stdout)

    def test_status_fails_closed_and_stop_all_uses_recorded_ownership(self):
        self.success(self.start())
        status = self.observe("status", SERVICE_API_FAILS="public")
        self.assertTrue(status["verified"])
        self.assertFalse(status["healthy"])
        self.assertEqual(self.cluster.trace().count("api GET /v1/models private"), 1)
        self.cluster.forget_calls()
        fallback = self.observe("status", SERVICE_FLARE_DRIFT=self.cluster.node_id(2))
        self.assertFalse(fallback["verified"])
        self.assertIsNone(fallback["api_url"])
        self.assertIsNone(fallback["healthy"])
        self.assertFalse(any(line.startswith("api ") for line in self.cluster.trace()))
        self.success(self.cluster.pulsar("stop", "--all", "--yes", "--json"))
        self.assertEqual(len(self.cluster.removed()), 4)
        self.assertFalse(self.cluster.store.records("services"))
        self.assertFalse(any(args[:2] == ["rm", "-f"] for _, args in self.cluster.calls()["docker"]))

    def test_failures_before_and_during_launch(self):
        for option in ("--replace", "--accept-memory-warn", "--pull-image", "--skip-preflight"):
            with self.subTest(option=option):
                self.refused(self.start(option))
        self.assertFalse(self.cluster.calls()["runs"])
        self.refused(self.start(SERVICE_RUN_FAILS=self.cluster.node_id(2)))
        self.assertEqual([node for node, _ in self.cluster.calls()["runs"]],
                         [self.cluster.node_id(i) for i in (0, 1)])
        self.assertEqual(len(self.cluster.removed()), 2)
        self.assertFalse(self.cluster.remaining())
        self.assertFalse(self.cluster.store.records("services"))

    def refused(self, result):
        self.assertNotEqual(result.returncode, 0, result.stdout[-500:])
        self.assertNotIn("READY", result.stdout)
        for marker in ("Traceback", "Error in sitecustomize", "fixture-only-marker", "site-private", "vllm-private"):
            self.assertNotIn(marker, result.stderr + result.stdout)

    def test_readiness_failure_rolls_back_only_the_started_ids(self):
        result = self.start("--json", SERVICE_API_FAILS="completion")
        self.refused(result)
        record, = json.loads(result.stdout)["error"]["details"]
        self.assertEqual((record["blocker"], record["stage"], record["cleanup"], record["fix"]),
                         ("flare_readiness_failed", "launch", "removed", None))
        self.assertIn("api POST /v1/completions private", self.cluster.trace())
        self.assertEqual(len(self.cluster.removed()), 4)
        self.assertFalse(self.cluster.remaining())
        self.assertFalse(self.cluster.store.records("services"))

    def test_drift_cannot_use_the_key_and_failed_cleanup_remains_stoppable(self):
        peer = self.cluster.node_id(2)
        result = self.start("--json", SERVICE_FLARE_DRIFT=peer, SERVICE_RM_KEEPS=peer)
        self.refused(result)
        record, = json.loads(result.stdout)["error"]["details"]
        self.assertEqual(record["cleanup"], "unconfirmed")
        self.assertTrue(record["fix"].startswith("./pulsar stop "))
        self.assertFalse(any(line.startswith("api ") for line in self.cluster.trace()))
        self.assertEqual([c["node"] for c in self.cluster.remaining()], [peer])
        self.assertTrue(self.cluster.store.records("services"))
        self.success(self.cluster.pulsar("stop", self.name, "--json"))
        self.assertFalse(self.cluster.remaining())
        self.assertFalse(self.cluster.store.records("services"))

    def test_same_ring_record_with_no_containers_blocks_preview_and_diagnostics(self):
        from scripts.service_state import save
        from tests.test_flare_runtime import plan_inputs
        facts, prepared = plan_inputs(self.spec, self.cluster.topology)
        plan = container_runtime.build_plan(self.spec, self.name, facts, prepared)
        save(self.cluster.store, plan)
        for args in (("--dry-run",), ()):
            with self.subTest(args=args):
                result = self.start(*args, "--json")
                self.refused(result)
                detail, = json.loads(result.stdout)["error"]["details"]
                self.assertEqual(detail["blocker"], "service_exists")
                self.assertIn("record", detail["message"])
                self.assertTrue(self.cluster.recorded(plan))
                self.assertFalse(any("diagnostic " in line for line in self.cluster.trace()))
                self.assertFalse(self.cluster.remaining())
        self.success(self.cluster.pulsar("stop", self.name, "--json"))
        self.assertFalse(self.cluster.store.records("services"))
        self.success(self.start("--dry-run", "--json"))

    def test_interrupted_start_stop_refuses_uncertain_ownership_then_retries(self):
        self.refused(self.start(SERVICE_AFTER_RANK="2", SERVICE_AFTER_RANK_DOES="interrupt"))
        owned = self.cluster.remaining()
        self.assertEqual(len(owned), 3)
        self.assertFalse(self.cluster.removed())
        self.refused(self.cluster.pulsar("stop", self.name, "--json", SERVICE_UNREACHABLE=self.cluster.node_id(3)))
        self.assertFalse(self.cluster.removed())
        changed = self.cluster.remaining()
        changed[-1]["labels"][container_runtime.PLAN_LABEL] = "f" * 64
        self.cluster.containers = changed
        self.cluster.write()
        self.refused(self.cluster.pulsar("stop", self.name, "--json"))
        self.assertFalse(self.cluster.removed())
        self.cluster.containers = owned
        self.cluster.write()
        self.refused(self.cluster.pulsar("stop", self.name, "--json", SERVICE_STOP_FAILS=self.cluster.node_id(1)))
        self.assertTrue(self.cluster.store.records("services"))
        self.success(self.cluster.pulsar("stop", self.name, "--json"))
        self.assertFalse(self.cluster.remaining())
        self.assertFalse(self.cluster.store.records("services"))

    def test_mismatched_signature_binding_fails_before_any_serving_container(self):
        path = self.root / f"inspect-{self.cluster.node_id(3)}.json"
        changed = json.loads(path.read_text())
        changed["core"]["envelope_sha256"] = "f" * 64
        path.write_text(json.dumps(changed))
        self.refused(self.start())
        self.assertEqual(sum("diagnostic " in line for line in self.cluster.trace()), 8)
        self.assertFalse(self.cluster.calls()["runs"])
        self.assertFalse(self.cluster.store.records("services"))

    def test_start_requires_fresh_site_results_and_groups_missing_parent(self):
        path = self.root / "host-data" / "host-2"
        data = json.loads(path.read_text())
        for key in ("seccomp", "rank_config", "publisher_trust"):
            data["site"][key] = False
            data["site_reasons"][key] = "prerequisite_failed"
        data["site_reasons"]["site_directory"] = "parent_missing"
        path.write_text(json.dumps(data))
        other = self.root / "host-data" / "host-1"
        unavailable = json.loads(other.read_text())
        unavailable["site_reasons"]["uid_mapping"] = "fixture-only-marker"
        other.write_text(json.dumps(unavailable))
        result = self.start("--json")
        self.refused(result)
        message = json.loads(result.stdout)["error"]["details"][0]["message"]
        self.assertIn("rank 2 site_directory (parent_missing", message)
        self.assertNotIn("rank 2 rank_config", message)
        self.assertIn("rank 1 uid_mapping (observation_unavailable", message)
        self.assertFalse(any(args[0] == "run" for _, args in self.cluster.calls()["docker"]))

    def test_bad_site_files_stop_before_diagnostics(self):
        path = self.root / "host-data" / "host-1"
        changed = json.loads(path.read_text())
        changed["site"]["publisher_trust"] = False
        path.write_text(json.dumps(changed))
        result = self.start()
        self.refused(result)
        self.assertIn("rank 1 publisher_trust", result.stdout + result.stderr)
        self.assertFalse(any(args[0] == "run" for _, args in self.cluster.calls()["docker"]))

    def test_full_verification_failure_prevents_diagnostics_and_start(self):
        result = self.start(SERVICE_FULL_VERIFY_FAILS="1")
        self.refused(result)
        self.assertIn("verify all snapshot bytes", self.cluster.trace())
        self.assertFalse(any(args[0] == "run" for _, args in self.cluster.calls()["docker"]))
        self.assertFalse(self.cluster.store.records("services"))

    def test_unmanaged_peer_survives_start_and_stop(self):
        self.check_unmanaged_peer()

    def check_unmanaged_peer(self):
        peer = {"node": self.cluster.node_id(2), "id": "f" * 64, "name": "unrelated",
                "labels": {}, "state": "running"}
        self.cluster.containers = [peer]
        self.cluster.write()
        path = self.root / "host-data" / "host-2"
        host_data = dict(json.loads(path.read_text()), running_containers=1)
        path.write_text(json.dumps(host_data))
        self.success(self.start("--dry-run", "--json"))
        self.assertEqual(self.cluster.remaining(), [peer])
        self.success(self.start("--json"))
        self.assertIn(peer, self.cluster.remaining())
        self.success(self.cluster.pulsar("stop", self.name, "--json"))
        self.assertEqual(self.cluster.remaining(), [peer])
        self.assertEqual(len(self.cluster.removed()), 4)

    def test_unmanaged_peer_does_not_bypass_start_checks(self):
        path = self.root / "host-data" / "host-2"
        baseline = dict(json.loads(path.read_text()), running_containers=1)
        for managed, processes, reason in [(1, 0, "service_absent"), (None, 0, "service_absent"),
                                           (0, 1, "gpu_idle"), (0, None, "gpu_idle")]:
            with self.subTest(managed=managed, processes=processes):
                row = dict(baseline, managed_containers=managed,
                           gpu=dict(baseline["gpu"], compute_processes=processes))
                path.write_text(json.dumps(row))
                result = self.start("--dry-run", "--json")
                self.refused(result)
                self.assertIn(f"rank 2 {reason}", json.loads(result.stdout)["error"]["details"][0]["message"])
        self.assertFalse(any(args[0] == "run" for _, args in self.cluster.calls()["docker"]))

    def test_low_memory_on_one_peer_prevents_start(self):
        path = self.root / "host-data" / "host-2"
        changed = json.loads(path.read_text())
        changed["mem_available_bytes"] = self.spec["recipe"]["package"]["memory_subtotals"][2]
        path.write_text(json.dumps(changed))
        result = self.start("--dry-run", "--json")
        self.refused(result)
        self.assertIn("rank 2 available memory", result.stdout + result.stderr)
        self.assertFalse(any(args[0] == "run" for _, args in self.cluster.calls()["docker"]))

    def test_private_snapshot_fails_before_diagnostics(self):
        path = self.root / "host-data" / "host-3"
        changed = json.loads(path.read_text())
        changed["site"]["snapshot_access"] = False
        path.write_text(json.dumps(changed))
        result = self.start("--dry-run", "--json")
        self.refused(result)
        details = json.loads(result.stdout)["error"]["details"]
        self.assertIn("rank 3 snapshot_access", details[0]["message"])
        self.assertIn("model.safetensors", details[0]["message"])
        self.assertFalse(any(args[0] == "run" for _, args in self.cluster.calls()["docker"]))


class FlareServing077(unittest.TestCase):
    """Repeat the CLI and ownership checks with an independent 0.7.7 installation."""

    def setUp(self):
        self.fixture = FlareServing()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp(version="0.7.7")
        self.assertEqual(self.fixture.spec["recipe"]["engine"]["version"], "0.7.7")

    def test_edited_preview(self):
        self.fixture.check_edited_preview()

    def test_lifecycle(self):
        self.fixture.check_lifecycle()

    def test_unmanaged_peer(self):
        self.fixture.check_unmanaged_peer()

    def test_warning_blocks_start_without_disclosing_report(self):
        f = self.fixture
        path = f.root / f"doctor-{f.cluster.node_id(3)}.json"
        report = json.loads(path.read_text())
        report["all_verified"] = False
        report["checks"].append({"status": "warn", "actual": "private-marker"})
        path.write_text(json.dumps(report))
        result = f.start("--json")
        f.refused(result)
        self.assertIn("doctor reported a warning", result.stderr)
        self.assertNotIn("private-marker", result.stdout + result.stderr)
        self.assertFalse(f.cluster.calls()["runs"])
