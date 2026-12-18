"""Why will a model not start?: Start's checks without starting, each blocker
with its fix as an intent. Driven with doubles for ui.sh, ./pulsar and the
menus a fix opens (tests/test_serve_menu.build_root); nothing here reaches
Docker, SSH, a GPU or the Hub."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import start_reasons  # noqa: E402
from tests.test_catalog_menu import HOME, checked  # noqa: E402
from tests.test_serve_menu import Harness  # noqa: E402
from tests.test_serve_plan import SPEC, envelope, start_blocked  # noqa: E402

TITLE = "Why will a model not start?"


def check(name, outcome, message=""):
    return {"id": name, "outcome": outcome, "node": None, "message": message}


FILES_CHECKS = [check("recipe", "pass"), check("topology", "pass"),
                check("model-files", "fail", "model files are not prepared on every serving rank"),
                check("image", "not_run", "not checked: an earlier blocker ended the checks")]


def passing_checks(nodes=3):
    from scripts.container_runtime import service_identifier
    from scripts.start_checks import CHECK_IDS
    from tests.test_serve_menu import TOPOLOGY_ID
    checks = [check(name, "pass") for name in CHECK_IDS if nodes > 1 or name not in ("fabric", "preflight")]
    return {"spec_id": SPEC, "selected_spec_id": SPEC, "matches_selected_spec": True,
            "service_id": service_identifier(SPEC, TOPOLOGY_ID, [f"n{i}" for i in range(nodes)]),
            "effective_spec": {"recipe": {"geometry": {"nodes": nodes}}},
            "lifecycle_action": "dry-run", "checks": checks}


class WhyNotStart(Harness):
    MENUS = ("why-not-start.sh",)
    MENU = "why-not-start.sh"

    def setUp(self):
        super().setUp()
        for name, word in (("serve-menu.sh", "serve menu"), ("services-menu.sh", "services menu"),
                           ("cluster-overview.sh", "cluster check")):
            script = self.root / "scripts" / name
            script.write_text(f'#!/usr/bin/env bash\necho "{word} $*" >> "$PULSAR_LOG"\n')
            script.chmod(0o755)
        self.entries(checked(home=HOME, local_state="ready"))

    def blocked(self, *codes, checks=FILES_CHECKS, fix=None):
        document = start_blocked(*codes, checks=checks)
        for record in document["error"]["details"]:
            record["fix"] = fix
        self.fixture("start-plan", document, rc=1)

    def text(self, result):
        return " ".join(result.stdout.split())

    def test_help_keeps_the_chosen_machine_and_spec_through_a_correction_and_recheck(self):
        from tests.test_serve_menu import UI_DOUBLE
        (self.root / "scripts/ui.sh").write_text((ROOT / "scripts/ui.sh").read_text() + UI_DOUBLE)
        self.entries(checked(geometry={"nodes": 1, "tp": 1, "pp": 1}, home=HOME, local_state="ready"))
        self.blocked("model_files_not_ready")
        result = self.run_menu(["enter", "1", "Serve a model…", "Check again", "Back", "Back"],
                               PULSAR_MENU_PARENT="Home › Help and troubleshooting")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Filter by machine count…", self.menus()[0])
        dry_run = f"start {SPEC} --node n1 --dry-run --json"
        self.assertEqual(self.commands(), [dry_run, f"serve menu --selected-spec {SPEC} --node n1", dry_run])
        self.assertEqual(self.menus()[0], self.menus()[-1])
        self.assertIn("Previous result", result.stdout)

    def test_failed_recipe_or_recovery_list_never_dispatches_its_choices(self):
        from tests.test_serve_menu import UI_DOUBLE
        (self.root / "scripts/ui.sh").write_text((ROOT / "scripts/ui.sh").read_text() + UI_DOUBLE)
        self.blocked("model_files_not_ready")
        failure = self.fail_plan_read()
        for read in ("list", "choices"):
            for code in (2, 130):
                with self.subTest(read=read, code=code):
                    self.answers = self.root / f"{read}-{code}"
                    self.log.unlink(missing_ok=True)
                    self.choose_log.unlink(missing_ok=True)
                    result = self.run_menu(["enter", "Back"], PULSAR_MENU_PARENT="Home › Help and troubleshooting",
                                           FAIL_READ=read, FAIL_OUTPUT="partial", FAIL_READ_RC=str(code), **failure)
                    self.assertEqual(result.returncode, code if read == "list" or code == 130 else 0, result.stderr)
                    self.assertEqual(self.commands(), [] if read == "list" else [f"start {SPEC} --dry-run --json"])
                    self.assertFalse(any("Serve a model…" in menu for menu in self.menus()))
                    if read == "list":
                        self.assertEqual(self.menus(), [])

    def test_missing_machine_selection_or_interrupted_read_never_runs_the_dry_run(self):
        from tests.test_serve_menu import UI_DOUBLE
        (self.root / "scripts/ui.sh").write_text((ROOT / "scripts/ui.sh").read_text() + UI_DOUBLE)
        failure = self.fail_plan_read()
        for code in (0, 130):
            with self.subTest(code=code):
                self.answers = self.root / f"selected-{code}"
                result = self.run_menu(["enter", "Continue", "Back"], PULSAR_MENU_PARENT="Home › Help and troubleshooting",
                                       FAIL_READ="selected", FAIL_OUTPUT="empty", FAIL_READ_RC=str(code), **failure)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(self.commands(), [])
                if code == 0:
                    self.assertIn("Select the recipe again", self.text(result))

    def test_check_again_refuses_a_missing_recipe_or_different_default_machines(self):
        for change in ("membership", "catalog"):
            with self.subTest(change=change):
                self.answers = self.root / change
                self.log.unlink(missing_ok=True)
                self.blocked("service_exists")
                topology = json.loads(self.topology.read_text())
                nodes = topology["nodes"]
                nodes[1], nodes[2] = nodes[2], nodes[1]
                for rank, node in enumerate(nodes):
                    node["rank"] = rank
                updated = self.root / "changed"
                updated.write_text(json.dumps(topology if change == "membership" else {"entries": []}))
                path = "CLUSTER_TOPOLOGY_FILE" if change == "membership" else "CATALOG_FILE"
                (self.root / "scripts/services-menu.sh").write_text(
                    f'#!/usr/bin/env bash\ncat "$TMPDIR/changed" > "${path}"\n')
                result = self.run_menu(["Running services…", "Check again", "enter"], "--selected-spec", SPEC,
                                       PULSAR_MENU_PARENT="Home › Models")
                self.assertEqual(result.returncode, 4, result.stderr)
                self.assertIn("Select the recipe again", self.text(result))
                self.assertEqual(self.commands(), [f"start {SPEC} --dry-run --json"])

    def test_selected_diagnosis_shows_a_pasteable_command_for_a_shared_spec_prefix(self):
        with (self.root / "scripts/ui.sh").open("a") as ui:
            ui.write('\n_ui_terminal_columns() { echo "$COLUMNS"; }\n')
        self.entries(checked(home=HOME), checked(home=HOME, model_id="org/other", spec_id=SPEC[:12] + "d" * 52))
        self.blocked("port_in_use")
        result = self.run_menu(["Back"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models", COLUMNS="120")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), [f"start {SPEC} --dry-run --json"])
        self.assertIn(f"Same as: ./pulsar start {SPEC} --dry-run", self.text(result))

    def test_selected_diagnosis_runs_one_dry_run_and_returns_to_the_recipe(self):
        self.blocked("port_in_use")
        result = self.run_menu(["enter"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models › org/model")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [["Diagnose startup problems", "Detailed inventory…",
                                         "Serve a model…", "Check again", "Back"]])
        self.assertEqual(self.commands(), [f"start {SPEC} --dry-run --json"])

    def test_serve_from_a_selected_diagnosis_retains_the_full_spec(self):
        self.blocked("port_in_use")
        result = self.run_menu(["Serve a model…", "Back"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), [f"start {SPEC} --dry-run --json", f"serve menu --selected-spec {SPEC}"])

    def test_failed_diagnostics_keep_the_previous_result_and_return_to_the_selected_recipe(self):
        self.fixture("start-plan", rc=3)
        self.fixture("other", rc=1)
        result = self.run_menu(["Run diagnostics", "Back"], "--selected-spec", SPEC,
                               PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Previous result. Choose Check again", self.text(result))
        self.assertEqual(self.menus()[1], self.menus()[0])
        self.assertEqual(self.commands(), [f"start {SPEC} --dry-run --json", "doctor"])

    def test_interrupted_diagnostics_leave_the_selected_recipe(self):
        self.fixture("start-plan", rc=3)
        self.fixture("other", rc=130)
        result = self.run_menu(["Run diagnostics"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(len(self.menus()), 1)
        self.assertEqual(self.commands(), [f"start {SPEC} --dry-run --json", "doctor"])

    def test_nested_service_and_cluster_visits_invalidate_the_catalog_capture(self):
        for code, label, command in (("service_exists", "Running services…", "services menu "),
                                     ("node_unreachable", "Check cluster health", "cluster check ")):
            with self.subTest(label=label):
                self.answers = self.root / code
                self.blocked(code)
                result = self.run_menu([label, "Back"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
                self.assertEqual(result.returncode, 4, result.stderr)
                self.assertEqual(self.commands()[-2:], [f"start {SPEC} --dry-run --json", command])

    def test_home_opens_the_check_or_machine_menu_for_the_blocker_without_running_its_fix(self):
        setup = self.root / "scripts/topology.sh"
        setup.write_text('#!/usr/bin/env bash\necho "manage $_PULSAR_MANAGE_MACHINES $*" >> "$PULSAR_LOG"\n')
        setup.chmod(0o755)
        dry_run = f"start {SPEC} --dry-run --json"
        for i, (code, label, command, expected) in enumerate((
                ("topology_incomplete", "Manage machines…", "manage 1 menu", 4),
                ("node_unreachable", "Check SSH identities", "ssh-trust check", 0),
                ("node_unreachable", "Record SSH identities…", "ssh-trust enroll", 4),
                ("node_unreachable", "Check machines and network", "topology check", 0),
                ("fabric_incomplete", "Check machines and network", "topology check", 0),
                ("port_check_failed", "Check machines and network", "topology check", 0),
                ("docker_unavailable", "Run diagnostics", "doctor", 0))):
            with self.subTest(code=code, choice=label):
                self.answers = self.root / f"answers-{i}"
                self.blocked(code, fix="./pulsar ssh-trust enroll --yes")
                result = self.run_menu([label, "Check again", "enter"], "--selected-spec", SPEC,
                                       PULSAR_MENU_PARENT="Home › Models")
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertIn("Previous result", self.text(result))
                self.assertNotIn("--yes", result.stdout)
                self.assertEqual(self.commands()[-3:], [dry_run, command, dry_run])

    def test_file_and_image_blockers_share_one_preparation_review_with_back_selected(self):
        self.blocked("model_files_not_ready", "image_missing")
        result = self.run_menu(["enter"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [["Diagnose startup problems", "Prepare without starting…",
                                         "Serve a model…", "Check again", "Back"]])
        self.assertIn("prepare the missing serving copies", self.text(result))
        self.assertIn("before staging the serving image", self.text(result))
        self.assertEqual(self.commands(), [f"start {SPEC} --dry-run --json"])

    def test_missing_originals_recommend_file_sources_without_assuming_a_backup(self):
        doc = start_blocked("model_files_not_ready")
        for row in (checked(home=None), checked(snapshots={"target": {"home": HOME}, "draft": {"home": None}})):
            report = start_reasons.screen(doc, 1, "Checks", home=True, from_plan=True, recipe=row)
            self.assertIn("a verified backup to restore or a download", " ".join(report.split()))
            self.assertIn("without a Stop or Start", " ".join(report.split()))
            self.assertEqual(start_reasons.choices(doc, 1, home=True, from_plan=True),
                             [("prepare", "Prepare without starting…"), ("review", "Review serving plan…"),
                              ("again", "Check again"), ("back", "Back")])

    def test_home_offers_ssh_checks_once_and_defaults_to_back(self):
        self.blocked("node_unreachable", "fabric_incomplete", "node_unreachable")
        result = self.run_menu(["enter"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Check SSH identities", self.text(result))
        self.assertEqual(self.menus(), [["Diagnose startup problems", "Check SSH identities",
                                         "Check machines and network", "Record SSH identities…",
                                         "Check cluster health", "Check again", "Back"]])
        self.assertEqual(self.commands(), [f"start {SPEC} --dry-run --json"])

    def test_recommendation_names_the_return_to_an_open_plan(self):
        for rc, doc in ((0, envelope(passing_checks())), (1, start_blocked("port_in_use"))):
            with self.subTest(rc=rc):
                report = start_reasons.screen(doc, rc, "Checks", home=True, from_plan=True)
                self.assertIn("Review serving plan…", report)
                self.assertNotIn("Serve a model…", report)
                expected = [("inventory", "Detailed inventory…")] if rc else []
                self.assertEqual(start_reasons.choices(doc, rc, home=True, from_plan=True),
                                 expected + [("review", "Review serving plan…"), ("again", "Check again"),
                                             ("back", "Back")])

    def test_failed_start_passes_only_observed_containers_to_logs_and_drops_them_after_a_recheck(self):
        from scripts.container_runtime import service_identifier
        topology = json.loads(self.topology.read_text())
        ids = [node["node_id"] for node in topology["nodes"]]
        hosts = [node["hostname"] for node in topology["nodes"]]
        membership = {"id": topology["topology_id"], "members": list(zip(ids, hosts))}
        plan = self.root / "plan.json"
        plan.write_text(json.dumps(dict(spec_id=SPEC, review=True, membership=membership, serving=ids, hosts=hosts)))
        report = self.root / "attempt.json"
        document = start_blocked("container_exited")
        document["error"]["details"][0]["stage"] = "launch"
        containers = ["2" * 64, "3" * 64]
        document["logs"] = dict(spec=SPEC, ids=containers, service=service_identifier(SPEC, membership["id"], ids))
        report.write_text(json.dumps(document))
        pulsar = self.root / "pulsar"
        pulsar.write_text(pulsar.read_text().replace(
            "key=logs ;;", 'key=logs; echo "$_PULSAR_LOG_CONTAINERS" > "$TMPDIR/log-ids" ;;'))
        self.blocked("port_in_use")
        result = self.run_menu(["View logs", "Check again", "enter"], "--selected-spec", SPEC, "--from-attempt",
                               str(plan), "", str(report), "1", PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertEqual((self.root / "log-ids").read_text().strip(), ",".join(containers))
        self.assertNotIn("View logs", self.menus()[-1])
        self.assertEqual(self.commands(), [f"logs {SPEC}", f"start {SPEC} --dry-run --json"])

    def test_conflicting_services_are_inspected_by_full_spec_and_never_replaced(self):
        dry_run = f"start {SPEC} --dry-run --json"
        for code in ("service_exists", "service_recorded_elsewhere", "start_in_progress"):
            with self.subTest(blocker=code):
                self.answers = self.root / code
                self.blocked(code, fix="./pulsar start --replace")
                result = self.run_menu(["Inspect this service", "Check again", "enter"], "--selected-spec", SPEC,
                                       PULSAR_MENU_PARENT="Home › Models")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("--replace", self.text(result))
                self.assertEqual(self.menus()[-1][1:], ["Inspect this service", "Running services…",
                                                        "Detailed inventory…", "Check again", "Back"])
                self.assertEqual(self.commands()[-3:], [dry_run, f"status {SPEC}", dry_run])

    def test_port_conflict_offers_inventory_without_assuming_which_service_to_stop(self):
        self.blocked("port_in_use")
        result = self.run_menu(["Detailed inventory…", "Back"], "--selected-spec", SPEC,
                               PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn("Previous result", self.text(result))
        self.assertEqual(self.commands(), [f"start {SPEC} --dry-run --json", "inventory menu"])

    def test_each_blocker_is_said_with_its_fix_as_an_intent(self):
        self.blocked("model_files_not_ready", fix="./pulsar start abababababab --replace --pull-image")
        result = self.run_menu(["0", "Serve a model…", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[0][0], TITLE)
        self.assertEqual(self.menus()[1], [TITLE, "Serve a model…", "Check again", "Back"])
        text = self.text(result)
        self.assertIn("Why will org/model not start? Start's checks, run just now without starting: ✓ recipe ✓ nodes "
                      "✗ model files: model files are not prepared on every serving rank – serving image: not run: an "
                      "earlier blocker ended the checks", text)
        self.assertIn("Blocked: The model files are not on every serving node yet. Fix: Serve a model… plans the "
                      "files, the copies and the serving image it needs", text)
        self.assertIn("Same as: ./pulsar start abababababab --dry-run", text)
        # The record's own fix names flags only an explicit choice may add: it is never shown.
        self.assertNotIn("--replace", result.stdout)
        self.assertNotIn("--pull-image", result.stdout)
        self.assertEqual(self.commands(), [f"start {SPEC} --dry-run --json", "serve menu "])
        self.assert_plain_choices()

    def test_enter_on_a_diagnosis_returns_without_another_command(self):
        self.blocked("node_unreachable", "image_missing")
        result = self.run_menu(["0", "enter", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[1], [TITLE, "Check the cluster now", "Serve a model…", "Check again", "Back"])
        self.assertEqual(self.commands(), [f"start {SPEC} --dry-run --json"])

    def test_blockers_with_different_fixes_offer_each_once_in_starts_order(self):
        self.blocked("node_unreachable", "port_in_use", "image_missing", "memory_insufficient")
        result = self.run_menu(["0", "Check the cluster now", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[1], [TITLE, "Check the cluster now", "Serve a model…", "Running services…",
                                           "Check again", "Back"])
        self.assertEqual(self.commands()[-1], "cluster check ")
        self.assert_plain_choices()

    def test_nothing_blocking_is_said_and_serve_is_offered(self):
        record = passing_checks()
        next(item for item in record["checks"] if item["id"] == "memory").update(
            outcome="info", message="below the recommended headroom; accepted for the dry run")
        self.fixture("start-plan", envelope(record))
        result = self.run_menu(["0", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        text = self.text(result)
        self.assertIn("• free memory: below the recommended headroom; accepted for the dry run", text)
        self.assertIn("✓ Nothing blocks it: every check passed. Serve a model… starts it, after its plan.", text)
        self.assertEqual(self.menus()[1], [TITLE, "Serve a model…", "Check again", "Back"])

    def test_one_machine_checks_cannot_pass_for_the_selected_three_machine_recipe(self):
        self.fixture("start-plan", envelope({**passing_checks(1), "service_id": passing_checks()["service_id"]}))
        result = self.run_menu(["enter"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Nothing blocks it", self.text(result))
        self.assertIn("Run diagnostics", self.menus()[-1])
        self.assertNotIn("Serve a model…", self.menus()[-1])

    def test_selected_diagnosis_preserves_the_preview_only_reason(self):
        self.fixture("start-plan", envelope(dict(passing_checks(), preview_only=True)))
        result = self.run_menu(["enter"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("preview only", self.text(result))
        self.assertNotIn("Serve a model…", self.menus()[-1])

    def test_another_placement_cannot_supply_a_successful_diagnosis(self):
        self.fixture("start-plan", envelope({**passing_checks(), "service_id": "a" * 64}))
        result = self.run_menu(["enter"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("selected recipe and machines were not confirmed", self.text(result))
        self.assertNotIn("Nothing blocks it", self.text(result))
        self.assertEqual(self.menus()[-1][1:], ["Repeat startup checks with full diagnostics",
                                                "Run diagnostics", "Check again", "Back"])

    def test_full_diagnostics_never_retries_start_and_preserves_the_selected_machine(self):
        self.entries(checked(geometry={"nodes": 1, "tp": 1, "pp": 1}, home=HOME, local_state="ready"))
        for i, code in enumerate(("unknown", "memory_check_failed", "model_files_check_failed",
                                  "image_check_failed", "preflight_failed")):
            with self.subTest(code=code):
                self.answers = self.root / f"verbose-{i}"
                self.blocked(code, fix="./pulsar start --replace --accept-memory-warn --pull-image")
                self.fixture("start", rc=1)
                result = self.run_menu(["1", "Repeat startup checks with full diagnostics", "enter"],
                                       "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
                self.assertEqual(result.returncode, 4, result.stderr)
                self.assertIn("Previous result", self.text(result))
                self.assertNotIn("--replace", self.text(result))
                self.assertEqual(self.commands()[-2:], [f"start {SPEC} --node n1 --dry-run --json",
                                                        f"start {SPEC} --node n1 --dry-run --verbose"])

    def test_full_diagnostics_preserves_the_status_of_the_previous_check(self):
        for code in (1, 2, 3):
            with self.subTest(code=code):
                self.answers = self.root / f"refused-{code}"
                self.fixture("start-plan", envelope(passing_checks()), rc=code)
                result = self.run_menu(["Repeat startup checks with full diagnostics", "Back"],
                                       "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
                self.assertEqual(result.returncode, 4, result.stderr)
                self.assertIn("Previous result", self.text(result))
                self.assertNotIn("Nothing blocks it", self.text(result))
                self.assertEqual(self.menus()[-1], self.menus()[-2])
                self.assertIn("Run diagnostics", self.menus()[-1])
                self.assertNotIn("Serve a model…", self.menus()[-1])
                self.assertEqual(self.commands()[-2:], [f"start {SPEC} --dry-run --json",
                                                        f"start {SPEC} --dry-run --verbose"])

    def test_full_diagnostics_revalidates_membership_before_running(self):
        self.blocked("unknown")
        pulsar = self.root / "pulsar"
        pulsar.write_text(pulsar.read_text().replace(
            "key=start-plan ;;", 'key=start-plan; echo "{}" > "$CLUSTER_TOPOLOGY_FILE" ;;'))
        result = self.run_menu(["Repeat startup checks with full diagnostics", "enter"], "--selected-spec", SPEC,
                               PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn("Select the recipe again", self.text(result))
        self.assertEqual(self.commands(), [f"start {SPEC} --dry-run --json"])

    def test_checks_that_could_not_run_offer_diagnostics_and_check_again_runs_them_once_more(self):
        self.fixture("start-plan", rc=3)
        result = self.run_menu(["0", "Check again", "Run diagnostics", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("✗ Start's checks could not run:", result.stdout)
        self.assertEqual(self.menus()[1], [TITLE, "Run diagnostics", "Check again", "Back"])
        self.assertEqual(self.commands(), [f"start {SPEC} --dry-run --json", f"start {SPEC} --dry-run --json",
                                           "doctor"])

    def test_a_screen_that_does_not_fit_the_rows_opens_in_the_pager(self):
        many = [check(name, "pass") for name in ("recipe", "topology", "fabric", "image", "service")]
        self.blocked("node_unreachable", "port_in_use", "image_missing", "memory_insufficient", "preflight_failed",
                     checks=many + [check("model-files", "fail", "x"), check("memory", "fail", "y"),
                                    check("port", "fail", "z")])
        pages = self.root / "pages.log"
        for rows, paged in (("60", False), ("24", True)):
            with self.subTest(rows=rows):
                for path in (pages, self.choose_log, self.answers.with_suffix(".n")):
                    path.unlink(missing_ok=True)
                result = self.run_menu(["0", "Back", "Back"], ROWS=rows, PAGE_LOG=str(pages))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(pages.exists(), paged)
                self.assertEqual(result.stdout.count("Start's checks, run just now"), 1)

    def test_a_one_node_recipe_asks_which_machine(self):
        self.entries(checked(geometry={"nodes": 1, "tp": 1, "pp": 1}, home={**HOME, "node_id": "n1"},
                             local_state="ready"))
        self.blocked("model_files_not_ready")
        result = self.run_menu(["0", "0", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Which machine should serve org/model?\t1", self.default_log.read_text().splitlines())
        self.assertEqual(self.commands(), [f"start {SPEC} --node spark-1 --dry-run --json"])
        self.assertIn("Same as: ./pulsar start abababababab --node spark-1 --dry-run", self.text(result))


class SelectedRecovery(Harness):
    MENUS = ("why-not-start.sh", *Harness.MENUS)
    MENU = "why-not-start.sh"

    def test_default_machines_changed_while_opening_serve_refuse_the_plan(self):
        from tests.test_serve_menu import NOTHING_RUNNING
        self.entries(checked(home=HOME, local_state="ready"))
        self.inventory(NOTHING_RUNNING)
        self.fixture("start-plan", start_blocked("port_in_use"), rc=1)
        topology = json.loads(self.topology.read_text())
        nodes = topology["nodes"]
        nodes[1], nodes[2] = nodes[2], nodes[1]
        for rank, node in enumerate(nodes):
            node["rank"] = rank
        (self.root / "changed").write_text(json.dumps(topology))
        pulsar = self.root / "pulsar"
        pulsar.write_text(pulsar.read_text().replace(
            "key=inventory ;;", 'key=inventory; cat "$TMPDIR/changed" > "$CLUSTER_TOPOLOGY_FILE" ;;'))
        result = self.run_menu(["Serve a model…", "enter", "Back"], "--selected-spec", SPEC,
                               PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn("machines changed since diagnosis", result.stderr)
        self.assertEqual(self.menus()[1], ["Review recipe and machines", "Continue"])
        self.assertEqual(self.commands(), [f"start {SPEC} --dry-run --json", "inventory --json"])

    def test_diagnosis_and_plan_use_the_same_machine_without_a_second_question(self):
        from tests.test_serve_menu import NOTHING_RUNNING
        from tests.test_serve_plan import image_plan, prepare_plan
        self.entries(checked(geometry={"nodes": 1, "tp": 1, "pp": 1}, home=HOME, local_state="ready"))
        self.inventory(NOTHING_RUNNING)
        self.fixture("start-plan", start_blocked("model_files_not_ready"), rc=1)
        self.fixture("prepare-plan", envelope(prepare_plan(("n1", "reuse"))))
        self.fixture("image-plan", envelope(image_plan((1, "ok"))))
        result = self.run_menu(["1", "Serve a model…", "Cancel", "Back"], "--selected-spec", SPEC,
                               PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.commands()[0], f"start {SPEC} --node n1 --dry-run --json")
        self.assertIn("Machines spark-2", " ".join(result.stdout.split()))
        self.assertIn(f"start {SPEC} --node spark-2 --dry-run --json", self.commands())
        self.assertEqual(self.ran(), [])

    def test_prepare_from_diagnosis_keeps_the_pair_and_does_not_plan_a_stop_or_launch(self):
        from tests.test_serve_pair_question import HOSTS, IDS, RingHarness, recipe, ring_inventory, ring_topology
        from tests.test_serve_plan import image_plan, prepare_plan
        topology = ring_topology(self.root)
        RingHarness.use_topology(self, topology)
        self.entries(recipe())
        self.inventory(dict(ring_inventory(), topology_id=topology["topology_id"]))
        self.fixture("start-plan", start_blocked("model_files_not_ready", "image_missing"), rc=1)
        self.fixture("prepare-plan", envelope(prepare_plan((IDS[2], "reuse"), (IDS[3], "copy"))))
        self.fixture("image-plan", envelope(image_plan((2, "ok"), (3, "ok"))))
        result = self.run_menu(["3", "Prepare without starting…", "Cancel", "Check again", "Back"],
                               "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 0, result.stderr)
        dry_run = f"start {SPEC} --placement-nodes {IDS[2]},{IDS[3]} --dry-run --json"
        self.assertEqual([line for line in self.commands() if line.startswith("start ")], [dry_run, dry_run])
        for command in ("model prepare", "image stage"):
            self.assertIn(f"{command} {SPEC} --placement-nodes {HOSTS[2]},{HOSTS[3]} --plan --json", self.commands())
        plan = next(menu for menu in self.menus() if menu[0] == "Prepare without starting")
        self.assertIn("Prepare without starting", plan[1:])
        self.assertNotIn("Start model", plan)
        self.assertNotIn("Switch model", plan)
        self.assertNotIn("Start the service", result.stdout)
        self.assertEqual(self.ran(), [])

    def test_diagnosis_keeps_the_selected_neighbours_in_role_order(self):
        from tests.test_serve_pair_question import HOSTS, IDS, RingHarness, recipe, ring_inventory, ring_topology
        from tests.test_serve_plan import image_plan, prepare_plan
        topology = ring_topology(self.root)
        RingHarness.use_topology(self, topology)
        self.entries(recipe())
        self.inventory(dict(ring_inventory(), topology_id=topology["topology_id"]))
        self.fixture("start-plan", start_blocked("model_files_not_ready"), rc=1)
        self.fixture("prepare-plan", envelope(prepare_plan((IDS[2], "reuse"), (IDS[3], "copy"))))
        self.fixture("image-plan", envelope(image_plan((2, "ok"), (3, "ok"))))
        result = self.run_menu(["3", "Serve a model…", "Cancel", "Back"], "--selected-spec", SPEC,
                               PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.commands()[0], f"start {SPEC} --placement-nodes {IDS[2]},{IDS[3]} --dry-run --json")
        self.assertIn(f"Machines {HOSTS[2]} → {HOSTS[3]}", " ".join(result.stdout.split()))
        self.assertIn(f"start {SPEC} --placement-nodes {HOSTS[2]},{HOSTS[3]} --dry-run --json", self.commands())
        plan = next(menu for menu in self.menus() if menu[0] == "Serve model")
        self.assertIn("Start model", plan)
        self.assertIn("Prepare without starting", plan)
        self.assertEqual(self.ran(), [])


class Screen(unittest.TestCase):
    def test_rechecking_compares_the_selected_service_but_allows_a_new_timestamp(self):
        with tempfile.TemporaryDirectory() as directory:
            capture, result = Path(directory) / "original.json", Path(directory) / "current.json"
            valid = passing_checks()
            capture.write_text(json.dumps(envelope(valid)))
            for expected, changed in ((0, {"launched_at": "later"}), (1, {"service_id": "different"}),
                                      (1, {"selected_spec_id": "different"}), (1, {"spec_id": "different"}),
                                      (1, {"effective_spec": passing_checks(2)["effective_spec"]}),
                                      (1, {"matches_selected_spec": False}), (1, {"checks": []})):
                with self.subTest(change=changed):
                    result.write_text(json.dumps(envelope({**valid, **changed})))
                    self.assertEqual(start_reasons.main(["same", "--document", str(result), "--rc", "0",
                                                         "--capture", str(capture)]), expected)

    def test_home_describes_machines_but_keeps_names_and_reported_details(self):
        checks = [check("topology", "pass"), check("fabric", "pass"),
                  check("preflight", "fail", "node-2 reported /data/node-cache")]
        document = start_blocked("model_files_not_ready", "memory_insufficient", "docker_unavailable", checks=checks)
        document["error"]["details"][0].update(node="node-2", detail="/data/node-cache")
        text = " ".join(start_reasons.screen(document, 1, "org/node-model", home=True).split())
        self.assertIn("org/node-model", text)
        self.assertIn("✓ machines ✓ links between machines", text)
        self.assertIn("multi-machine preflight: node-2 reported /data/node-cache", text)
        self.assertIn("on node-2", text)
        self.assertEqual(text.count("/data/node-cache"), 2)
        self.assertNotIn("serving node", text)
        self.assertNotIn("node's prerequisites", text)
        self.assertIn("prerequisites on each machine", text)
        self.assertIn("choose one to stop", text)

    def test_plan_and_attempt_guidance_name_the_available_action(self):
        for document, rc in ((envelope(passing_checks()), 0), (start_blocked("image_missing"), 1)):
            with self.subTest(rc=rc):
                choices = start_reasons.choices(document, rc, from_plan=True)
                self.assertIn(("review", "Review serving plan…"), choices)
                self.assertNotIn(("serve", "Serve a model…"), choices)
                for width in (100, 80, 44, 32):
                    text = start_reasons.screen(document, rc, "Startup checks", width=width, previous=True,
                                                from_plan=True, attempt=bool(rc))
                    if width == 100:
                        self.assertIn("Review serving plan…", text)
                    self.assertIn("Review serving plan…", " ".join(text.split()))
                    self.assertNotIn("Serve a model…", " ".join(text.split()))

    def test_a_successful_report_must_have_the_expected_envelope(self):
        for extra in ({"schema_version": True}, {"schema_version": 1.0}, {"error": {"message": "failed"}}):
            with self.subTest(extra=extra):
                document = {**envelope(passing_checks()), **extra}
                self.assertNotIn("Nothing blocks it", start_reasons.screen(document, 0, "Startup checks"))
                self.assertEqual(start_reasons.choices(document, 0)[0], ("diagnostics", "Run diagnostics"))

    def test_malformed_details_leave_diagnostics_available(self):
        for details, checks in ((1, 123), ([{"blocker": []}], [{"id": {}, "outcome": "pass"}]),
                                (None, [{"id": "image", "outcome": {}}])):
            doc = {"ok": False, "error": {"details": details, "checks": checks}}
            self.assertNotIn("Nothing blocks it", start_reasons.screen(doc, 1, "Startup checks"))
            self.assertEqual(start_reasons.choices(doc, 1)[0], ("diagnostics", "Run diagnostics"))

    def test_log_shortcut_rejects_a_conflicting_service_or_confirmed_removal(self):
        service = "a" * 64
        failure = dict(blocker="health_timeout", stage="launch", service_id=service)
        self.assertTrue(start_reasons.permits_logs([failure], service))
        self.assertTrue(start_reasons.permits_logs([dict(failure, service_id=None)], service))
        self.assertFalse(start_reasons.permits_logs([dict(failure, stage="check")], service))
        for change in (dict(service_id="b" * 64), dict(cleanup="removed"), dict(blocker="service_stopped")):
            with self.subTest(change=change):
                self.assertFalse(start_reasons.permits_logs([failure, dict(failure, **change)], service))

    def test_failed_container_log_shortcut_needs_observed_containers_and_no_confirmed_removal(self):
        for code in ("container_exited", "health_timeout", "start_interrupted", "smoke_test_failed"):
            doc = start_blocked(code)
            details = doc["error"]["details"]
            details[0]["stage"] = "launch"
            self.assertEqual(start_reasons.choices(doc, 1, home=True)[0], ("inspect", "Inspect this service"))
            details[0]["cleanup"] = "unconfirmed"
            self.assertEqual(start_reasons.choices(doc, 1, home=True, logs=True)[0], ("logs", "View logs"))
            self.assertIn("Removal could not be confirmed", " ".join(
                start_reasons.screen(doc, 1, "Failed", home=True, logs=True).split()))
            details[0]["cleanup"] = "removed"
            self.assertEqual(start_reasons.choices(doc, 1, home=True, logs=True),
                             [("diagnostics", "Run diagnostics"), ("again", "Check again"), ("back", "Back")])

    def test_preview_only_settings_cannot_offer_serve_or_confirm_readiness(self):
        from scripts.start_checks import complete_dry_run
        preview = dict(passing_checks(4), preview_only=True)
        self.assertFalse(complete_dry_run(preview, expected_nodes=4))
        for home in (False, True):
            text = start_reasons.screen(envelope(preview), 0, "Startup checks", home=home)
            self.assertIn("preview only", " ".join(text.split()))
            self.assertNotIn("Nothing blocks it", text)
            self.assertNotIn("serve", dict(start_reasons.choices(envelope(preview), 0, home=home)))

    def test_only_a_complete_dry_run_can_report_all_checks_passed(self):
        for count in (1, 2):
            valid = passing_checks(count)
            self.assertIn(("serve", "Serve a model…"), start_reasons.choices(envelope(valid), 0))
            checks = valid["checks"]
            for rc, change in ((1, {}), (0, {"checks": checks[:-1]}), (0, {"checks": []}),
                               (0, {"checks": checks + [None]}), (0, {"lifecycle_action": "start"}),
                               (0, {"checks": checks + [check("recipe", "fail")]}),
                               (0, {"checks": [check("spec-review", "not_run"), *checks[1:]]})):
                with self.subTest(count=count, rc=rc, change=change):
                    document = envelope({**valid, **change})
                    self.assertNotIn("Nothing blocks it", start_reasons.screen(document, rc, "Startup checks"))
                    self.assertEqual(start_reasons.choices(document, rc),
                                     [("diagnostics", "Run diagnostics"), ("again", "Check again"), ("back", "Back")])

    def test_it_fits_80_60_and_44_columns(self):
        document = start_blocked("model_files_not_ready", "port_in_use", checks=FILES_CHECKS)
        for width in (80, 60, 44):
            with self.subTest(width=width):
                text = start_reasons.screen(document, 1, "Why will org/model not start?", width=width)
                self.assertTrue(all(len(line) <= width for line in text.splitlines()), text)

    def test_a_returned_diagnosis_is_labelled_as_a_previous_result(self):
        document = start_blocked("port_in_use", checks=FILES_CHECKS)
        text = start_reasons.screen(document, 1, "Why will org/model not start?", width=44, previous=True)
        self.assertNotIn("just now", text)
        self.assertIn("Previous result. Choose Check again", " ".join(text.split()))
        self.assertIn("port is already in use", " ".join(text.split()))
        self.assertTrue(all(len(line) <= 44 for line in text.splitlines()), text)

    def test_a_check_not_reached_is_never_shown_as_passed(self):
        lines = start_reasons.check_lines([check("image", "not_run"), check("memory", "pass"),
                                           check("memory", "fail", "spark-2 has 9 GiB free")])
        self.assertEqual(lines, [("–", "serving image: not run: an earlier blocker ended the checks"),
                                 ("✗", "free memory: spark-2 has 9 GiB free")])


if __name__ == "__main__":
    unittest.main()
