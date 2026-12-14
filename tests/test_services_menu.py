"""Running services…: the page, its card and its choices, driven with doubles
for ui.sh, ./pulsar and the node tools (tests/test_serve_menu.build_root).
No command here reaches Docker, SSH, a GPU or the Hugging Face Hub."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from model_library.node_names import NodeNames  # noqa: E402
from scripts import services_page  # noqa: E402
from tests.test_catalog import stop_runner  # noqa: E402
from tests.test_catalog_menu import HOME, checked  # noqa: E402
from tests.test_cluster_menu import FORBIDDEN, STANDALONE_FORBIDDEN  # noqa: E402
from tests.test_serve_menu import Harness, TOPOLOGY_ID  # noqa: E402
from tests.test_serve_plan import OTHER, SPEC, envelope, image_plan, prepare_plan, start_blocked  # noqa: E402

THIRD = "ef" * 32
NODES = {"head": ("n0", "spark-1", "192.0.2.1"), "w1": ("n1", "spark-2", "192.0.2.2"), "w2": ("n2", "spark-3", "192.0.2.3")}
MANAGED = "io.pulsar.gb10.managed"
PLAN_LABEL = "io.pulsar.gb10.launch-plan"
PLAN_ID = "7a" * 32


def utc(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def service(conf, state="running", keys=("head", "w1", "w2"), *, served="served-model", port=8000,
            ownership="managed", safe=True, matches=True, plan=None):
    """One service of a service inventory, as ./pulsar inventory --json reports it; PLAN is the
    launch plan its containers name by label."""
    labels = {MANAGED: "true", **({PLAN_LABEL: plan} if plan else {})} if ownership == "managed" else {}
    return {"service_id": conf, "conf": conf, "state": state, "ownership": ownership, "safe_to_stop": safe,
            "matches_selected_spec": matches, "served_name": served, "api_port": port,
            "reasons": [] if safe else ["not every confirmed node is observable for cleanup"],
            "ranks": [{"rank": str(index), "node": key, "observed_api_port": port if index == 0 else None,
                       "labels": labels} for index, key in enumerate(keys)]}


def inventory(*services, minutes=0, unobserved=(), gpu=()):
    moment = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    nodes = {key: {"node_id": node, "hostname": host, "control_ip": address, "local": key == "head",
                   "confirmed": True, "probe_status": "unreachable" if key in unobserved else "ok",
                   "topology_index": index, "containers": None if key in unobserved else []}
             for index, (key, (node, host, address)) in enumerate(NODES.items())}
    return {"schema_version": 1, "generated_at": utc(moment), "topology_id": TOPOLOGY_ID,
            "nodes": nodes, "worker": {"status": "ok"},
            "unmanaged_gpu_processes": [{"node": key, "pid": 4242, "process_name": "/usr/bin/python3",
                                         "used_memory_mib": mib} for key, mib in gpu],
            "services": list(services)}


STATUS_OK = {"schema_version": 1, "kind": "pulsar-service-status", "selected_spec_id": SPEC, "state": "running",
             "verified": True, "healthy": True, "api_url": "http://192.0.2.1:8000", "served_name": "served-model",
             "api_auth": False, "service_id": "svc-1"}

CARD_CHOICES = ["Running services", "Check it now", "How to connect (a first request to copy)", "Logs", "Restart…",
                "Switch to another model…", "Stop…", "Stop every service…", "Back"]


class Page(Harness):
    MENUS = ("services-menu.sh", "serve-menu.sh", "cluster-review.sh", "connect_card.py")
    MENU = "services-menu.sh"

    def setUp(self):
        super().setUp()
        self.entries(checked(home=HOME, local_state="ready"),
                     checked(spec_id=OTHER, model_id="org/other", home=HOME, local_state="ready"))
        self.inventory(inventory(service(SPEC)))

    def inventories(self):
        return self.commands().count("inventory --json")

    def text(self, result):
        return " ".join(result.stdout.split())

    def questions(self):
        return self.confirm_log.read_text().splitlines() if self.confirm_log.exists() else []

    def assert_plain_choices(self):
        super().assert_plain_choices()
        # A hostname or a model is the operator's own data, not a word the menu chose.
        for menu in self.menus():
            for label in menu[1:]:
                self.assertNotIn("--replace", label)


class FromHome(Page):
    """The shared menu handles selection and review. Only the commands are doubles."""

    def setUp(self):
        super().setUp()
        ui = self.root / "scripts/ui.sh"
        ui.write_text((ROOT / "scripts/ui.sh").read_text() + ui.read_text())

    def walk(self, *answers, rc=0):
        result = self.run_menu(answers, PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, rc, result.stdout + result.stderr)
        self.assertEqual(self.ran(), [])
        self.assert_plain_choices()
        return self.text(result)

    def catalog_entry(self):
        launcher = self.root / "pulsar"
        launcher.write_text(launcher.read_text().replace("case ", """
if [ "$*" = "models menu" ]; then
  printf '%s\\n' "$PULSAR_MENU_PARENT" "$PULSAR_CATALOG_OPEN_SPEC" "$PULSAR_CATALOG_BROWSE" > catalog-call
  cat "$PULSAR_CATALOG_INVENTORY" > catalog-inventory
  exit "$(cat catalog-rc)"
fi
case """, 1))
        (self.root / "catalog-rc").write_text("0")

    def test_interrupted_service_list_never_offers_stop(self):
        log = stop_runner(self.root)
        result = self.run_menu([], PULSAR_MENU_PARENT="Home", FAIL_READ="names", FAIL_READ_RC="130",
                               FAIL_OUTPUT="partial", **self.fail_plan_read())
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(self.menus(), [])
        self.assertEqual(self.inventories(), 1)
        self.assertFalse(log.exists())

    def test_return_from_local_catalog_inspection_reuses_the_capture_even_after_a_minute(self):
        self.catalog_entry()
        ui = self.root / "scripts/ui.sh"
        ui.write_text(ui.read_text() + """
