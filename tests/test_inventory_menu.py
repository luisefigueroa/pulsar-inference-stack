"""Inventory navigation with synthetic snapshots and public-command doubles."""
import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import inventory_menu
from tests import test_catalog as catalog_tests
from tests.test_container_runtime import fixture

ROOT = Path(__file__).resolve().parents[1]
SPEC = "a" * 64
CATALOG = [{"spec_id": SPEC, "model_id": "example/model", "nodes": 1}]


def managed(data):
    """Give every rank the Pulsar-managed label that stop --all selects by."""
    for service in data["services"]:
        for rank in service["ranks"]:
            rank["labels"] = {"io.pulsar.gb10.managed": "true"}
    return data


def other(name, ownership="unknown"):
    """A running container outside the catalog."""
    return {"service_id": name, "conf": None, "container_name": name, "state": "running",
            "ownership": ownership, "safe_to_stop": False, "ranks": [{"rank": None, "node": "head"}]}


OUTSIDE = "c" * 64


def outside(conf=OUTSIDE, *, node="head", safe=True):
    """A Pulsar-managed service whose spec is not in the catalog, as inventory reports one.

    Its served name and port come from the container's command, so the port is text.
    """
    service = snapshot(conf, node=node, safe=safe)["services"][0]
    service.update(served_name="experiment-model", api_port="8001", expected_nodes=1)
    return service


def snapshot(spec=SPEC, *, count=1, safe=True, state="running", node="worker"):
    nodes = {
        "head": {"node_id": "node-0", "hostname": "fixture-local", "confirmed": True, "probe_status": "ok"},
        "worker": {"node_id": "node-1", "hostname": "fixture-remote", "confirmed": True, "probe_status": "ok"},
    }
    ranks = ([{"rank": "single", "node": node}] if count == 1 else
             [{"rank": str(i), "node": key} for i, key in enumerate(nodes)])
    return {"schema_version": 1, "generated_at": "2026-09-05T00:00:00Z", "nodes": nodes,
            "worker": {"status": "ok"}, "unmanaged_gpu_processes": [],
            "services": [{"service_id": spec, "conf": spec, "state": state,
                          "ownership": "managed", "safe_to_stop": safe, "ranks": ranks}]}