date() {
  if [[ $* = +%s && -s catalog-call ]]; then echo $(( $(command date +%s) + 90 )); else command date "$@"; fi
}
""")
        self.walk("enter", "Open in catalog…", "ctrl-c", rc=130)
        self.assertEqual(self.menus()[1], self.menus()[2])
        self.assertEqual(self.commands(), ["inventory --json"])

    def test_modified_recipe_opens_the_selected_spec_with_the_capture_and_no_new_probe(self):
        effective = SPEC[:12] + "e" * 52
        document = inventory(dict(service(SPEC, matches=False), selected_spec_id=SPEC, spec_id=effective))
        self.inventory(document)
        self.catalog_entry()
        text = self.walk("enter", "Open in catalog…", "Back", "Back")
        self.assertIn(f"Modified recipe · selected [{SPEC[:13]}] · effective [{effective[:13]}]", text)
        self.assertIn("for reference only", text)
        self.assertNotIn("Restart…", self.menus()[1])
        self.assertEqual((self.root / "catalog-call").read_text().splitlines(),
                         ["Home › Running services › org/model", SPEC, "1"])
        self.assertEqual(json.loads((self.root / "catalog-inventory").read_text()), document)
        self.assertEqual(self.menus()[1], self.menus()[2])
        self.assertEqual(self.inventories(), 1)

    def restart_on_second_machine(self):
        self.entries(checked(home=HOME, local_state="ready", geometry={"nodes": 1, "tp": 1, "pp": 1}))
        self.inventory(inventory(service(SPEC, keys=("w1",))))
        log = stop_runner(self.root)
        self.fixture("start-plan", start_blocked("service_exists"), rc=1)
        self.fixture("launch", {"selected_spec_id": SPEC, "plan_id": "d" * 64})
        result = self.run_menu(["enter", "Restart…", "Restart service", "yes", "enter", "Back"],
                               PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.menus()[2][:3], ["Restart a service", "Cancel", "Restart service"])
        self.assertEqual(self.menus()[-1], self.menus()[0])
        self.assertIn(f"start {SPEC} --node spark-2 --dry-run --json", self.commands())
        self.assertEqual((self.fixtures / "weights").read_text().strip(), f"{SPEC} --node spark-2")
        self.assert_no_unapproved_authority()
        reviews = [json.loads(row) for row in log.read_text().splitlines()]
        for command in reviews:
            self.assertEqual(command[-2:], ["restart", SPEC])
        return result, [command[0] for command in reviews]

    def test_restart_rechecks_and_starts_only_on_the_selected_machine(self):
        _, reviews = self.restart_on_second_machine()
        self.assertEqual(reviews, ["preview", "apply"])
        self.assertEqual(self.ran(), [f"start {SPEC} --node spark-2"])

    def test_restart_with_missing_files_cannot_stop_the_selected_service(self):
        (self.fixtures / "missing").touch()
        result, reviews = self.restart_on_second_machine()
        self.assertIn("prepared files could not be verified", result.stderr)
        self.assertEqual(reviews, ["preview"])
        self.assertEqual(self.ran(), [])

    def test_view_logs_requires_an_id_for_every_selected_container(self):
        selected = service(SPEC)
        selected["ranks"][0]["container_id"] = "f" * 64
        self.inventory(inventory(selected))
        result = self.run_menu(["enter", "View logs", "Continue", "Back", "Back"], PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("did not identify each container", " ".join(result.stderr.split()))
        self.assertEqual(self.commands(), ["inventory --json", "inventory --json"])

    def test_view_logs_targets_only_the_selected_service_and_returns_to_its_details(self):
        selected = service(OTHER)
        ids = ["a" * 64, "b" * 64, "c" * 64]
        for rank, value in zip(selected["ranks"], ids):
            rank["container_id"] = value
        self.inventory(inventory(service(SPEC), selected))
        launcher = self.root / "pulsar"
        launcher.write_text(launcher.read_text().replace(
            '"logs "*) key=logs', '"logs "*) printf %s "$_PULSAR_LOG_CONTAINERS" > log-ids; key=logs'))
        result = self.run_menu(["1", "View logs", "Back", "Back"], PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        listing, detail, again, returned = self.menus()
        self.assertEqual(self.commands(), ["inventory --json", f"logs {OTHER}"])
        self.assertEqual((self.root / "log-ids").read_text(), ",".join(ids))
        self.assertNotIn("Same as: ./pulsar logs", self.text(result))
        self.assertEqual(self.questions(), [])
        self.assertEqual(detail, again)
        self.assertEqual(listing, returned)
        self.assert_plain_choices()

    def test_return_from_catalog_operation_checks_again_and_handles_disappearance(self):
        self.catalog_entry()
        (self.root / "catalog-rc").write_text("4")
        self.fixture("inventory", inventory(), nth=2)
        text = self.walk("enter", "Open in catalog…", "Back")
        self.assertIn("That service was not seen", text)
        self.assertIn("Serve a model…", self.menus()[-1])
        self.assertEqual(self.inventories(), 2)

    def test_short_service_report_reopens_without_refreshing_the_inventory(self):
        effective = SPEC[:12] + "e" * 52
        self.inventory(inventory(dict(service(SPEC, matches=False), selected_spec_id=SPEC, spec_id=effective)))
        log = self.root / "pages"
        result = self.run_menu(["enter", "Show report again", "enter", "Back", "Back"],
                               PULSAR_MENU_PARENT="Home", ROWS="12", PAGE_LOG=str(log))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(log.read_text().splitlines(), ["paged", "paged"])
        self.assertEqual(self.commands(), ["inventory --json"])
        self.assertEqual(self.menus()[1], self.menus()[3])
        text = self.text(result)
        self.assertIn(f"Modified recipe · selected [{SPEC[:13]}] · effective [{effective[:13]}]", text)
        self.assertEqual(text.count("for reference only"), 2)

    def test_failed_plan_arguments_never_open_restart_or_switch(self):
        wrapper = self.root / "bin/python3"
        first, body = wrapper.read_text().split("\n", 1)
        wrapper.write_text(first + "\n" + r'''
if [[ $1 = -m && $2 = scripts.services_page && $3 = command &&
      ( " $* " = *" --action restart "* || " $* " = *" --action switch "* ) ]]; then
    "$TEST_PYTHON" "$@"
    exit "$FAIL_RC"
fi
''' + body)
        (self.root / "scripts/serve-menu.sh").write_text("#!/bin/bash\ntouch entered\n")
        for action in ("Restart…", "Switch to another model…"):
            for code in (2, 130):
                with self.subTest(action=action, code=code):
                    self.answers = self.root / f"plan-{action[:1]}-{code}"
                    result = self.run_menu(["enter", action, "Back", "Back"], PULSAR_MENU_PARENT="Home",
                                           TEST_PYTHON=sys.executable, FAIL_RC=str(code))
                    self.assertEqual(result.returncode, 130 if code == 130 else 0, result.stdout + result.stderr)
                    if code == 2:
                        self.assertIn("service plan could not be read", result.stderr)
                    self.assertFalse((self.root / "entered").exists())
                    self.assertEqual(self.ran(), [])

    def test_conflicting_selected_id_never_redirects_or_offers_restart(self):
        self.inventory(inventory(dict(service(SPEC), selected_spec_id=OTHER, spec_id=SPEC)))
        text = self.walk("enter", "Back", "Back")
        self.assertIn("conflicts with the inventory", text)
        self.assertNotIn("Open in catalog…", self.menus()[1])
        self.assertNotIn("Restart…", self.menus()[1])

    def launched(self):
        from tests.test_service_verification import Scenario, inventory as classified
        cluster_case = Scenario()
        self.addCleanup(cluster_case.doCleanups)
        cluster_case.setUp()
        cluster = cluster_case.cluster
        spec, plan, _ = cluster_case.service(2, [2, 1])
        self.entries(checked(spec_id=spec["spec_id"], geometry={"nodes": 2, "tp": 2, "pp": 1}))
        self.inventory(classified(cluster))
        self.topology.write_text(json.dumps(cluster.topology))
        return cluster, plan

    def independent_launches(self, *, states=("running", "running")):
        from tests.test_service_verification import Scenario, inventory as classified
        case = Scenario()
        self.addCleanup(case.doCleanups)
        case.setUp()
        cluster = case.cluster
        spec, manifest = cluster.spec(1, 0)
        conf = spec["spec_id"]
        for position, state in enumerate(states):
            cluster.run(cluster.plan(spec, manifest, [position]), state=state)
        document = classified(cluster)
        self.inventory(document)
        self.topology.write_text(json.dumps(cluster.topology))
        self.entries(checked(spec_id=conf, geometry={"nodes": 1, "tp": 1, "pp": 1}))
        return cluster, conf, document

    def test_independent_launches_show_effective_specs_by_machine(self):
        from scripts.container_runtime import SPEC_LABEL
        cluster, conf, document = self.independent_launches()
        service = document["services"][0]
        service.update(spec_id=None, matches_selected_spec=None)
        service["ranks"][1]["labels"][SPEC_LABEL] = OTHER
        self.inventory(document)
        text = self.walk("enter", "Back", "Back")
        self.assertIn(f"Modified recipe · selected [{conf[:12]}]", text)
        self.assertIn(f"{cluster.hostname(0)} [{conf[:12]}]", text)
        self.assertIn(f"{cluster.hostname(1)} [{OTHER[:12]}]", text)
        self.assertIn("for reference only", text)
        self.assertIn("Stop service…", self.menus()[1])
        self.assertNotIn("Restart…", self.menus()[1])

    def test_catalog_checks_each_launch_before_labeling_published_results(self):
        from model_library import catalog_menu as menu
        from scripts.container_runtime import SELECTED_SPEC_LABEL, SPEC_LABEL
        _, conf, document = self.independent_launches()
        row = checked(spec_id=conf, geometry={"nodes": 1, "tp": 1, "pp": 1})

        def result_lines():
            live = menu.live_inventory(document, [row])
            fact = menu.live_fact(row, live, None)
            return menu.view_lines(row, "configured", live=fact, browse=True, width=120)

        self.assertNotIn("reference\tyes", result_lines())
        service = document["services"][0]
        service.update(spec_id=None, matches_selected_spec=None)
        labels = service["ranks"][1]["labels"]
        labels[SPEC_LABEL] = OTHER
        self.assertIn("reference\tyes", result_lines())
        self.assertIn("Selected spec only · reference for this modified recipe", "\n".join(result_lines()))
        service["safe_to_stop"] = False
        self.assertIn("reference\tyes", result_lines())
        labels.pop(SELECTED_SPEC_LABEL)
        self.assertNotIn("reference\tyes", result_lines())

    def test_failed_probe_summary_withholds_stop_and_its_machine_hint(self):
        from scripts import inventory_menu
        cluster, conf, document = self.independent_launches(states=("running", "exited"))
        document["worker"]["status"] = "unreachable"
        names = NodeNames({node["node_id"]: node["hostname"] for node in cluster.nodes},
                          [node["node_id"] for node in cluster.nodes], cluster.topology["validation"]["class"])
        entry = checked(spec_id=conf, geometry={"nodes": 1, "tp": 1, "pp": 1})
        key = inventory_menu.service_selection(document, document["services"][0])
        for entries in ([entry], []):
            page = services_page.Page(document, entries, names=names, topology=cluster.topology, from_home=True)
            self.assertNotIn("stop", dict(page.choices(conf)))
            self.assertNotIn("stop-all", dict(page.choices(None)))
            rows = inventory_menu.view(document, page.catalog, conf, selected=key)
            self.assertFalse(any(row.startswith("stop\t") for row in rows))
            detail = " ".join(row.split("\t", 1)[1] for row in rows if row.startswith("header\t"))
            for report in (page.summary(conf, 80), page.screen(conf, width=80), detail):
                words = " ".join(report.split())
                self.assertIn(f"{cluster.hostname(0)} (running)", words)
                self.assertIn(f"{cluster.hostname(1)} (exited)", words)
                self.assertIn("Stop unavailable", words)
                self.assertNotIn("asks which machine", words)

    def test_both_service_reports_identify_independent_launches_even_after_exit(self):
        from scripts import inventory_menu
        cluster, conf, document = self.independent_launches(states=("exited", "exited"))
        catalog = [dict(spec_id=conf, model_id="org/model", nodes=1)]
        key = inventory_menu.service_selection(document, document["services"][0])
        rows = inventory_menu.view(document, catalog, conf, selected=key)
        detail = " ".join(row.split("\t", 1)[1] for row in rows if row.startswith("header\t"))
        for screen in (self.walk("enter", "Back", "Back"), " ".join(detail.split())):
            self.assertIn("Independent launches on", screen)
            self.assertNotIn("runs independently", screen)
            for position in (0, 1):
                self.assertIn(f"{cluster.hostname(position)} (exited)", screen)

    def test_detailed_inventory_shows_each_launch_state_outside_the_catalog(self):
        from scripts import inventory_menu
        cluster, conf, document = self.independent_launches(states=("exited", "running"))
        key = inventory_menu.service_selection(document, document["services"][0])
        rows = inventory_menu.view(document, [], conf, selected=key)
        detail = " ".join(row.split("\t", 1)[1] for row in rows if row.startswith("header\t"))
        self.assertIn(f"{cluster.hostname(0)} (exited)", " ".join(detail.split()))
        self.assertIn(f"{cluster.hostname(1)} (running)", " ".join(detail.split()))
        self.assertIn(f"stop\t{conf}\t-", rows)
        self.assertFalse(any(row.startswith("confirm\t") for row in rows))
        standalone = inventory_menu.view(document, [], conf)
        self.assertTrue(any(row.startswith("confirm\t") for row in standalone))

    def test_home_and_detailed_inventory_select_one_of_two_independent_launches(self):
        from scripts import inventory_menu
        cluster, conf, document = self.independent_launches()
        catalog = [dict(spec_id=conf, model_id="org/model", nodes=1)]
        key = inventory_menu.service_selection(document, document["services"][0])
        rows = inventory_menu.view(document, catalog, conf, selected=key)
        self.assertIn(f"stop\t{conf}\t-", rows)
        self.assertNotIn(f"stop\t{conf}\t-", inventory_menu.view(document, catalog, conf))
        names = [node["hostname"] for node in cluster.nodes[:2]]
        log = stop_runner(self.root, machines=names)
        text = self.walk("enter", "Stop service…", "1", "no", "Back", "Back")
        self.assertIn("Independent launches on", text)
        for name in names:
            self.assertIn(f"{name} (running)", text)
        self.assertIn("Stop all services…", self.menus()[0])
        self.assertNotIn("Restart…", self.menus()[1])
        self.assertNotIn("Switch to another model…", self.menus()[1])
        self.assertEqual(self.menus()[2][1:], [*names, "Back"])
        self.assertIn(names[1], self.questions()[0])
        self.assertNotIn(names[0], self.questions()[0])
        [preview] = log.read_text().splitlines()
        self.assertEqual(json.loads(preview)[-2:], ["stop", conf])

    def from_start(self, action, answers, *, changed=False, replaced=False):
        cluster, plan = self.launched()
        doc = json.loads((self.fixtures / "inventory.json").read_text())
        ids = [r["container_id"] for r in sorted(doc["services"][0]["ranks"], key=lambda r: r["rank"])]
        if replaced:
            ids[0] = "f" * 64
        result = self.run_menu(answers, "--started", plan["selected_spec_id"], "b" * 64 if changed else plan["plan_id"],
                               action, ",".join(ids), PULSAR_MENU_PARENT="Home › Serve a model › Started",
                               PULSAR_MODEL_LIBRARY_DIR=str(cluster.store.root))
        self.assertEqual(result.returncode, 4 if changed or replaced else 0, result.stdout + result.stderr)
        return plan, self.text(result)

    def test_start_opens_the_recorded_service_without_a_list_or_another_probe(self):
        self.from_start("open", ["Back"])
        self.assertEqual(self.menus()[0][1:5], ["Check health", "How to connect", "View logs", "Verify running service"])
        self.assertEqual(self.commands(), ["inventory --json"])

    def test_a_slow_inventory_opens_only_the_capture_checked_against_start(self):
        with (self.root / "scripts/ui.sh").open("a") as stream:
            stream.write("""