class Projection(unittest.TestCase):
    def test_only_published_specs_get_actions_without_probing(self):
        data = snapshot()
        data["services"] += snapshot("f" * 64)["services"]
        before = copy.deepcopy(data)
        with patch("subprocess.run", side_effect=AssertionError("projection must not probe")):
            projected = inventory_menu.project(data, CATALOG)
        self.assertEqual(set(projected), {SPEC})
        self.assertEqual(projected[SPEC]["node_id"], "node-1")
        self.assertEqual(data, before)
        # R4: a Pulsar service outside the catalog has its own view, without Detailed status.
        self.assertFalse(any(line.startswith("status\t") for line in inventory_menu.view(data, CATALOG, "f" * 64)))
        with self.assertRaises(inventory_menu.ServiceNotObserved):
            inventory_menu.view(data, CATALOG, "e" * 64)

    def test_single_node_actions_keep_observed_placement(self):
        lines = inventory_menu.view(snapshot(), CATALOG, SPEC)
        self.assertIn(f"status\t{SPEC}\tnode-1", lines)
        self.assertIn(f"stop\t{SPEC}\tnode-1", lines)
        self.assertTrue(any("fixture-remote" in line for line in lines))

    def test_multi_node_stop_has_no_single_node_override(self):
        catalog = [{**CATALOG[0], "nodes": 2}]
        data = snapshot(count=2, state="partial")
        data["services"][0]["ranks"].pop()
        lines = inventory_menu.view(data, catalog, SPEC)
        self.assertIn(f"stop\t{SPEC}\t-", lines)
        # TUI-43: the question names the observed nodes, as the catalog's Stop does.
        question = next(line for line in lines if line.startswith("confirm\t"))
        self.assertIn("Stop and remove the service containers of", question)
        self.assertIn("Model files, pins and archives are kept.", question)

    def test_unsafe_or_ambiguous_services_do_not_offer_stop(self):
        unsafe = snapshot(safe=False)
        unknown = snapshot(); unknown["nodes"]["worker"].pop("node_id")
        ambiguous = snapshot(); ambiguous["services"][0]["ranks"] += [{"rank": "single", "node": "head"}]
        legacy = snapshot(); legacy["services"][0]["ownership"] = "legacy"
        for data in (unsafe, unknown, ambiguous, legacy):
            with self.subTest(data=data):
                lines = inventory_menu.view(data, CATALOG, SPEC)
                self.assertFalse(any(line.startswith(("stop\t", "confirm\t")) for line in lines))
                self.assertTrue(any(line.startswith("status\t") for line in lines))

    def test_unobserved_nodes_do_not_turn_empty_inventory_into_confirmed_absence(self):
        data = snapshot(); data["services"] = []
        data["nodes"]["worker"]["probe_status"] = "unreachable"
        text = " ".join(" ".join(inventory_menu.view(data, CATALOG)).split())
        self.assertIn("Unobserved nodes may still be running services", text)

    def test_missing_node_inventory_is_rejected(self):
        data = snapshot(); data["nodes"] = {}
        with self.assertRaises(ValueError):
            inventory_menu.view(data, CATALOG)

    def test_labels_and_headers_fit_narrow_terminals(self):
        catalog = [{**CATALOG[0], "model_id": "example/" + "long-model-" * 12}]
        for width in (32, 44, 80):
            with self.subTest(width=width):
                lines = inventory_menu.view(snapshot(state="degraded"), catalog, width=width)
                for line in lines:
                    fields = line.split("\t")
                    if fields[0] == "header":
                        self.assertLessEqual(len(fields[1]), width)
                    if fields[0] == "service":
                        self.assertLessEqual(len(fields[2]), width - 2)
                        self.assertIn(SPEC[:12], fields[2])


    # TUI-77: the age, the nodes in rank order, and what each row runs on.
    def test_distinct_machines_remain_visible_when_their_names_match(self):
        catalog = [{**CATALOG[0], "nodes": 2}]
        live = snapshot(count=2)
        live["nodes"]["head"]["hostname"] = live["nodes"]["worker"]["hostname"] = "same"
        live["services"].append(outside())
        managed(live)
        self.assertEqual(inventory_menu.project(live, catalog)[SPEC]["hosts"], ["same [node-0]", "same [node-1]"])
        self.assertEqual(inventory_menu.project_others(live, catalog)[OUTSIDE]["hosts"], ["same [node-0]"])
        question = inventory_menu.stop_all_question(live, {SPEC: catalog[0]})
        self.assertIn("same [node-0], same [node-1]", question)

    def test_observed_age_and_nodes_in_rank_order(self):
        catalog = [{**CATALOG[0], "nodes": 2}]
        data = snapshot(count=2)
        data["services"][0]["ranks"] = [{"rank": "1", "node": "head"}, {"rank": "0", "node": "worker"}]
        now = datetime(2026, 9, 5, 0, 5, 30, tzinfo=timezone.utc)
        text = "\n".join(inventory_menu.view(data, catalog, SPEC, width=80, now=now))
        self.assertIn("Observed  5 minutes ago (00:00 UTC)", text)
        self.assertIn("Nodes observed fixture-remote, fixture-local", text)
        data["generated_at"] = "not a time"
        self.assertIn("Observed  not a time", "\n".join(inventory_menu.view(data, catalog, SPEC)))

    def test_service_rows_name_the_node_count_and_api_port(self):
        data = snapshot()
        data["services"][0]["api_port"] = 8001
        data["services"][0]["ranks"][0]["observed_api_port"] = 8000
        labels = lambda data, catalog, width: [line.split("\t")[2] for line in
                                               inventory_menu.view(data, catalog, width=width)
                                               if line.startswith("service\t")]
        # The port the container runs with, not today's configuration.
        self.assertEqual(labels(data, CATALOG, 80), [f"RUNNING [{SPEC[:12]}] example/model · 1 node · port 8000"])
        del data["services"][0]["ranks"][0]["observed_api_port"]
        self.assertEqual(labels(data, CATALOG, 80), [f"RUNNING [{SPEC[:12]}] example/model · 1 node · port 8001"])
        partial = snapshot(count=2, state="partial"); partial["services"][0]["ranks"].pop()
        self.assertEqual(labels(partial, [{**CATALOG[0], "nodes": 2}], 80),
                         [f"PARTIAL [{SPEC[:12]}] example/model · 1 of 2 nodes"])
        # Narrow terminals keep the model's name before the details.
        self.assertEqual(labels(data, CATALOG, 50), [f"RUNNING [{SPEC[:12]}] example/model · 1 node"])
        self.assertEqual(labels(data, CATALOG, 44), [f"RUNNING [{SPEC[:12]}] example/model"])

    def assert_home_port(self, data, expected):
        rows = inventory_menu.view(data, CATALOG, width=120, from_home=True)
        row = next(line for line in rows if line.startswith(("service\t", "other\t")))
        _, spec, label, selection = row.split("\t")
        details = "\n".join(inventory_menu.view(data, CATALOG, spec, selected=selection, width=120))
        if expected is None:
            self.assertNotIn(" · port ", label)
            self.assertNotIn("API port", details)
        else:
            self.assertIn(f" · port {expected}", label)
            self.assertIn(f"API port  {expected}\n", details)

    def test_home_inventory_never_substitutes_the_configured_port(self):
        for spec in (SPEC, OUTSIDE):
            with self.subTest(spec=spec):
                data = snapshot(spec)
                service = data["services"][0]
                service["api_port"] = 9123
                self.assert_home_port(data, None)
                service["ranks"][0]["observed_api_port"] = 8123
                self.assert_home_port(data, 8123)

    def test_home_inventory_requires_one_observed_api_role(self):
        data = snapshot(count=2)
        service = data["services"][0]
        first, second = service["ranks"]
        first["observed_api_port"] = 8123
        second["observed_api_port"] = 8234
        service["ranks"].reverse()
        self.assert_home_port(data, 8123)
        with self.subTest("missing API rank"):
            service["ranks"] = [second]
            self.assert_home_port(data, None)
        with self.subTest("independent launches"):
            service["ranks"] = [first, second]
            first["rank"] = second["rank"] = "single"
            self.assert_home_port(data, None)

    def test_home_inventory_omits_invalid_ports_and_exited_api_containers(self):
        data = snapshot()
        rank = data["services"][0]["ranks"][0]
        for port in (True, -1, 65536, "8123"):
            with self.subTest(port=port):
                rank["observed_api_port"] = port
                self.assert_home_port(data, None)
        rank.update(observed_api_port=8123, running=False)
        data["services"][0]["state"] = "stale"
        self.assert_home_port(data, None)

    # R4: the header names only what the menu cannot act on, by what it serves and its state.
    def test_containers_pulsar_cannot_stop_each_get_a_read_only_line(self):
        data = snapshot()
        served = other("vllm-port80"); served["served_name"] = "someone/model"
        data["services"] += [served, other("old-pulsar", "legacy"), outside()]
        header = lambda data: "\n".join(line.split("\t")[1] for line in inventory_menu.view(data, CATALOG, width=80)
                                        if line.startswith("header\t"))
        text = header(data)
        self.assertEqual(text, "Live service inventory\nObserved  " + inventory_menu.observed_text(data["generated_at"])
                         + "\nsomeone/model · running · not started by Pulsar · read-only\n"
                         "old-pulsar · running · older Pulsar labels · read-only\nUnmanaged GPU processes 0")
        # Counts are gone: the rows show the services, and Pulsar's own service outside the catalog is a row.
        self.assertNotIn("Catalog services", text)
        self.assertNotIn("experiment-model", text)
        data["services"] += [other(f"extra-{index}") for index in range(3)]
        text = header(data)
        self.assertIn("extra-0 · running · not started by Pulsar · read-only\nand 2 more in Show full inventory\n", text)
        self.assertNotIn("extra-1", text)

    def test_unmanaged_gpu_processes_name_their_memory_on_each_node(self):
        data = snapshot()
        data["unmanaged_gpu_processes"] = [{"node": "head", "pid": 1, "used_memory_mib": 40960},
                                           {"node": "head", "pid": 2, "used_memory_mib": 3072},
                                           {"node": "worker", "pid": 3, "used_memory_mib": None}]
        text = " ".join(" ".join(inventory_menu.view(data, CATALOG, width=80)).split())
        self.assertIn("Unmanaged GPU processes 3 · 43.0 GiB on fixture-local · read-only", text)
        self.assertNotIn("on fixture-remote", text)
        # The home menu's Running block reads the same count and sizes.
        self.assertEqual(inventory_menu.gpu_process_parts(data), (3, [("fixture-local", 44032 * 1024 ** 2)]))
        self.assertEqual(inventory_menu.gpu_process_text(data), "3 · 43.0 GiB on fixture-local · read-only")
        self.assertEqual(inventory_menu.gpu_process_text(snapshot()), "0")
        data["unknown_gpu_processes"] = [{"node": "worker", "pid": 4}]
        text = " ".join(" ".join(inventory_menu.view(data, CATALOG, width=80)).split())
        self.assertIn("GPU processes with unknown ownership 1", text)
        self.assertIn("Unmanaged GPU processes 3", text)

    # R4, reversing TUI-77's read-only line by maintainer decision: a Pulsar
    # service outside the catalog is a row, and Stop asks its own question.
    def test_pulsar_service_outside_the_catalog_is_a_row_with_logs_and_stop(self):
        data = managed(snapshot())
        data["services"].append(managed({"services": [outside()]})["services"][0])
        before = copy.deepcopy(data)
        # project() still keys only catalog specs; its callers depend on that.
        self.assertEqual(set(inventory_menu.project(data, CATALOG)), {SPEC})
        lines = inventory_menu.view(data, CATALOG, width=100)
        rows = [line for line in lines if not line.startswith(("header\t", "stopall\t"))]
        self.assertEqual(rows, [f"service\t{SPEC}\tRUNNING [{SPEC[:12]}] example/model · 1 node",
                                f"other\t{OUTSIDE}\tRUNNING [{OUTSIDE[:12]}] experiment-model · 1 node · port 8001 · "
                                "outside the catalog"])
        selected = inventory_menu.view(data, CATALOG, OUTSIDE, width=80)
        text = "\n".join(line.split("\t", 1)[1] for line in selected if line.startswith("header\t"))
        self.assertIn("Model     experiment-model\n", text)
        self.assertIn("API port  8001\n", text)
        self.assertIn("Started outside this catalog, for example by an experiment; Pulsar manages its", text)
        # No Detailed status (status needs a catalog spec); Stop removes the service on every node.
        self.assertFalse(any(line.startswith("status\t") for line in selected))
        self.assertIn(f"logs\t{OUTSIDE}", selected)
        self.assertIn(f"stop\t{OUTSIDE}\t-", selected)
        question = next(line.split("\t")[1] for line in selected if line.startswith("confirm\t"))
        self.assertEqual(question, f"Stop and remove the service containers of experiment-model [{OUTSIDE[:12]}] on "
                                   "fixture-local? Model files, pins and archives are kept. "
                                   "This service was started outside this catalog.")
        self.assertEqual(data, before)

    def test_service_outside_the_catalog_without_safe_ownership_offers_no_stop(self):
        unsafe = snapshot(); unsafe["services"].append(outside(safe=False))
        blind = snapshot(); blind["services"].append(outside())
        blind["nodes"]["worker"]["probe_status"] = "unreachable"
        for data, reason in ((unsafe, "Inventory has not established safe ownership"),
                             (blind, "fixture-remote could not be observed; Stop needs every confirmed node")):
            with self.subTest(reason=reason):
                selected = inventory_menu.view(data, CATALOG, OUTSIDE, width=80)
                self.assertFalse(any(line.startswith(("stop\t", "confirm\t", "status\t")) for line in selected))
                self.assertIn(f"logs\t{OUTSIDE}", selected)
                self.assertIn(reason, " ".join(" ".join(selected).split()))
        # Containers Pulsar does not manage, or a managed label without a full spec ID, stay read-only lines.
        for ownership, conf in (("legacy", OUTSIDE), ("mismatch", OUTSIDE), ("managed", "short")):
            with self.subTest(ownership=ownership, conf=conf):
                data = snapshot(); service = outside(conf); service["ownership"] = ownership
                data["services"].append(service)
                self.assertFalse(any(line.startswith("other\t") for line in inventory_menu.view(data, CATALOG)))
                with self.assertRaises(inventory_menu.ServiceNotObserved):
                    inventory_menu.view(data, CATALOG, conf)

    def test_rows_outside_the_catalog_fit_narrow_terminals(self):
        data = snapshot(); data["services"].append(outside())
        data["services"][-1]["served_name"] = "experiment/" + "long-model-" * 8
        expected = {80: " · 1 node · outside the catalog", 60: " · outside the catalog", 44: ""}
        for width, suffix in expected.items():
            with self.subTest(width=width):
                label = next(line.split("\t")[2] for line in inventory_menu.view(data, CATALOG, width=width)
                             if line.startswith("other\t"))
                self.assertLessEqual(len(label), width - 2)
                self.assertTrue(label.startswith(f"RUNNING [{OUTSIDE[:12]}] experimen"), label)
                self.assertTrue(label.endswith("..." + suffix), label)

    # The served name is the identity of a row outside the catalog: the count
    # and port give way before it is cut below 24 characters; the marker alone
    # leaves it 12, as catalog rows have.
    def test_rows_outside_the_catalog_keep_room_for_the_served_name(self):
        data = snapshot(); data["services"].append(outside())
        data["services"][-1]["served_name"] = "nvidia/Nemotron-Super-Experiment-FP8"
        labels = {width: next(line.split("\t")[2] for line in inventory_menu.view(data, CATALOG, width=width)
                              if line.startswith("other\t"))
                  for width in (80, 60)}
        self.assertEqual(labels, {
            80: f"RUNNING [{OUTSIDE[:12]}] nvidia/Nemotron-Super... · 1 node · outside the catalog",
            60: f"RUNNING [{OUTSIDE[:12]}] nvidia/Nem... · outside the catalog"})
        # Catalog rows keep their 12-character rule.
        catalog = [{**CATALOG[0], "model_id": "nvidia/Nemotron-Super-Catalog-Model-FP8"}]
        row = next(line.split("\t")[2] for line in inventory_menu.view(snapshot(), catalog, width=60)
                   if line.startswith("service\t"))
        self.assertEqual(row, f"RUNNING [{SPEC[:12]}] nvidia/Nemotron-Super-C... · 1 node")

    def test_failed_worker_check_blocks_standalone_stop_for_all_service_types(self):
        data = snapshot()
        data["services"].append(outside())
        managed(data)
        data["worker"]["status"] = "unreachable"
        for spec in (None, SPEC, OUTSIDE):
            with self.subTest(spec=spec):
                rows = inventory_menu.view(data, CATALOG, spec)
                self.assertFalse(any(row.startswith(("stopall\t", "stop\t", "confirm\t")) for row in rows))
                if spec:
                    self.assertIn(f"logs\t{spec}", rows)
                self.assertIn("Refresh", " ".join(rows))

    # TUI-78: stop --all names every service with the Pulsar-managed label.
    def test_stop_all_question_names_every_managed_service(self):
        data = managed(snapshot())
        private = managed(snapshot("f" * 64, node="head"))["services"][0]
        private["served_name"] = "private-model"
        data["services"] += [private, other("vllm-port80")]
        question = next(line.split("\t")[1] for line in inventory_menu.view(data, CATALOG)
                        if line.startswith("stopall\t"))
        self.assertEqual(question, f"Stop every Pulsar service on all confirmed nodes? It removes the containers "
                                   f"of example/model [{SPEC[:12]}] on fixture-remote; private-model "
                                   f"[{'f' * 12}] on fixture-local. Containers Pulsar does not manage are "
                                   "untouched. Model files, pins and archives are kept.")
        data["nodes"]["head"]["probe_status"] = "unreachable"
        question = next(line for line in inventory_menu.view(data, CATALOG) if line.startswith("stopall\t"))
        self.assertIn("fixture-local could not be observed, and Stop refuses until every confirmed node answers.",
                      question)
        # A mixed service names only the nodes whose containers carry the label.
        mixed = managed(snapshot(count=2))
        mixed["services"][0]["ranks"][1]["labels"] = {}
        question = next(line for line in inventory_menu.view(mixed, [{**CATALOG[0], "nodes": 2}])
                        if line.startswith("stopall\t"))
        self.assertIn(f"example/model [{SPEC[:12]}] on fixture-local.", question)
        self.assertNotIn("fixture-remote", question)
        # Nothing carries the label: no stop --all choice.
        unlabelled = snapshot(); unlabelled["services"].append(other("vllm-port80"))
        self.assertFalse(any(line.startswith("stopall\t") for line in inventory_menu.view(unlabelled, CATALOG)))