date() {
  if [[ $* = +%s && -s $PULSAR_LOG ]]; then echo $(( $(command date +%s) + 90 )); else command date "$@"; fi
}
""")
        self.from_start("open", ["Back"])
        self.assertEqual(self.commands(), ["inventory --json"])

    def test_refresh_from_start_never_opens_a_replacement_with_the_same_plan(self):
        cluster, plan = self.launched()
        updated = json.loads((self.fixtures / "inventory.json").read_text())
        ranks = sorted(updated["services"][0]["ranks"], key=lambda r: r["rank"])
        ids = [rank["container_id"] for rank in ranks]
        ranks[0]["container_id"] = "f" * 64
        containers = updated["nodes"][ranks[0]["node"]]["containers"]
        next(item for item in containers if item["id"] == ids[0])["id"] = ranks[0]["container_id"]
        self.fixture("inventory", updated, nth=2)
        result = self.run_menu(["Refresh service information", "Continue"], "--started", plan["selected_spec_id"],
                               plan["plan_id"], "open", ",".join(ids), PULSAR_MENU_PARENT="Home › Serve a model › Started",
                               PULSAR_MODEL_LIBRARY_DIR=str(cluster.store.root))
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("differs from this Start", self.text(result))
        self.assertEqual(self.commands(), ["inventory --json"] * 2)
        self.assertEqual(self.menus()[-1], ["Service unavailable", "Continue"])

    def test_start_gives_the_first_request_for_the_active_api_role(self):
        plan, text = self.from_start("request", ["Continue"])
        self.assertIn(f"http://{plan['ranks'][0]['control_ip']}:{plan['port']}/v1/completions", text)
        self.assertEqual(self.commands(), ["inventory --json"] * 2)

    def assert_start_log_targets(self, action, answers):
        launcher = self.root / "pulsar"
        launcher.write_text(launcher.read_text().replace(
            '"logs "*) key=logs', '"logs "*) printf %s "$_PULSAR_LOG_CONTAINERS" > log-ids; key=logs'))
        plan, text = self.from_start(action, answers)
        self.assertNotIn("Same as: ./pulsar logs", text)
        self.assertEqual(self.commands(), ["inventory --json", f"logs {plan['selected_spec_id']}"])
        doc = json.loads((self.fixtures / "inventory.json").read_text())
        ordered = sorted(doc["services"][0]["ranks"], key=lambda rank: rank["rank"])
        self.assertEqual((self.root / "log-ids").read_text(), ",".join(r["container_id"] for r in ordered))

    def test_start_reads_logs_for_the_selected_recipe(self):
        self.assert_start_log_targets("logs", [])

    def test_log_choice_on_the_opened_service_keeps_the_container_ids_from_start(self):
        self.assert_start_log_targets("open", ["View logs", "Back"])

    def test_start_does_not_read_a_replacement_container_even_with_the_same_plan(self):
        _, text = self.from_start("logs", ["Continue"], replaced=True)
        self.assertIn("differs from this Start", text)
        self.assertEqual(self.commands(), ["inventory --json"])

    def test_stop_on_the_opened_service_compares_the_launch_shown_after_start(self):
        log = stop_runner(self.root)
        plan, _ = self.from_start("open", ["Stop service…", "no", "Back"])
        [preview] = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(preview[:2], ["preview", "--reference"])
        self.assertTrue(preview[2])
        self.assertEqual(preview[3:], ["stop", plan["selected_spec_id"]])
        self.assertEqual(self.commands(), ["inventory --json"])

    def test_start_refuses_to_open_a_different_launch_of_the_same_recipe(self):
        _, text = self.from_start("logs", ["Continue"], changed=True)
        self.assertIn("differs from this Start", text)
        self.assertEqual(self.commands(), ["inventory --json"])

    def test_how_to_connect_confirms_the_recorded_api_role_without_a_health_or_file_check(self):
        cluster, plan = self.launched()
        result = self.run_menu(["enter", "How to connect", "Continue", "Back", "Back"], PULSAR_MENU_PARENT="Home",
                               PULSAR_MODEL_LIBRARY_DIR=str(cluster.store.root))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        text = self.text(result)
        self.assertEqual(self.menus()[1][1:5], ["Check health", "How to connect", "View logs", "Verify running service"])
        self.assertIn(f"http://{plan['ranks'][0]['control_ip']}:{plan['port']}/v1/completions", text)
        self.assertIn("First request", text)
        self.assertNotIn("Bearer", text)
        self.assertNotIn("Check it now", text)
        self.assertEqual(self.commands(), ["inventory --json", "inventory --json"])

    def test_disappearance_before_check_never_probes_an_old_endpoint(self):
        cluster, _ = self.launched()
        (self.root / "scripts/lib.sh").write_text(":\n")
        self.fixture("inventory", {**json.loads((self.fixtures / "inventory.json").read_text()),
                                   "services": []}, nth=2)
        self.fixture("inventory", {**json.loads((self.fixtures / "inventory.json").read_text()),
                                   "services": []}, nth=3)
        result = self.run_menu(["enter", "Check health", "Continue", "Back"], PULSAR_MENU_PARENT="Home",
                               PULSAR_MODEL_LIBRARY_DIR=str(cluster.store.root))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("does not show one running service", self.text(result))
        self.assertNotIn("Healthy", self.text(result))
        self.assertEqual(self.commands(), ["inventory --json"] * 3)

    def test_a_configured_port_is_not_a_live_port_on_the_list_or_service_page(self):
        raw = service(SPEC, port=9123)
        raw["ranks"][0]["observed_api_port"] = None
        self.inventory(inventory(raw))
        text = self.walk("enter", "Back", "Back")
        self.assertNotIn("9123", self.menus()[0][1])
        self.assertNotIn("9123", text)

    def test_without_a_record_neither_the_current_port_nor_authentication_is_assumed(self):
        text = self.walk("enter", "Back", "Back")
        self.assertNotIn("How to connect", self.menus()[1])
        self.assertNotIn("Check health", self.menus()[1])
        self.assertIn("View logs", self.menus()[1])
        self.assertIn("API Unknown", text)
        self.assertNotIn("http://", text)
        self.assertNotIn("No key required", text)

    def test_verification_uses_a_recorded_service_id_and_no_health_probe(self):
        from tests.test_service_verification import observation
        cluster, plan = self.launched()
        self.fixture("other", envelope(observation(plan)))
        result = self.run_menu(["enter", "Verify running service", "Continue", "Back", "Back"], PULSAR_MENU_PARENT="Home",
                               PULSAR_MODEL_LIBRARY_DIR=str(cluster.store.root))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Verified the recipe", self.text(result))
        self.assertEqual(self.commands(), ["inventory --json", "inventory --json",
                                           f"observe --service-id {plan['service_id']} --json", "inventory --json"])
        self.assertEqual(self.questions(), [])

    def test_incomplete_launch_identity_does_not_block_logs_or_trigger_a_check_of_defaults(self):
        text = self.walk("enter", "Verify running service", "Continue", "Back", "Back")
        self.assertIn("cannot identify every running container", text)
        self.assertIn("View logs", self.menus()[1])
        self.assertIn("Stop service…", self.menus()[1])
        self.assertEqual(self.commands(), ["inventory --json", "inventory --json"])

    def test_the_only_service_is_selected_on_the_list_and_back_returns_there(self):
        text = self.walk("enter", "esc", "Back")
        self.assertIn("1 Pulsar service", text)
        listing, detail, again = self.menus()
        self.assertIn("org/model running", listing[1])
        self.assertEqual(listing[-4:], ["Refresh services", "Detailed inventory…", "Stop all services…", "Back"])
        self.assertEqual(detail[-2:], ["Stop service…", "Back"])
        self.assertNotIn("Stop all services…", detail)
        self.assertNotIn("Stop every service…", detail)
        self.assertEqual(again, listing)
        self.assertEqual(self.inventories(), 1)

    def test_an_unverified_service_outside_the_catalog_blocks_only_stop_all(self):
        other = service(THIRD, keys=("w1",), ownership="mismatch", safe=False)
        self.inventory(inventory(service(SPEC), other))
        text = self.walk("enter", "Back", "Back")
        self.assertIn("Pulsar could not verify every service. Check Detailed inventory.", text)
        self.assertNotIn("Stop all services…", self.menus()[0])
        self.assertIn("Stop service…", self.menus()[1])
        self.assertEqual(self.questions(), [])

    def test_disputed_service_alone_does_not_confirm_an_empty_cluster(self):
        disputed = service(THIRD, keys=("w1",), ownership="mismatch", safe=False)
        self.inventory(inventory(disputed))
        text = self.walk("Back")
        self.assertNotIn("No Pulsar service is running", text)
        self.assertIn("Pulsar could not verify service ownership. Check Detailed inventory.", text)
        self.assertIn("Pulsar labels do not match", text)
        self.assertEqual(self.menus(), [["Running services", "Refresh services", "Detailed inventory…",
                                         "Run diagnostics", "Back"]])

    def test_unmanaged_work_alone_keeps_the_empty_service_actions(self):
        other = service(THIRD, keys=("w1",), ownership="unknown", safe=False)
        self.inventory(inventory(other))
        text = self.walk("Back")
        self.assertIn("No Pulsar service is running", text)
        self.assertIn("not started by Pulsar", text)
        self.assertEqual(self.menus(), [["Running services", "Serve a model…", "Refresh services",
                                         "Detailed inventory…", "Back"]])

    def test_a_managed_label_requires_verification_but_unmanaged_work_does_not(self):
        other = service(THIRD, keys=("w1",), ownership="unknown", safe=False)
        for labelled in (False, True):
            self.answers = self.root / f"answers-{labelled}"
            other["ranks"][0]["labels"] = {MANAGED: "true"} if labelled else {}
            self.inventory(inventory(service(SPEC), other))
            self.walk("Back")
            self.assertEqual("Stop all services…" in self.menus()[-1], not labelled)

    def test_mixed_ownership_does_not_offer_recorded_service_verification(self):
        self.inventory(inventory(service(SPEC, ownership="mixed", safe=False)))
        self.walk("enter", "Back", "Back")
        self.assertNotIn("Verify running service", self.menus()[1])
        self.assertIn("Refresh service information", self.menus()[1])

    def test_a_partial_inventory_cannot_offer_a_stop_even_if_the_row_claims_safe(self):
        self.inventory(inventory(service(SPEC), unobserved=("w2",)))
        text = self.walk("0", "Back", "Back")
        self.assertIn("spark-3 did not answer", text)
        for menu in self.menus():
            self.assertFalse([s for s in menu if s.startswith(("Stop", "Restart", "Switch"))], menu)

    def test_missing_machines_and_invalid_records_never_claim_absence(self):
        self.fixture("inventory", inventory(unobserved=("w1",)), nth=1)
        self.fixture("inventory", {"services": []}, nth=2)
        text = self.walk("Refresh services", "Back")
        self.assertIn("spark-2 did not answer", text)
        self.assertIn("could not be checked", text)
        self.assertNotIn("No Pulsar service is running", text)
        recovery = ["Running services", "Refresh services", "Detailed inventory…", "Run diagnostics", "Back"]
        self.assertEqual(self.menus(), [recovery, recovery])
        self.assertEqual(self.default_log.read_text().splitlines()[-1], "Running services\t3")
        self.assertEqual(self.inventories(), 2)

    def test_unavailable_inventory_can_run_diagnostics_without_repeating_an_inventory(self):
        self.fixture("inventory", inventory(), rc=3)
        self.fixture("other", {"report": "Check the machines"}, rc=4)
        result = self.run_menu(["Run diagnostics", "Back"], PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Check the machines", self.text(result))
        self.assertEqual(self.commands(), ["inventory --json", "doctor"])
        self.assertEqual(self.menus()[0], self.menus()[1])
        self.assertEqual(self.default_log.read_text().splitlines(), ["Running services\t3", "Running services\t2"])
        self.assertNotIn("No Pulsar service is running", self.text(result))

    def test_partial_inventory_diagnostics_return_to_the_list_until_refresh(self):
        self.fixture("inventory", inventory(service(SPEC), unobserved=("w2",)), nth=1)
        result = self.run_menu(["Run diagnostics", "Refresh services", "Back"], PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), ["inventory --json", "doctor", "inventory --json"])
        first, second, fresh = self.menus()
        self.assertEqual(first, second)
        self.assertIn("Run diagnostics", first)
        self.assertNotIn("Stop all services…", first)
        self.assertNotIn("Run diagnostics", fresh)
        self.assertIn("Stop all services…", fresh)

    def test_interrupted_diagnostics_do_not_retry_the_service_inventory(self):
        self.fixture("inventory", {"services": []})
        self.fixture("other", {}, rc=130)
        result = self.run_menu(["Run diagnostics"], PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(self.commands(), ["inventory --json", "doctor"])

    def test_only_complete_absence_offers_serve(self):
        self.inventory(inventory())
        text = self.walk("Back")
        self.assertIn("No Pulsar service is running", text)
        self.assertEqual(self.menus(), [["Running services", "Serve a model…", "Refresh services",
                                         "Detailed inventory…", "Back"]])

    def test_an_omitted_machine_never_implies_an_empty_cluster(self):
        document = inventory()
        del document["nodes"]["w2"]
        self.inventory(document)
        text = self.walk("Back")
        self.assertIn("does not cover the saved cluster", text)
        self.assertNotIn("No Pulsar service is running", text)
        self.assertNotIn("Serve a model…", self.menus()[0])

    def test_membership_change_hides_stop_even_when_every_machine_answered(self):
        self.inventory(dict(inventory(service(SPEC)), topology_id="b" * 64))
        text = self.walk("enter", "Back", "Back")
        self.assertIn("saved cluster changed", text)
        for menu in self.menus():
            self.assertFalse([s for s in menu if s.startswith(("Stop", "Restart", "Switch"))], menu)

    def test_a_failed_command_cannot_confirm_absence_with_an_old_document(self):
        self.fixture("inventory", inventory(), rc=3)
        text = self.walk("Back")
        self.assertIn("could not be checked", text)
        self.assertNotIn("No Pulsar service is running", text)

    def test_refresh_after_disappearance_returns_to_the_list(self):
        self.fixture("inventory", inventory(service(OTHER)), nth=2)
        text = self.walk("enter", "Refresh service information", "Back")
        self.assertIn("That service was not seen", text)
        self.assertIn("org/other running", self.menus()[-1][1])
        self.assertEqual(self.inventories(), 2)
        self.assert_list_back()

    def assert_list_back(self):
        self.assertEqual(self.menus()[-1][-1], "Back")
        self.assertEqual(self.default_log.read_text().splitlines()[-1],
                         f"Running services\t{len(self.menus()[-1]) - 2}")

    def test_new_launch_with_the_same_recipe_returns_to_the_service_list(self):
        self.inventory(inventory(service(SPEC, plan=PLAN_ID)))
        self.fixture("inventory", inventory(service(SPEC, plan="5" * 64)), nth=2)
        text = self.walk("enter", "Refresh service information", "enter")
        self.assertIn("The service changed", text)
        self.assertEqual(len(self.menus()), 3)
        self.assertIn("org/model running", self.menus()[-1][1])
        self.assert_list_back()
        self.assertEqual(self.inventories(), 2)

    def test_even_one_replaced_container_closes_the_old_details(self):
        old = service(SPEC, plan=PLAN_ID)
        new = service(SPEC, plan=PLAN_ID)
        old["ranks"][2]["container_id"] = "3" * 64
        new["ranks"][2]["container_id"] = "4" * 64
        self.inventory(inventory(old))
        self.fixture("inventory", inventory(new), nth=2)
        text = self.walk("enter", "Refresh service information", "Back")
        self.assertIn("The service changed", text)
        self.assertEqual(len(self.menus()), 3)
        self.assert_list_back()

    def test_refresh_keeps_the_same_launch_when_only_row_order_changes(self):
        old = service(SPEC, plan=PLAN_ID)
        new = service(SPEC, plan=PLAN_ID)
        new["ranks"].reverse()
        self.inventory(inventory(old, service(OTHER)))
        self.fixture("inventory", inventory(service(OTHER), new), nth=2)
        text = self.walk("enter", "Refresh service information", "Back", "Back")
        self.assertNotIn("The service changed", text)
        self.assertEqual(self.menus()[1], self.menus()[2])
        self.assertEqual(self.default_log.read_text().splitlines()[-1], "Running services\t1")
        self.assertEqual(self.inventories(), 2)

    def test_detailed_inventory_returns_to_its_list_action_and_reflects_changes(self):
        self.fixture("inventory", inventory(), nth=2)
        result = self.run_menu(["Detailed inventory…", "Back"], PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), ["inventory --json", "inventory menu", "inventory --json"])
        self.assertIn("No Pulsar service is running", self.text(result))
        self.assertEqual(self.default_log.read_text().splitlines()[-1], "Running services\t2")

    def test_stop_carries_the_selected_identity_and_discards_the_old_list(self):
        self.inventory(inventory(service(SPEC), service(OTHER)))
        self.fixture("inventory", inventory(service(SPEC)), nth=2)
        log = stop_runner(self.root)
        self.walk("1", "Stop service…", "yes", "Continue", "Back")
        reviews = [json.loads(row) for row in log.read_text().splitlines()]
        args = ["--reference", reviews[0][2], "stop", OTHER]
        self.assertEqual(reviews, [["preview", *args], ["apply", "0" * 64, *args]])
        self.assertEqual(json.loads((self.root / "stop-selection.json").read_text()),
                         json.loads((self.fixtures / "inventory.json").read_text()))
        self.assertEqual(self.inventories(), 2)
        self.assertNotIn("org/other", " ".join(self.menus()[-1]))

    def test_stop_all_refuses_changed_scope_and_requires_new_approval(self):
        self.inventory(inventory(service(SPEC), service(OTHER)))
        self.fixture("inventory", inventory(service(OTHER)), nth=2)
        log = stop_runner(self.root, apply=(3,))
        self.walk("Stop all services…", "yes", "no", "Back")
        self.assertEqual([json.loads(row) for row in log.read_text().splitlines()],
                         [["preview", "stop-all"], ["apply", "0" * 64, "stop-all"], ["preview", "stop-all"]])
        self.assertIn("machine-0", self.questions()[0])
        self.assertIn("machine-1", self.questions()[1])
        self.assertEqual(self.inventories(), 2)
        self.assertIn("org/other running", self.menus()[-1][1])
        self.assertNotIn("org/model", " ".join(self.menus()[-1]))

    def test_declining_a_changed_single_stop_discards_the_previous_card(self):
        self.fixture("inventory", inventory(service(OTHER)), nth=2)
        log = stop_runner(self.root, apply=(3,))
        text = self.walk("enter", "Stop service…", "yes", "esc", "Back")
        self.assertIn("That service was not seen", text)
        self.assertEqual(self.inventories(), 2)
        self.assertIn("org/other running", self.menus()[-1][1])
        reviews = [json.loads(row) for row in log.read_text().splitlines()]
        args = ["--reference", reviews[0][2], "stop", SPEC]
        self.assertEqual(reviews, [["preview", *args], ["apply", "0" * 64, *args], ["preview", *args]])

    def test_outside_services_get_no_catalog_recipe_or_result_claim(self):
        for fields in ({}, {"selected_spec_id": THIRD, "spec_id": OTHER, "matches_selected_spec": False}):
            with self.subTest(fields=fields):
                page = services_page.Page(inventory(dict(service(THIRD), **fields)), [], from_home=True)
                text = " ".join(page.screen(THIRD, width=80).split())
                self.assertIn("Started outside this catalog", text)
                self.assertNotIn("Recipe", text)
                self.assertNotIn("Published results", text)

    def test_selection_tracks_the_launch_and_endpoint_across_refreshes(self):
        launch = service(SPEC, plan=PLAN_ID)
        launch["ranks"][0]["container_id"] = "1" * 64

        def selection(**options):
            return services_page.Page(inventory(launch, **options), []).selection(SPEC)

        original = selection(minutes=3)
        launch["ranks"].reverse()
        self.assertEqual(selection(), original)
        for field, value in (("container_id", "2" * 64), ("observed_api_port", 8001)):
            with self.subTest(field=field):
                rank = launch["ranks"][-1]
                before = rank[field]
                rank[field] = value
                self.assertNotEqual(selection(), original)
                rank[field] = before

    def test_an_outside_service_has_its_own_review_and_no_global_control(self):
        self.inventory(inventory(service(THIRD)))
        log = stop_runner(self.root)
        self.walk("0", "Stop service…", "esc", "Back", "Back")
        self.assertEqual(self.menus()[1], ["Running services", "View logs", "Refresh service information",
                                           "Stop service…", "Back"])
        preview = json.loads(log.read_text())
        self.assertEqual(preview, ["preview", "--reference", preview[2], "stop", THIRD])
        self.assertEqual(json.loads((self.root / "stop-selection.json").read_text())["services"][0]["conf"], THIRD)
        self.assertEqual(self.inventories(), 1)

    def test_a_partial_stop_requires_inspection_instead_of_a_retry(self):
        log = stop_runner(self.root, apply=(1,))
        self.walk("Stop all services…", "yes", "Continue", "Back")
        self.assertEqual(len(log.read_text().splitlines()), 2)
        self.assertEqual(self.inventories(), 2)
        self.assertEqual(len(self.questions()), 1)

    def test_interrupting_stop_all_prevents_execution(self):
        log = stop_runner(self.root)
        self.walk("Stop all services…", "ctrl-c", rc=130)
        self.assertEqual(json.loads(log.read_text()), ["preview", "stop-all"])


class OneService(Page):
    def test_interrupted_inventory_reader_does_not_open_a_recovery_menu(self):
        result = self.run_menu(["Back"], FAIL_READ="services", FAIL_READ_RC="130",
                               FAIL_OUTPUT="partial", **self.fail_plan_read())
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(self.menus(), [])
        self.assertEqual(self.commands(), ["inventory --json"])

    def test_interrupted_stop_outcome_does_not_refresh_or_repeat_the_stop(self):
        extra = self.fail_plan_read()
        for action, command in (("Stop…", f"stop {SPEC}"), ("Stop every service…", "stop --all --yes")):
            with self.subTest(action=action):
                for path in (self.choose_log, self.answers.with_suffix(".n"), self.log):
                    path.unlink(missing_ok=True)
                result = self.run_menu([action, "yes", "Continue", "Back"], FAIL_READ="outcome",
                                       FAIL_READ_RC="130", FAIL_OUTPUT="partial", **extra)
                self.assertEqual(result.returncode, 130, result.stderr)
                self.assertEqual(self.commands(), ["inventory --json", command])
                self.assertEqual(self.menus(), [CARD_CHOICES])

    def test_interrupted_connection_card_cannot_report_a_missing_api(self):
        (self.fixtures / "status.result").write_text(json.dumps(STATUS_OK))
        (self.root / "scripts/connect_card.py").write_text("print('partial card')\nraise SystemExit(130)\n")
        result = self.run_menu(["How to connect (a first request to copy)", "Continue", "Back"])
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(self.commands(), ["inventory --json", f"status {SPEC}"])
        self.assertEqual(self.menus(), [CARD_CHOICES])
        self.assertNotIn("partial card", result.stdout)
        self.assertNotIn("did not find its API", result.stdout)

    def test_interrupted_log_command_display_does_not_reopen_the_service(self):
        result = self.run_menu(["Logs", "Back"], FAIL_READ="--same-as", FAIL_READ_RC="130",
                               FAIL_OUTPUT="partial", **self.fail_plan_read())
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(self.commands(), ["inventory --json", f"logs {SPEC}"])
        self.assertEqual(self.menus(), [CARD_CHOICES])

    def test_failed_service_display_readers_cannot_run_the_command(self):
        extra = self.fail_plan_read()
        for action, reader, rc in (("Stop…", "service-name", 130), ("Stop…", "service-shown", 130),
                                   ("Stop…", "service-shown", 2),
                                   ("Check it now", "service-shown", 2), ("Logs", "service-shown", 130)):
            with self.subTest(action=action, reader=reader, rc=rc):
                for path in (self.choose_log, self.answers.with_suffix(".n"), self.log):
                    path.unlink(missing_ok=True)
                answers = [action, "yes", "esc", "Back"] if action == "Stop…" else [action, "Back"]
                result = self.run_menu(answers, FAIL_READ=reader, FAIL_READ_RC=str(rc), FAIL_OUTPUT="partial", **extra)
                self.assertEqual(result.returncode, 130 if rc == 130 else 0, result.stderr)
                self.assertEqual(self.commands(), ["inventory --json"])
                self.assertNotIn("Same as:", result.stdout)

    def test_it_opens_on_the_service_with_what_the_inventory_holds_and_one_capture(self):
        result = self.run_menu(["Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [CARD_CHOICES])
        text = self.text(result)
        # One name, as home's Serving line has it.
        self.assertIn("org/model running on spark-1, spark-2, spark-3 · port 8000", text)
        self.assertIn("Seen by the service inventory less than a minute ago", text)
        self.assertIn("Model served-model, the model name requests use", text)
        # The API comes from the inventory the Seen row names, as status itself has it: rank 0's port
        # on its node, here this machine, so the Connect card's loopback note applies. With no launch
        # plan named, the key is not recorded; health needs Check it now.
        self.assertIn("API http://127.0.0.1:8000/v1 · seen, only from spark-1", text)
        self.assertIn("Key not recorded: add the key header if the service was started with one", text)
        self.assertIn("Health not checked here; choose Check it now", text)
        self.assertNotIn("192.0.2.1", text)
        self.assertEqual(self.commands(), ["inventory --json"])
        self.assert_plain_choices()

    def test_the_key_requirement_comes_from_the_launch_plan_its_containers_name(self):
        from model_library.state import Store
        store = Store(self.root / "model-library")
        for api_auth, words in ((True, "Key required: requests send the key the service was started with · "
                                       "from its launch record"),
                                (False, "Key none: the API accepts requests without a key · from its launch record")):
            with self.subTest(api_auth=api_auth):
                for path in (self.choose_log, self.answers.with_suffix(".n"), self.log):
                    path.unlink(missing_ok=True)
                store.put("service-plans", PLAN_ID, {"ranks": [], "api_auth": api_auth})
                # Rank 0 on another node: its control address, with no loopback note.
                self.inventory(inventory(service(SPEC, keys=("w1", "w2", "head"), plan=PLAN_ID)))
                result = self.run_menu(["Back"])
                self.assertEqual(result.returncode, 0, result.stderr)
                text = self.text(result)
                self.assertIn(words, text)
                self.assertIn("API http://192.0.2.2:8000/v1 · seen Key", text)
                self.assertNotIn("only from", text)
                # Still one probe: the card reads the saved record, not the service.
                self.assertEqual(self.commands(), ["inventory --json"])

    def test_the_launch_record_is_read_where_dotenv_puts_the_model_library(self):
        # Every ./pulsar command takes the library location from lib.sh, which reads this checkout's
        # .env; the double stands in for it. The process value has no record of this service.
        from model_library.state import Store
        library = self.fixtures / "dotenv-library"
        Store(library).put("service-plans", PLAN_ID, {"ranks": [], "api_auth": True})
        (self.root / "scripts" / "lib.sh").write_text(f"PULSAR_MODEL_LIBRARY_DIR={library}\n")
        self.inventory(inventory(service(SPEC, keys=("w1", "w2", "head"), plan=PLAN_ID)))
        result = self.run_menu(["Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Key required: requests send the key the service was started with · from its launch record",
                      self.text(result))

    def test_entering_takes_its_own_inventory_even_when_one_was_saved_just_now(self):
        # A Stop run elsewhere, such as Serve a model…'s before a refused Start, leaves the saved
        # record as it was: the service it shows may be gone.
        (self.root / "service-inventory.json").write_text(json.dumps(inventory(service(SPEC))))
        self.inventory(inventory())
        result = self.run_menu(["Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), ["inventory --json"])
        self.assertIn("No Pulsar service is running.", result.stdout)
        self.assertNotIn("org/model running", result.stdout)

    def test_check_it_now_fills_in_the_api_the_key_and_health_without_another_inventory(self):
        (self.fixtures / "status.result").write_text(json.dumps(STATUS_OK))
        result = self.run_menu(["Check it now", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), ["inventory --json", f"status {SPEC}"])
        text = self.text(result)
        self.assertIn("Same as: ./pulsar status abababababab", text)
        self.assertIn("API http://192.0.2.1:8000/v1 · checked less than a minute ago", text)
        self.assertIn("Key none: the API accepts requests without a key · checked", text)
        self.assertIn("Health answered /health less than a minute ago", text)

    def test_check_it_now_says_what_it_could_not_tell(self):
        for rc, words in (("1", "Health Check it now found no service less than a minute ago; it may have stopped"),
                          ("3", "Health Check it now could not tell less than a minute ago: a node did not answer")):
            with self.subTest(rc=rc):
                for path in (self.choose_log, self.answers.with_suffix(".n"), self.log,
                             self.fixtures / "status.count", self.fixtures / "inventory.count"):
                    path.unlink(missing_ok=True)
                self.fixture("status", rc=int(rc))
                result = self.run_menu(["Check it now", "Back"])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(words, self.text(result))
                self.assertIn("API not found by Check it now", self.text(result))

    def test_how_to_connect_checks_once_then_reuses_that_check(self):
        (self.fixtures / "status.result").write_text(json.dumps(STATUS_OK))
        result = self.run_menu(["How to connect (a first request to copy)", "Continue",
                                "How to connect (a first request to copy)", "Continue", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), ["inventory --json", f"status {SPEC}"])
        text = self.text(result)
        self.assertEqual(text.count("API: http://192.0.2.1:8000/v1"), 2)
        self.assertIn("Auth: none; the API accepts requests without a key", text)
        self.assertIn("From Check it now, less than a minute ago.", text)

    def test_logs_names_its_command(self):
        result = self.run_menu(["Logs", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), ["inventory --json", f"logs {SPEC}"])
        self.assertIn("Same as: ./pulsar logs abababababab", self.text(result))

    def test_stop_keeps_todays_question_then_looks_again(self):
        (self.fixtures / "stop.inventory").write_text(json.dumps(inventory()))
        result = self.run_menu(["Stop…", "yes", "Continue", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.questions(), [f"Stop and remove the service containers of org/model [{SPEC[:12]}] on "
                                            "spark-1, spark-2, spark-3? Model files, pins and archives are kept."])
        # The Stop forgets the capture: the page looks again, once, and finds nothing running.
        self.assertEqual(self.commands(), ["inventory --json", f"stop {SPEC}", "inventory --json"])
        text = self.text(result)
        self.assertIn("✓ Stop finished for org/model. Model files, pins and archives are kept.", text)
        self.assertIn("Same as: ./pulsar stop abababababab", text)
        self.assertIn("No Pulsar service is running.", text)
        self.assertEqual(self.menus()[-1], ["Running services", "Serve a model…", "Look again", "Back"])
        self.assert_plain_choices()

    def test_expired_standalone_stop_uses_the_new_worker_check(self):
        data = inventory(service(SPEC))
        data["worker"]["status"] = "unreachable"
        for action in ("Stop…", "Stop every service…"):
            with self.subTest(action=action):
                self.setUp()
                self.fixture("inventory", data, nth=2)
                with (self.root / "scripts/ui.sh").open("a") as stream:
                    stream.write("""