class Navigation(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        scripts = self.root / "scripts"; scripts.mkdir()
        for name in ("inventory-menu.sh", "inventory_menu.py", "with-connect-card.sh", "connect_card.py",
                     "interrupt.sh"):
            shutil.copy(ROOT / "scripts" / name, scripts / name)
        (scripts / "ui.sh").write_text(catalog_tests.Catalog.UI)
        (self.root / "releases").mkdir()
        self.spec = fixture()[0]
        (self.root / "releases" / f"{self.spec['spec_id']}.json").write_text(json.dumps(self.spec))
        self.log = self.root / "calls.jsonl"
        pulsar = self.root / "pulsar"
        pulsar.write_text('''#!/usr/bin/env python3
import json, os, pathlib, sys
root = pathlib.Path(os.environ["INVENTORY_MENU_FIXTURE"])
with (root / "calls.jsonl").open("a") as log: log.write(json.dumps(sys.argv[1:]) + "\\n")
config = json.loads((root / "fixture.json").read_text())
if sys.argv[1:] == ["inventory", "--json"]:
    counter = root / "counter"
    index = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(index + 1))
    data = config["snapshots"][min(index, len(config["snapshots"]) - 1)]
    if "failure" in data:
        print("fixture inventory unavailable", file=sys.stderr); sys.exit(data["failure"])
    print(json.dumps(data))
elif sys.argv[1] == "inventory": print("Full inventory fixture")
elif sys.argv[1:] == ["models", "menu"]:
    # Record what the catalog menu would open, and the inventory it was given.
    captured = os.environ.get("PULSAR_CATALOG_INVENTORY")
    if os.environ.get("PULSAR_CATALOG_BROWSE"):
        (root / "browse").write_text(os.environ["PULSAR_CATALOG_BROWSE"] + " " + os.environ["PULSAR_MENU_PARENT"])
    (root / "opened.json").write_text(json.dumps({
        "spec": os.environ.get("PULSAR_CATALOG_OPEN_SPEC"),
        "inventory": json.loads(pathlib.Path(captured).read_text()) if captured else None}))
    sys.exit(config.get("catalog_rc", 0))
elif sys.argv[1] in ("status", "stop", "logs"):
    if sys.argv[1] == "logs":
        (root / "log-ids").write_text(os.environ.get("_PULSAR_LOG_CONTAINERS", ""))
    rc = config.get(sys.argv[1] + "_rc", 0)
    print("Existing command " + sys.argv[1] + (" refused" if rc else " completed"))
    sys.exit(rc)
else: sys.exit(99)
''')
        pulsar.chmod(0o755)

    def run_menu(self, answers, *, snapshots=None, confirms=(), continue_rc=0, parent="", **config):
        if snapshots is None:
            snapshots = [snapshot(self.spec["spec_id"])]
        (self.root / "fixture.json").write_text(json.dumps({"snapshots": snapshots, **config}))
        (self.root / "answers").write_text("\n".join(answers) + "\n")
        (self.root / "confirms").write_text("\n".join(confirms) + "\n")
        env = {key: value for key, value in os.environ.items() if not key.startswith(("PULSAR_", "CLUSTER_"))}
        if parent:
            # Keep the real cursor lookup while driving choices from the fixture.
            env["PULSAR_MENU_PARENT"] = parent
            (self.root / "scripts/ui.sh").write_text((ROOT / "scripts/ui.sh").read_text() + catalog_tests.Catalog.UI)
        env.update(PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1", COLUMNS="44",
                   INVENTORY_MENU_FIXTURE=str(self.root), MENU_ANSWERS=str(self.root / "answers"),
                   MENU_CONFIRMS=str(self.root / "confirms"), CHOICES_LOG=str(self.root / "choices"),
                   CONFIRM_LOG=str(self.root / "questions"), CONTINUE_RC=str(continue_rc))
        result = subprocess.run(["bash", str(self.root / "scripts/inventory-menu.sh")],
                                env=env, text=True, capture_output=True, timeout=30)
        choices = (self.root / "choices").read_text() if (self.root / "choices").exists() else ""
        self.assertNotIn("MISSING OPTION", choices)
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        questions = (self.root / "questions").read_text() if (self.root / "questions").exists() else ""
        return result, calls, choices, questions

    def test_status_uses_existing_command_and_observed_node_without_picker(self):
        result, calls, choices, questions = self.run_menu(["#0", "Detailed status", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(["status", self.spec["spec_id"], "--node", "node-1"], calls)
        self.assertNotIn("Which machine", choices)
        self.assertEqual(questions, "")
        # Its output opens in the pager after a spinner; closing it is the Continue.
        self.assertIn("[page] Checking service status… | ", choices)
        self.assertNotIn("[continue]", choices)

    # TUI-41: Service logs reads every rank of the selected service.
    def test_service_logs_reads_the_selected_service_without_a_question(self):
        result, calls, choices, questions = self.run_menu(["#0", "Service logs", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(["logs", self.spec["spec_id"]], calls)
        self.assertIn("Selected catalog service\nDetailed status\nService logs\n", choices)
        self.assertIn("[page] Reading service logs… | ", choices)
        self.assertEqual(questions, "")
        self.assertNotIn("[continue]", choices)
        self.setUp()
        result, _, choices, _ = self.run_menu(["#0", "Service logs", "Back", "Back"], logs_rc=3)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[continue]", choices)

    def test_status_outcome_separates_not_running_from_unknown(self):
        for rc, expected in ((0, None), (1, "▲ example/model [{id}] is not running."),
                             (3, "? Whether example/model [{id}] is running is unknown")):
            with self.subTest(rc=rc):
                for used in ("counter", "answers.n", "confirms.n"):  # Each run starts afresh.
                    (self.root / used).unlink(missing_ok=True)
                result, _, _, _ = self.run_menu(["#0", "Detailed status", "Back", "Back"], status_rc=rc)
                self.assertEqual(result.returncode, 0, result.stderr)
                outcome = " ".join(result.stdout.split())
                if expected is None:  # Status output is the result; no outcome line follows.
                    self.assertNotIn("is not running", outcome)
                    self.assertNotIn("exit 0", outcome)
                else:
                    self.assertIn(expected.format(id=self.spec["spec_id"][:12]), outcome)
                    self.assertIn(f"exit {rc} after", outcome)

    def test_from_home_only_the_selected_service_has_a_stop_here(self):
        log = catalog_tests.stop_runner(self.root)
        spec = self.spec["spec_id"]
        empty = snapshot(spec)
        empty["services"] = []
        result, calls, choices, questions = self.run_menu(
            ["#0", "Stop service", "Back"], snapshots=[snapshot(spec), empty], confirms=["yes"],
            parent="Home › Running services")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Stop every Pulsar service", choices)
        self.assertIn("machine-0", questions)
        reviews = [json.loads(line) for line in log.read_text().splitlines()]
        args = ["--reference", reviews[0][2], "stop", spec]
        self.assertEqual(reviews, [["preview", *args], ["apply", "0" * 64, *args]])
        self.assertEqual(json.loads((self.root / "stop-selection.json").read_text()), snapshot(spec))
        self.assertEqual(calls, [["inventory", "--json"]] * 3)

    def test_stop_refreshes_scope_then_confirms_the_existing_command(self):
        first = snapshot(self.spec["spec_id"])
        moved = snapshot(self.spec["spec_id"], node="head")
        empty = snapshot(self.spec["spec_id"]); empty["services"] = []
        result, calls, _, questions = self.run_menu(["#0", "Stop service", "Back"],
            snapshots=[first, moved, empty], confirms=["yes"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([call for call in calls if call[0] == "stop"],
                         [["stop", self.spec["spec_id"], "--node", "node-0"]])
        self.assertIn("fixture-local", questions)
        self.assertNotIn("fixture-remote", questions)
        self.assertNotIn("error:", result.stderr)
        # The same outcome line as the catalog menu's operations.
        # TUI-43: the outcome names the model as well as the spec.
        self.assertRegex(" ".join(result.stdout.split()),
                         rf"✓ Stop finished for example/model \[{self.spec['spec_id'][:12]}\] in \d+s ")
        # TUI-75: and the command it ran; at 44 columns it moves whole to its own line.
        self.assertIn(f"  Same as:\n    ./pulsar stop {self.spec['spec_id'][:12]} --node node-0\n", result.stdout)

    def test_declined_stop_never_calls_stop(self):
        result, calls, _, questions = self.run_menu(["#0", "Stop service", "Back", "Back"], confirms=["no"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(call[0] == "stop" for call in calls))
        self.assertIn("Model files, pins and archives are kept", questions)

    def test_multi_node_stop_keeps_the_existing_whole_service_scope(self):
        self.spec = fixture(2)[0]
        (self.root / "releases" / f"{self.spec['spec_id']}.json").write_text(json.dumps(self.spec))
        active = snapshot(self.spec["spec_id"], count=2)
        empty = copy.deepcopy(active); empty["services"] = []
        result, calls, _, questions = self.run_menu(["#0", "Stop service", "Back"],
            snapshots=[active, active, empty], confirms=["yes"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([call for call in calls if call[0] == "stop"], [["stop", self.spec["spec_id"]]])
        # TUI-43: the question names the observed nodes and says archives are kept.
        self.assertIn(f"Stop and remove the service containers of example/model [{self.spec['spec_id'][:12]}] on ",
                      questions)
        self.assertIn("fixture-local", questions)
        self.assertIn("Model files, pins and archives are kept.", questions)

    def test_lost_observability_prevents_confirmation(self):
        before = snapshot(self.spec["spec_id"])
        after = snapshot(self.spec["spec_id"], safe=False)
        result, calls, _, questions = self.run_menu(["#0", "Stop service", "Back", "Back"], snapshots=[before, after])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(call[0] == "stop" for call in calls))
        self.assertEqual(questions, "")

    def test_failed_refresh_does_not_reuse_old_stop_scope(self):
        result, calls, _, questions = self.run_menu(["#0", "Stop service", "Back"],
            snapshots=[snapshot(self.spec["spec_id"]), {"failure": 1}])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(call[0] == "stop" for call in calls))
        self.assertEqual(questions, "")

    def test_disappeared_service_cannot_be_confirmed(self):
        before = snapshot(self.spec["spec_id"])
        after = copy.deepcopy(before); after["services"] = []
        result, calls, _, questions = self.run_menu(["#0", "Stop service", "Back"], snapshots=[before, after])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(call[0] == "stop" for call in calls))
        self.assertEqual(questions, "")

    def test_stop_refusal_is_retained_and_not_retried(self):
        result, calls, _, _ = self.run_menu(["#0", "Stop service", "Back", "Back"], confirms=["yes"], stop_rc=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sum(call[0] == "stop" for call in calls), 1)
        self.assertIn("Existing command stop refused", result.stdout)
        outcome = " ".join(result.stdout.split())
        self.assertIn(f"✗ Stop was refused or failed for example/model [{self.spec['spec_id'][:12]}].", outcome)
        self.assertRegex(outcome, r"exit 1 after \d+s · the reasons are above")

    def test_other_workloads_remain_in_the_existing_full_inventory(self):
        result, calls, choices, _ = self.run_menu(["Show full inventory", "Back"], snapshots=[snapshot("f" * 64)])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(["inventory"], calls)
        self.assertIn("[page] Checking service inventory… | ", choices)
        self.assertIn("Full inventory fixture", result.stdout)
        self.assertFalse(any(call[0] in ("stop", "status") for call in calls))
        self.assertNotIn("Detailed status", choices)

    def test_stop_outcome_waits_for_continue_and_keeps_ctrl_c(self):
        result, calls, choices, _ = self.run_menu(["#0", "Stop service", "Back", "Back"], confirms=["yes"])
        self.assertEqual(result.returncode, 0, result.stderr)
        # The outcome stays on screen until Continue; the refreshed menu follows.
        blocks = [block.splitlines()[0].strip() for block in choices.strip().split("\n\n")]
        self.assertEqual(blocks[blocks.index("[continue]"):], ["[continue]", "Selected catalog service",
                                                                "Select a service"])
        for used in ("counter", "answers.n", "confirms.n", "choices"):
            (self.root / used).unlink(missing_ok=True)
        result, calls, choices, _ = self.run_menu(["#0", "Stop service"], confirms=["yes"], continue_rc=130)
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertTrue(choices.rstrip().endswith("[continue]"), choices)

    def test_ctrl_c_at_confirmation_does_not_stop(self):
        result, calls, _, _ = self.run_menu(["#0", "Stop service"], confirms=["<ctrl-c>"])
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertFalse(any(call[0] == "stop" for call in calls))

    def test_open_in_catalog_passes_the_service_and_its_inventory_then_refreshes(self):
        first = snapshot(self.spec["spec_id"])
        result, calls, choices, _ = self.run_menu(["#0", "Open in catalog", "Back", "Back"],
                                                  snapshots=[first, snapshot(self.spec["spec_id"], node="head")])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([call for call in calls if call[0] != "inventory"], [["models", "menu"]])
        opened = json.loads((self.root / "opened.json").read_text())
        self.assertEqual(opened, {"spec": self.spec["spec_id"], "inventory": first})
        self.assertFalse((self.root / "browse").exists())
        # Back from the catalog returns to the same service with a fresh
        # inventory; the service list refreshes again after that.
        self.assertEqual(calls.count(["inventory", "--json"]), 3)
        self.assertEqual(choices.count("Selected catalog service\n"), 2)

    def test_detailed_inventory_opens_the_shared_recipe_and_keeps_the_capture_on_back(self):
        spec = self.spec["spec_id"]
        first = snapshot(spec)
        result, calls, choices, questions = self.run_menu(
            ["#0", "Open in catalog…", "<enter>", "Back", "Back"],
            snapshots=[first, snapshot(spec, safe=False)], parent="Home › Running services")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [["inventory", "--json"], ["models", "menu"], ["models", "menu"], ["inventory", "--json"]])
        self.assertEqual((self.root / "browse").read_text(),
                         f"1 Home › Running services › Detailed inventory › example/model [{spec[:12]}]")
        self.assertEqual(json.loads((self.root / "opened.json").read_text()), {"spec": spec, "inventory": first})
        self.assertEqual(choices.count("Selected catalog service\n"), 3)
        self.assertEqual(questions, "")

    def test_detailed_inventory_keeps_stop_below_inspection_and_uses_plain_actions(self):
        from tests.test_cluster_menu import FORBIDDEN
        data = self.with_outside()
        data["services"][0]["ranks"][0]["container_id"] = "b" * 64
        result, calls, choices, questions = self.run_menu(
            ["#0", "View logs", "Back", "#1", "Back", "Back"],
            snapshots=[data], parent="Home › Running services")
        self.assertEqual((self.root / "log-ids").read_text(), "b" * 64)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([c for c in calls if c[0] != "inventory"], [["logs", self.spec["spec_id"]]])
        self.assertEqual(questions, "")
        self.assertNotIn("Stop every", choices)
        for title, actions in (
            ("Selected catalog service", ["Detailed status", "View logs", "Open in catalog…"]),
            ("Selected service outside the catalog", ["View logs"]),
        ):
            block = choices.split(title + "\n", 1)[1].split("\nBack\n", 1)[0].splitlines()
            self.assertEqual([s for s in block if s], [*actions, "Refresh inventory", "Stop service"])
            for label in block:
                self.assertIsNone(FORBIDDEN.search(label), label)
        for label in ("Refresh inventory", "Show full inventory", "Back"):
            self.assertIn("\n" + label + "\n", choices)
            self.assertIsNone(FORBIDDEN.search(label))

    def test_detailed_inventory_withholds_targeted_actions_when_the_selected_id_conflicts(self):
        first = snapshot(self.spec["spec_id"])
        first["services"][0].update(selected_spec_id=OUTSIDE, spec_id=self.spec["spec_id"])
        result, calls, choices, questions = self.run_menu(
            ["#0", "Back", "Back"], snapshots=[first], parent="Home › Running services")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("conflicts with the inventory", " ".join(result.stdout.split()))
        self.assertIn("Selected catalog service\nRefresh inventory\nBack\n", choices)
        self.assertEqual(calls, [["inventory", "--json"]] * 2)
        self.assertEqual(questions, "")

    def test_effective_spec_changes_mark_the_selected_recipe_as_modified_without_a_match_flag(self):
        first = snapshot()
        first["services"][0].update(selected_spec_id=SPEC, spec_id=OUTSIDE)
        service = inventory_menu.project(first, CATALOG)[SPEC]
        self.assertFalse(service["catalog_conflict"])
        self.assertTrue(service["modified"])

    def test_view_logs_cannot_reopen_a_replacement_service_with_the_same_spec(self):
        first = snapshot(self.spec["spec_id"])
        first["services"][0]["ranks"][0]["container_id"] = "b" * 64
        replacement = copy.deepcopy(first)
        replacement["services"][0]["ranks"][0]["container_id"] = "c" * 64
        result, _, choices, questions = self.run_menu(
            ["#0", "View logs", "Back"], snapshots=[first, replacement], parent="Home › Running services")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("service changed", result.stdout + result.stderr)
        self.assertEqual(choices.count("Selected catalog service\n"), 1)
        self.assertEqual((self.root / "log-ids").read_text(), "b" * 64)
        self.assertEqual(questions, "")

    def test_detailed_inventory_reports_a_service_lost_during_a_catalog_operation(self):
        first = snapshot(self.spec["spec_id"])
        gone = {**first, "services": []}
        result, calls, choices, questions = self.run_menu(
            ["#0", "Open in catalog…", "Back"], snapshots=[first, gone], catalog_rc=4,
            parent="Home › Running services")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("no longer observed", result.stdout + result.stderr)
        self.assertEqual(choices.count("Selected catalog service\n"), 1)
        self.assertEqual(calls, [["inventory", "--json"], ["models", "menu"]] + [["inventory", "--json"]] * 2)
        self.assertEqual(questions, "")

    def test_catalog_focus_follows_the_action_when_stop_is_no_longer_offered(self):
        spec = self.spec["spec_id"]
        result, calls, _, questions = self.run_menu(
            ["#0", "Open in catalog…", "<enter>", "Back", "Back"], catalog_rc=4,
            snapshots=[snapshot(spec), snapshot(spec, safe=False)], parent="Home › Running services")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([call for call in calls if call[0] != "inventory"], [["models", "menu"]] * 2)
        defaults = (self.root / "choices.defaults").read_text().splitlines()
        self.assertIn("Selected catalog service\t2", defaults)
        self.assertEqual(questions, "")

    def test_home_in_the_opened_catalog_skips_the_inventory_refresh(self):
        result, calls, _, questions = self.run_menu(["#0", "Open in catalog…"], catalog_rc=90,
                                                    parent="Home › Running services")
        self.assertEqual(result.returncode, 90, result.stderr)
        self.assertEqual(calls, [["inventory", "--json"], ["models", "menu"]])
        self.assertEqual(questions, "")

    def test_ctrl_c_in_the_opened_catalog_exits_the_inventory_menu(self):
        result, calls, _, _ = self.run_menu(["#0", "Open in catalog"], catalog_rc=130)
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(calls.count(["inventory", "--json"]), 1)

    def test_stop_every_service_refreshes_then_confirms_stop_all(self):
        spec = self.spec["spec_id"]
        result, calls, choices, questions = self.run_menu(
            ["Stop every Pulsar service…", "Back"], confirms=["yes"],
            snapshots=[managed(snapshot(spec)), managed(snapshot(spec, node="head")), snapshot(spec)])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([call for call in calls if call[0] != "inventory"], [["stop", "--all", "--yes"]])
        # The question comes from the refreshed inventory and defaults to No.
        self.assertIn(f"containers of example/model [{spec[:12]}] on fixture-local.", questions)
        self.assertNotIn("fixture-remote", questions)
        self.assertIn("Containers Pulsar does not manage are untouched", questions)
        self.assertIn("Refresh inventory\nShow full inventory\nStop every Pulsar service…\nBack\n", choices)
        text = " ".join(result.stdout.split())
        self.assertIn("✓ Stop finished for every Pulsar service", text)
        self.assertIn("Same as: ./pulsar stop --all --yes", text)
        self.assertIn("[continue]", choices)
        # The menu after the stop offers no stop --all, since nothing carries the label.
        self.assertTrue(choices.endswith("Refresh inventory\nShow full inventory\nBack\n\n"), choices)

    def test_failed_worker_check_before_confirmation_blocks_both_standalone_stops(self):
        spec = self.spec["spec_id"]
        after = managed(snapshot(spec))
        after["worker"]["status"] = "docker-error"
        for answers in (["#0", "Stop service", "Back", "Back"], ["Stop every Pulsar service…", "Back"]):
            with self.subTest(answers=answers):
                self.setUp()
                result, calls, choices, questions = self.run_menu(
                    answers, snapshots=[managed(snapshot(spec)), after], confirms=["yes"])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(questions, "")
                self.assertFalse(any(call[0] == "stop" for call in calls))
                self.assertNotIn("No Pulsar service was observed", result.stdout)
                self.assertIn("Refresh the inventory", " ".join(result.stdout.split()))
                self.assertEqual(choices.count("Stop every Pulsar service…"), 1)

    def test_declined_or_vanished_stop_all_stops_nothing(self):
        spec = self.spec["spec_id"]
        result, calls, _, _ = self.run_menu(["Stop every Pulsar service…", "Back"], confirms=["no"],
                                            snapshots=[managed(snapshot(spec))])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(call[0] == "stop" for call in calls))
        self.assertIn("Nothing was stopped.", result.stdout)
        self.setUp()
        result, calls, _, questions = self.run_menu(["Stop every Pulsar service…", "Back"],
                                                    snapshots=[managed(snapshot(spec)), snapshot(spec)])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(call[0] == "stop" for call in calls))
        self.assertEqual(questions, "")
        self.assertIn("No Pulsar service was observed just now; nothing was stopped.", result.stdout)

    def with_outside(self, *, safe=True):
        data = snapshot(self.spec["spec_id"])
        data["services"].append(outside(safe=safe))
        return data

    # R4: Stop for a Pulsar service outside the catalog runs the existing
    # stop command with its full spec ID; stop finds containers by labels.
    def test_service_outside_the_catalog_stops_after_its_own_question(self):
        gone = snapshot(self.spec["spec_id"])
        result, calls, choices, questions = self.run_menu(
            ["#1", "Stop service", "Back"], confirms=["yes"],
            snapshots=[self.with_outside(), self.with_outside(), gone])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([call for call in calls if call[0] != "inventory"], [["stop", OUTSIDE]])
        self.assertIn(f"Select a service\nRUNNING [{self.spec['spec_id'][:12]}] ", choices)
        # No Detailed status (status needs a catalog spec) and no Open in catalog.
        self.assertIn("Selected service outside the catalog\nService logs\nStop service\nRefresh inventory\nBack\n",
                      choices)
        self.assertIn(f"Stop and remove the service containers of experiment-model [{OUTSIDE[:12]}] on "
                      "fixture-local? Model files, pins and archives are kept. "
                      "This service was started outside this catalog.", " ".join(questions.split()))
        outcome = " ".join(result.stdout.split())
        self.assertRegex(outcome, rf"✓ Stop finished for experiment-model \[{OUTSIDE[:12]}\] in \d+s ")
        command = " ".join(result.stdout.replace("\\\n", "").split())
        self.assertIn(f"Same as: ./pulsar stop {OUTSIDE}", command)
        self.assertIn("[continue]", choices)

    def test_view_logs_can_read_an_observed_container_outside_the_catalog(self):
        data = self.with_outside()
        data["services"][1]["ranks"][0]["container_id"] = "d" * 64
        result, calls, _, questions = self.run_menu(
            ["#1", "View logs", "Back", "Back"], snapshots=[data], parent="Home › Running services")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "log-ids").read_text(), "d" * 64)
        self.assertEqual([c for c in calls if c[0] != "inventory"], [["logs", OUTSIDE]])
        self.assertEqual(questions, "")

    def test_service_outside_the_catalog_reads_logs_and_declines_stop(self):
        result, calls, choices, questions = self.run_menu(
            ["#1", "Service logs", "Stop service", "Back", "Back"], confirms=["no"],
            snapshots=[self.with_outside()])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(["logs", OUTSIDE], calls)
        self.assertFalse(any(call[0] in ("stop", "status") for call in calls))
        self.assertIn("This service was started outside this catalog.", " ".join(questions.split()))
        self.assertIn("Nothing was stopped.", result.stdout)
        # Without safe ownership there is no Stop and no question.
        self.setUp()
        result, calls, choices, questions = self.run_menu(["#1", "Back", "Back"],
                                                          snapshots=[self.with_outside(safe=False)])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Selected service outside the catalog\nService logs\nRefresh inventory\nBack\n", choices)
        self.assertEqual(questions, "")

    def test_interrupted_inventory_exits_without_service_actions(self):
        result, calls, _, questions = self.run_menu([], snapshots=[{"failure": 130}])
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(calls, [["inventory", "--json"]])
        self.assertEqual(questions, "")


if __name__ == "__main__":
    unittest.main()