date() {
  if [[ $* = +%s && -s $CHOOSE_LOG ]]; then echo $(( $(command date +%s) + 90 )); else command date "$@"; fi
}
""")
                result = self.run_menu([action, "Back"])
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.commands(), ["inventory --json"] * 2)
                self.assertEqual(self.questions(), [])
                self.assertNotIn("No Pulsar service was seen just now", self.text(result))
                self.assertNotIn("Stop…", self.menus()[-1])
                self.assertNotIn("Stop every service…", self.menus()[-1])

    def test_a_declined_stop_changes_nothing_and_does_not_look_again(self):
        result = self.run_menu(["Stop…", "no", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), ["inventory --json"])
        self.assertIn("Nothing was stopped.", result.stdout)

    def test_restart_is_a_two_step_plan_that_starts_on_cancel(self):
        (self.fixtures / "stop.inventory").write_text(json.dumps(inventory()))
        result = self.run_menu(["Restart…", "Go ahead", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[1], ["Restart a service", "Cancel", "Go ahead", "Details"])
        self.assertIn("Restart a service\t0", self.default_log.read_text().splitlines())
        text = self.text(result)
        self.assertIn("Restart org/model on spark-1, spark-2 and spark-3", text)
        self.assertIn("1. Stop org/model on spark-1, spark-2 and spark-3. Its model files are kept.", text)
        self.assertIn("2. Start it again on the same machines and wait until it answers.", text)
        self.assertIn("org/model keeps serving until step 1. If step 2 fails, nothing is serving", text)
        # The page's capture serves the plan and Stop's own check; Start runs its own checks.
        self.assertEqual(self.commands(), ["inventory --json", f"stop {SPEC}", f"start {SPEC}", "inventory --json"])
        self.assert_no_unapproved_authority()
        self.assert_plain_choices()

    def test_restart_of_a_one_node_service_starts_it_on_the_node_it_ran_on(self):
        self.entries(checked(home=HOME, local_state="ready", geometry={"nodes": 1, "tp": 1, "pp": 1}))
        self.inventory(inventory(service(SPEC, keys=("w1",))))
        result = self.run_menu(["Restart…", "Go ahead", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran()[:2], [f"stop {SPEC}", f"start {SPEC} --node spark-2"])

    def test_restart_checks_the_actual_machine_ids_before_accepting_default_placement(self):
        names = NodeNames({"n0": "same", "n1": "spark-2", "n2": "same"}, ["n0", "n1", "n2"])
        topology = json.loads(self.topology.read_text())
        topology["nodes"][0]["hostname"] = topology["nodes"][2]["hostname"] = "same"
        for count, keys, allowed in ((3, ("head", "w1", "w2"), True),
                                     (2, ("w2", "w1"), False),
                                     (2, ("head",), False)):
            with self.subTest(count=count, keys=keys):
                state = checked(home=HOME, local_state="ready", geometry={"nodes": count, "tp": count, "pp": 1})
                live = inventory(service(SPEC, keys=keys))
                live["nodes"]["head"]["hostname"] = live["nodes"]["w2"]["hostname"] = "same"
                page = services_page.Page(live, [state], names=names, topology=topology)
                self.assertEqual("restart" in dict(page.choices(SPEC)), allowed)

    def test_restart_is_not_offered_where_start_would_use_other_nodes_or_another_recipe(self):
        for document, reason in (
                # Start runs a recipe on the nodes it names when they are cabled as it needs;
                # this fixture's saved cluster records no links.
                (inventory(service(SPEC, keys=("w1", "w2", "head"))),
                 "Restart not offered: spark-2 and spark-3 share no link in the saved cluster"),
                (inventory(service(SPEC, matches=False)),
                 "Restart not offered: it was started from a modified recipe")):
            with self.subTest(reason=reason):
                for path in (self.choose_log, self.answers.with_suffix(".n"), self.log):
                    path.unlink(missing_ok=True)
                self.inventory(document)
                result = self.run_menu(["Back"])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("Restart…", self.menus()[0])
                self.assertIn("Switch to another model…", self.menus()[0])
                self.assertIn(reason, self.text(result))

    def test_switch_opens_the_serve_list_and_its_plan_stops_this_service_directly_before_start(self):
        # org/other serves on one machine; org/model runs on all three, so it is stopped wherever it runs.
        self.entries(checked(home=HOME, local_state="ready"),
                     checked(spec_id=OTHER, model_id="org/other", home={**HOME, "node_id": "n2"},
                             local_state="ready", geometry={"nodes": 1, "tp": 1, "pp": 1}))
        self.fixture("prepare-plan", envelope(prepare_plan(("n2", "reuse"))))
        self.fixture("image-plan", envelope(image_plan((2, "ok"))))
        self.fixture("start-plan", envelope({"checks": []}))
        (self.fixtures / "stop.inventory").write_text(json.dumps(inventory()))
        result = self.run_menu(["Switch to another model…", "1", "2", "Go ahead", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[1][0], "Switch to another model")
        self.assertEqual(self.menus()[3], ["Switch to another model", "Cancel", "Go ahead", "Change…", "Details"])
        text = self.text(result)
        self.assertIn("1. Stop org/model on spark-1, spark-2 and spark-3; you are switching from it. It holds port "
                      "8000. Its model files are kept. 2. Start the service", text)
        self.assertIn("org/model keeps serving until step 1.", text)
        self.assertEqual(self.ran(), [f"stop {SPEC}", f"start {OTHER} --node spark-3"])
        # No second inventory before the run: the page's capture is shared.
        self.assertEqual(self.commands()[:2], ["inventory --json", f"model prepare {OTHER} --node spark-3 --plan --json"])
        self.assert_no_unapproved_authority()
        self.assert_plain_choices()


class SeveralOrNone(Page):
    def test_several_services_are_a_list_of_their_names(self):
        self.inventory(inventory(service(SPEC), service(OTHER, keys=("w2",), port=8001), service(THIRD, "stale")))
        result = self.run_menu(["1", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        # A name too long for the row is a card of two lines, cut where words break.
        self.assertEqual(self.menus()[0], [
            "Running services", "org/model running on spark-1, spark-2, spark-3 · port 8000",
            "org/other running on spark-3 · port 8001",
            "  exited containers of served-model remain on spark-1, spark-2, spark-3",
            "    · outside the catalog", "Stop every service…", "Back"])
        self.assertIn("3 Pulsar services", result.stdout)
        # Back from a service returns to the list; one capture serves both.
        self.assertEqual(self.menus()[1][0], "Running services")
        self.assertIn("org/other running on spark-3 · port 8001", self.text(result))
        self.assertEqual(self.menus()[2], self.menus()[0])
        self.assertEqual(self.commands(), ["inventory --json"])
        self.assert_plain_choices()

    def test_stop_every_service_keeps_todays_question_naming_each(self):
        self.inventory(inventory(service(SPEC), service(OTHER, keys=("w2",), port=8001)))
        (self.fixtures / "stop-all.inventory").write_text(json.dumps(inventory()))
        result = self.run_menu(["Stop every service…", "yes", "Continue", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        question = self.questions()[0]
        self.assertIn(f"org/model [{SPEC[:12]}] on spark-1, spark-2, spark-3", question)
        self.assertIn(f"org/other [{OTHER[:12]}] on spark-3", question)
        self.assertIn("Containers Pulsar does not manage are untouched.", question)
        self.assertEqual(self.ran(), ["stop --all --yes"])
        self.assertIn("Same as: ./pulsar stop --all --yes", self.text(result))

    def test_serve_a_model_from_an_empty_page_reuses_its_capture(self):
        self.inventory(inventory())
        result = self.run_menu(["Serve a model…", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([menu[0] for menu in self.menus()], ["Running services", "Serve a model",
                                                              "Running services"])
        # The Serve list and the page again: one inventory serves all three.
        self.assertEqual(self.commands(), ["inventory --json"])

    def test_none_running_is_said_only_when_every_node_answered(self):
        self.inventory(inventory())
        result = self.run_menu(["Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("No Pulsar service is running.", result.stdout)
        self.assertEqual(self.menus(), [["Running services", "Serve a model…", "Look again", "Back"]])
        for path in (self.choose_log, self.answers.with_suffix(".n")):
            path.unlink()
        self.inventory(inventory(unobserved=("w2",)))
        result = self.run_menu(["Look again", "Back"])
        text = self.text(result)
        self.assertNotIn("No Pulsar service is running", text)
        self.assertIn("No Pulsar service was seen on the nodes that answered. spark-3 did not answer the service "
                      "inventory, so what runs there is unknown, not absent.", text)
        # Look again takes a new capture.
        self.assertEqual(self.inventories(), 3)

    def test_a_node_that_did_not_answer_leaves_others_unknown_on_the_card(self):
        self.inventory(inventory(service(SPEC, keys=("head", "w1"), safe=False), unobserved=("w2",)))
        self.entries(checked(home=HOME, local_state="ready", geometry={"nodes": 2, "tp": 2, "pp": 1}))
        result = self.run_menu(["Back"])
        text = self.text(result)
        self.assertIn("Not seen spark-3 did not answer the service inventory, so what runs there is unknown, not "
                      "absent", text)
        # Stop needs every node to answer: not offered, and why.
        self.assertNotIn("Stop…", self.menus()[0])
        self.assertIn("Stop not offered while spark-3 does not answer, because Pulsar cannot see everything the "
                      "service runs", text)
        self.assertNotIn("Inventory has not established", text)

    def test_failed_worker_check_leaves_standalone_services_read_only(self):
        data = inventory(service(SPEC), service(THIRD))
        data["worker"]["status"] = "unreachable"
        self.inventory(data)
        result = self.run_menu(["1", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), ["inventory --json"])
        self.assertIn("Logs", self.menus()[1])
        for menu in self.menus():
            for action in ("Stop…", "Stop every service…", "Restart…", "Switch to another model…"):
                self.assertNotIn(action, menu)

    def test_a_service_outside_the_catalog_can_be_stopped_and_gets_nothing_else(self):
        self.inventory(inventory(service(THIRD, served="experiment-model")))
        result = self.run_menu(["Stop…", "no", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[0], ["Running services", "Logs", "Stop…", "Stop every service…", "Back"])
        self.assertIn("experiment-model running on spark-1, spark-2, spark-3 · port 8000 · outside the catalog",
                      self.text(result))
        self.assertTrue(self.questions()[0].endswith("This service was started outside this catalog."))

    def test_work_pulsar_did_not_start_is_named_read_only_and_offered_nothing(self):
        container = {"service_id": "vllm-port80", "conf": None, "state": "running", "ownership": "unknown",
                     "container_name": "vllm-port80", "ranks": [{"rank": "0", "node": "head"}]}
        self.inventory(inventory(service(SPEC), container, gpu=(("head", 9216), ("w1", 1024))))
        result = self.run_menu(["Back"])
        text = self.text(result)
        self.assertIn("GPUs also used by 2 processes Pulsar did not start · 9.00 GiB on spark-1 · 1.00 GiB on spark-2 "
                      "(read-only)", text)
        self.assertIn("Others vllm-port80 · running · not started by Pulsar · read-only", text)
        self.assertEqual(self.menus(), [CARD_CHOICES])

    def test_an_inventory_that_could_not_run_is_not_read_as_nothing_running(self):
        self.fixture("inventory", rc=3)
        (self.fixtures / "inventory.json").unlink()
        result = self.run_menu(["Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("✗ Running services could not be checked: the service inventory exited 3", self.text(result))
        self.assertEqual(self.menus(), [["Running services", "Look again", "Back"]])
        self.assertEqual(self.default_log.read_text().splitlines(), ["Running services\t1"])


class WithoutGum(unittest.TestCase):
    def test_each_new_screen_names_the_commands_behind_its_choices(self):
        import os
        import subprocess
        import tempfile
        from tests.test_serve_menu import build_root, root_environment
        expected = {"services-menu.sh": ["./pulsar inventory", "./pulsar status SPEC", "./pulsar logs SPEC",
                                         "./pulsar observe --service-id ID --json",
                                         "./pulsar stop SPEC", "./pulsar start SPEC", "./pulsar stop --all --yes"],
                    "why-not-start.sh": ["./pulsar models list", "./pulsar start SPEC --dry-run",
                                         "./pulsar topology check", "./pulsar doctor", "./pulsar inventory"]}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_root(root, tuple(expected), gum=True)
            env = {key: value for key, value in os.environ.items() if not key.startswith(("PULSAR_", "GUM_"))}
            env.update(root_environment(root))
            for name, commands in expected.items():
                with self.subTest(name=name):
                    result = subprocess.run(["bash", str(root / "scripts" / name)], env=env, text=True,
                                            capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("needs an interactive terminal with Gum", result.stderr)
                    for command in commands:
                        self.assertIn(f"  {command}", result.stderr)
                    self.assertFalse((root / "pulsar.log").exists())


class Widths(unittest.TestCase):
    """The card and the list's names at 80, 60 and 44 columns, from the Python projection."""
    NAMES = NodeNames({"n0": "spark-1", "n1": "spark-2", "n2": "spark-3"}, ["n0", "n1", "n2"])

    def page(self, document, entries):
        return services_page.Page(document, entries, names=self.NAMES)

    def test_service_commands_use_the_complete_spec_for_an_ambiguous_prefix(self):
        row = checked(home=HOME)
        collision = dict(row, spec_id=SPEC[:12] + "c" * 52)
        for entries, reference in (([row], SPEC[:12]), ([row, collision], SPEC)):
            page = self.page(inventory(service(SPEC)), entries)
            for action in ("check", "logs", "stop"):
                with self.subTest(action=action, reference=reference):
                    self.assertEqual(page.command(SPEC, action, shown=True)[2], reference)
                    self.assertEqual(page.command(SPEC, action)[2], SPEC)

    def test_compact_service_summary_keeps_health_and_age_only_for_the_same_launch(self):
        from unittest.mock import patch
        endpoint = {"api_url": "http://127.0.0.1:8000", "api_auth": False, "served_name": "example",
                    "plan_id": "a" * 64, "container_ids": ["b" * 64]}
        result = {"healthy": True, "endpoint": endpoint}
        page = services_page.Page(inventory(service(SPEC)), [checked(home=HOME)], from_home=True,
                                  now=210, status={"rc": 0, "at": 150, "result": result})
        with patch.object(page, "endpoint", return_value=(endpoint, "")):
            for healthy, label in ((True, "Healthy"), (False, "Did not pass the API health check")):
                result["healthy"] = healthy
                for screen in (page.summary(SPEC, 32), page.screen(SPEC, width=32)):
                    self.assertIn(f"{label} · checked 1 minute ago", " ".join(screen.split()))
            result["endpoint"] = dict(endpoint, container_ids=["c" * 64])
            self.assertNotIn("Did not pass", page.summary(SPEC, 32))
            self.assertIn("Not checked", page.screen(SPEC, width=32))

    def test_every_line_fits_and_a_long_model_keeps_its_end(self):
        long = "organization-with-a-long-name/model-family-instruct-2607-fp8"
        entries = [checked(model_id=long, home=HOME, local_state="ready")]
        page = self.page(inventory(service(SPEC), service(THIRD, "stale"), unobserved=("w2",),
                                   gpu=(("head", 9216),)), entries)
        for width in (80, 60, 44):
            with self.subTest(width=width):
                for text in (page.screen(SPEC, width=width), page.screen(None, width=width)):
                    self.assertTrue(all(len(line) <= width for line in text.splitlines()), text)
                label = page.label(SPEC, width)
                for line in label.split("\x1f"):
                    self.assertLessEqual(len(line), width)
                self.assertIn("fp8", label)
                self.assertIn("port 8000", label.replace("\x1f", " "))

    def test_standalone_questions_and_cards_respect_a_failed_worker_check(self):
        data = inventory(service(SPEC, "stale"), service(THIRD))
        data["worker"]["status"] = "docker-error"
        page = self.page(data, [checked(home=HOME, local_state="ready")])
        for conf in (None, SPEC, THIRD):
            with self.subTest(conf=conf):
                self.assertIsNone(page.question(conf))
                self.assertTrue({"stop", "stop-all", "restart", "switch"}.isdisjoint(dict(page.choices(conf))))
                if conf:
                    card = " ".join(page.screen(conf, width=44).split())
                    self.assertNotIn("Stop… removes", card)
                    self.assertNotIn("and stop it", card)
                    self.assertIn("Stop not offered", card)

    def test_why_stop_is_not_offered_is_said_in_the_operators_words(self):
        entries = [checked(home=HOME, local_state="ready")]
        for document, words in (
                (inventory(service(SPEC, safe=False), unobserved=("w1", "w2")),
                 "Stop not offered while spark-2 and spark-3 do not answer, because Pulsar cannot see everything "
                 "the service runs"),
                (inventory(service(SPEC, safe=False)),
                 "Stop not offered: the service inventory could not confirm Pulsar can stop all of it (not every "
                 "confirmed node is observable for cleanup)")):
            with self.subTest(words=words):
                text = " ".join(self.page(document, entries).screen(SPEC, width=200).split())
                self.assertIn(words, text)
                self.assertNotIn("Inventory has not established", text)

    def test_every_choice_uses_plain_words(self):
        entries = [checked(home=HOME, local_state="ready")]
        for home, rule in ((False, STANDALONE_FORBIDDEN), (True, FORBIDDEN)):
            for document, targets in ((inventory(service(SPEC), service(THIRD)), (SPEC, THIRD, None)),
                                      (inventory(), (None,))):
                page = services_page.Page(document, entries, names=self.NAMES, from_home=home)
                for target in targets:
                    with self.subTest(home=home, target=target):
                        for _, label in page.choices(target):
                            self.assertIsNone(rule.search(label), label)


if __name__ == "__main__":
    unittest.main()
