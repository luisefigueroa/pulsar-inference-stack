"""Catalog launch shortcuts reuse existing commands and explicit permissions."""
import copy
import json
import io
import unittest
from unittest.mock import patch

from model_library import catalog_menu as menu
from tests import test_catalog as catalog_tests
from tests import test_catalog_menu as menu_tests
from tests import test_start_blockers as start_tests
from scripts import start_blockers

WITHDRAWN_REVIEW = {"status": "withdrawn", "reviewer": "example-reviewer",
                    "reviewed_at": "2026-09-03T00:00:00Z",
                    "reason": "Later testing found inconsistent answers."}


class LaunchMenu(unittest.TestCase):
    def run_menu(self, *args, **kwargs):
        fixture = catalog_tests.Catalog()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        return fixture.run_menu(*args, **kwargs)

    def shortcut(self, label, *extra, cancelled=False, **kwargs):
        back = ["Back"] * (3 if cancelled else 2)
        return self.run_menu(["#0", "Launch options…", label, "fixture-host", *extra, *back], **kwargs)

    def test_readiness_uses_existing_dry_run_without_permissions(self):
        spec, result, actions, _, questions = self.shortcut("Check launch prerequisites")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["pulsar", "start", spec, "--node", "fixture-node", "--dry-run"]])
        self.assertEqual(questions, "")

    # TUI-79: one line names what Start's checks passed, failed or did not reach.
    def test_readiness_and_start_print_a_checklist(self):
        checks = {"expected": ["recipe", "topology", "image", "memory", "port", "plan"],
                  "ran": [["recipe", "pass"], ["topology", "pass"], ["image", "info"], ["memory", "fail"]]}
        # Wrapped with a hanging indent, never between a mark and its check.
        line = "  Checks: ✓ recipe  ✓ topology  • image  ✗ memory  – port (not run)\n          – plan (not run)\n"
        _, result, _, _, _ = self.shortcut("Check launch prerequisites", "Back",
                                           launch={"dry_rc": 1, "blockers": ["memory_insufficient"], "checks": checks})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(line, result.stdout)
        _, result, _, _, _ = self.run_menu(["#0", "Start", "fixture-host", "Back", "Back", "Back"], confirms=["yes"],
                                           launch={"start_rc": 1, "blockers": ["memory_insufficient"],
                                                   "checks": checks})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(line, result.stdout)
        # An accepted memory-warning retry shows its own checks after the refused attempt's.
        retried = {"expected": ["recipe", "memory", "plan"], "ran": [["recipe", "pass"], ["memory", "info"],
                                                                     ["plan", "pass"]]}
        _, result, _, _, _ = self.run_menu(["#0", "Start", "fixture-host", "Back", "Back"], confirms=["yes", "yes"],
                                           launch={"start_rc": 1, "blockers": ["memory_warning"], "checks": checks,
                                                   "accept_checks": retried})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(line, result.stdout)
        self.assertIn("  Checks: ✓ recipe  • memory  ✓ plan\n", result.stdout.split(line, 1)[1])
        # Nothing recorded, nothing printed.
        _, result, _, _, _ = self.shortcut("Check launch prerequisites")
        self.assertNotIn("Checks:", result.stdout)

    def test_image_check_uses_existing_command(self):
        spec, result, actions, _, questions = self.shortcut("Check serving image")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["pulsar", "image", "check", spec, "--node", "fixture-node"]])
        self.assertEqual(questions, "")

    def test_browse_names_the_reviewed_digest_source_and_destination_and_defaults_to_no(self):
        fixture = catalog_tests.Catalog()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        spec, result, actions, choices, questions = fixture.browse(
            ["<enter>", "Advanced operations…", "Launch options…", "Stage serving image", "fixture-host",
             "Pull from registry", "Back", "Back", "Back", "Back"], confirms=["<enter>"])
        self.assertIn("Stage serving image\nPull from registry\nCopy from this machine\nBack\n", choices)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Pull from the registry to fixture-host?", questions)
        self.assertIn("@sha256:", questions)
        self.assertEqual(actions, [["pulsar", "image", "stage", spec, "--node", "fixture-node",
                                    "--pull", "--plan", "--json"]])

    def test_browse_requires_a_complete_image_review_and_propagates_interruption(self):
        for mode in ("stamp", "review", "preview"):
            with self.subTest(mode=mode):
                fixture = catalog_tests.Catalog()
                fixture.setUp()
                self.addCleanup(fixture.doCleanups)
                fixture.UI += r'''
python3() {
  if [[ ${2:-} = scripts.image_review ]]; then
    if [[ $REVIEW_MODE = stamp ]]; then
      command python3 "$@" | head -n 1
      return
    fi
    command python3 "$@"
    return 130
  elif [[ ${2:-} = model_library.catalog_menu && ${3:-} = image-plan && $REVIEW_MODE = preview ]]; then
    command python3 "$@"
    return 130
  fi
  command python3 "$@"
}
'''
                _, result, actions, _, questions = fixture.browse(
                    ["<enter>", "Advanced operations…", "Launch options…", "Stage serving image", "fixture-host",
                     "<enter>", "Back", "Back", "Back", "Back"], confirms=["yes"],
                    env_extra=lambda spec: {"REVIEW_MODE": mode})
                self.assertEqual(result.returncode, 0 if mode == "stamp" else 130, result.stderr)
                self.assertEqual(questions, "")
                self.assertEqual(len(actions), 1)
                self.assertIn("--plan", actions[0])

    def test_same_digest_in_another_repository_cannot_be_approved(self):
        _, result, actions, _, questions = self.shortcut(
            "Stage serving image", "Pull exact digest from registry",
            launch={"image": "example.invalid/another@sha256:" + "b" * 64}, confirms=["yes"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("does not name the selected catalog spec and serving image", result.stderr)
        self.assertEqual(questions, "")
        self.assertEqual(len(actions), 1)
        self.assertIn("--plan", actions[0])

    def test_pull_stages_only_after_preview_and_confirmation(self):
        spec, result, actions, _, questions = self.shortcut(
            "Stage serving image", "Pull exact digest from registry", confirms=["yes"])
        self.assertEqual(result.returncode, 0, result.stderr)
        command = ["pulsar", "image", "stage", spec, "--node", "fixture-node", "--pull"]
        self.assertEqual(actions, [command + ["--plan", "--json"], command + ["--yes"]])
        self.assertIn("Serving image staging preview", result.stdout)
        self.assertIn("fixture-host", result.stdout)
        self.assertIn("Pull the serving image", questions)
        self.assertIn("No service starts or is replaced", questions)

    def test_copy_never_adds_registry_fallback(self):
        spec, result, actions, _, questions = self.shortcut(
            "Stage serving image", "Copy serving image from this node", confirms=["yes"],
            nodes={"controller": "this-host", "fixture-node": "fixture-host"})
        self.assertEqual(result.returncode, 0, result.stderr)
        command = ["pulsar", "image", "stage", spec, "--node", "fixture-node"]
        self.assertEqual(actions, [command + ["--plan", "--json"], command + ["--yes"]])
        self.assertIn("Copy the serving image", questions)

    def test_browse_cannot_approve_copying_a_missing_image_from_this_machine_to_itself(self):
        fixture = catalog_tests.Catalog()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        spec, result, actions, _, questions = fixture.browse(
            ["<enter>", "Advanced operations…", "Launch options…", "Stage serving image", "fixture-host",
             "Copy from this machine", "Back", "Back", "Back", "Back"], confirms=["yes"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(questions, "")
        self.assertIn("This machine lacks the pinned image", " ".join(result.stdout.split()))
        self.assertEqual(actions, [["pulsar", "image", "stage", spec, "--node", "fixture-node", "--plan", "--json"]])

    def test_browse_copy_identifies_a_remote_destination_with_a_repeated_hostname(self):
        fixture = catalog_tests.Catalog()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        spec, result, actions, _, questions = fixture.browse(
            ["<enter>", "Advanced operations…", "Launch options…", "Stage serving image", "same [remote]",
             "Copy from this machine", "Back", "Back", "Back", "Back"], confirms=["yes"],
            nodes={"controller": "same", "remote": "same"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Rank 0 same [remote]: will stage", " ".join(result.stdout.split()))
        self.assertIn("Copy from this machine to same [remote]?", questions)
        command = ["pulsar", "image", "stage", spec, "--node", "remote"]
        self.assertEqual(actions, [command + ["--plan", "--json"], command + ["--yes"]])

    def test_browse_rejects_an_image_preview_with_both_a_result_and_an_error(self):
        fixture = catalog_tests.Catalog()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        spec, result, actions, _, questions = fixture.browse(
            ["<enter>", "Advanced operations…", "Launch options…", "Stage serving image", "fixture-host",
             "Pull from registry", "Back", "Back", "Back", "Back"], confirms=["yes"],
            launch={"image_envelope": {"error": {"message": "incomplete inspection"}}})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(questions, "")
        self.assertEqual(actions, [["pulsar", "image", "stage", spec, "--node", "fixture-node",
                                    "--pull", "--plan", "--json"]])

    def test_declined_staging_does_not_apply(self):
        _, result, actions, _, _ = self.shortcut(
            "Stage serving image", "Pull exact digest from registry", confirms=["no"], cancelled=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0][-2:], ["--plan", "--json"])
        self.assertIn("Nothing was staged", result.stdout)

    def test_back_from_staging_does_not_run_a_command(self):
        _, result, actions, choices, questions = self.shortcut("Stage serving image", "Back", cancelled=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [])
        self.assertEqual(questions, "")
        self.assertEqual(choices.count("Launch options for the selected catalog spec\n"), 2)

    def test_failed_preview_does_not_offer_confirmation(self):
        _, result, actions, _, questions = self.shortcut(
            "Stage serving image", "Pull exact digest from registry", launch={"plan_rc": 3})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(actions), 1)
        self.assertEqual(questions, "")
        # Exit 3: the preview could not tell, which is not the same as a refusal.
        self.assertIn("? The Stage serving image preview could not finish", result.stdout)
        self.assertIn("nothing changed", " ".join(result.stdout.split()))

    def test_interrupted_preview_does_not_request_staging_or_claim_completion(self):
        _, result, actions, _, questions = self.shortcut(
            "Stage serving image", "Pull exact digest from registry", launch={"plan_rc": 130})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(actions), 1)
        self.assertEqual(questions, "")
        self.assertIn("Image preview interrupted; staging was not requested", result.stdout)

    def test_interrupted_staging_suggests_inspection_without_automatic_retry(self):
        _, result, actions, _, questions = self.shortcut(
            "Stage serving image", "Pull exact digest from registry", confirms=["yes"], launch={"stage_rc": 130})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(actions), 2)
        self.assertEqual(len(questions.splitlines()), 1)
        text = " ".join(result.stdout.split())
        self.assertIn("Interruption requested", text)
        self.assertIn("Next Check serving image", text)
        self.assertNotIn("Stage serving image finished", text)

    def test_already_present_image_does_not_offer_staging(self):
        _, result, actions, _, questions = self.shortcut(
            "Stage serving image", "Pull exact digest from registry", launch={"image_state": "ok"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(actions), 1)
        self.assertEqual(questions, "")
        self.assertIn("nothing to stage", result.stdout)

    def test_unobservable_image_plan_cannot_be_confirmed(self):
        _, result, actions, _, questions = self.shortcut(
            "Stage serving image", "Pull exact digest from registry", launch={"image_state": "unreachable"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(actions), 1)
        self.assertEqual(questions, "")

    def test_memory_warning_retry_is_separately_confirmed_for_the_same_spec_and_node(self):
        spec, result, actions, choices, questions = self.run_menu(
            ["#0", "Start", "fixture-host", "Back", "Back"], confirms=["yes", "yes"],
            launch={"start_rc": 1, "blockers": ["memory_warning"]})
        self.assertEqual(result.returncode, 0, result.stderr)
        command = ["pulsar", "start", spec, "--node", "fixture-node"]
        self.assertEqual(actions, [command, command + ["--accept-memory-warn"]])
        # The retry question holds the first outcome; one Continue follows the retry.
        self.assertEqual(choices.count("[continue]"), 1)
        self.assertEqual(len(questions.splitlines()), 2)
        self.assertIn("Accept the reduced free-memory headroom", questions)
        self.assertIn("all other blockers still prevent start", questions)

    def test_enter_declines_the_memory_warning_confirmation(self):
        spec, result, actions, _, questions = self.run_menu(
            ["#0", "Start", "fixture-host", "Back", "Back"], confirms=["yes", "<enter>"],
            launch={"start_rc": 1, "blockers": ["memory_warning"]})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Accept the reduced free-memory headroom", questions)
        self.assertIn("Start was not retried.", result.stdout)
        self.assertEqual(actions, [["pulsar", "start", spec, "--node", "fixture-node"]])

    def test_declined_warning_is_not_remembered_as_permission(self):
        spec, result, actions, _, _ = self.run_menu(
            ["#0", "Start", "fixture-host", "Start", "fixture-host", "Back", "Back"],
            confirms=["yes", "no", "yes", "no"], launch={"start_rc": 1, "blockers": ["memory_warning"]})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["pulsar", "start", spec, "--node", "fixture-node"]] * 2)

    def test_other_blockers_do_not_offer_memory_acceptance(self):
        _, result, actions, choices, questions = self.run_menu(
            ["#0", "Start", "fixture-host", "Back", "Back"], confirms=["yes"],
            launch={"start_rc": 1, "blockers": ["memory_warning", "image_missing"]})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(actions), 1)
        self.assertEqual(len(questions.splitlines()), 1)
        self.assertIn("Start was refused: 2 blockers. Choose a next step\nStage serving image\nBack\n", choices)

    # TUI-34: a refused or failed Start offers the menu operations for its blockers.
    def refused(self, blockers, *answers, confirms=("yes",), launch=None, **kwargs):
        return self.run_menu(["#0", "Start", "fixture-host", *answers], confirms=list(confirms),
                             launch={"start_rc": 1, "blockers": blockers, **(launch or {})}, **kwargs)

    def offered(self, choices, title):
        return choices.split(title + "\n", 1)[1].split("\n\n", 1)[0].splitlines()

    def test_enter_after_a_refusal_skips_all_remedies(self):
        spec, result, actions, choices, questions = self.refused(["image_missing"], "<enter>", "Back", "Back")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Stage serving image\nBack\n", choices)
        self.assertEqual(actions, [["pulsar", "start", spec, "--node", "fixture-node"]])
        self.assertEqual(len(questions.splitlines()), 1)

    def test_refused_start_offers_one_choice_per_operation_from_the_recorded_codes(self):
        _, result, actions, choices, _ = self.refused(
            ["memory_insufficient", "memory_insufficient", "port_in_use", "image_missing", "node_unreachable"],
            "Back", "Back", "Back")
        self.assertEqual(result.returncode, 0, result.stderr)
        # R1: a busy port or too little memory takes one service inventory first;
        # an unreadable one leaves today's choices.
        self.assertEqual(actions[1:], [["pulsar", "inventory", "--json"]])
        self.assertIn("✗ The service inventory could not be read", result.stdout)
        self.assertEqual(self.offered(choices, "Start was refused: 5 blockers. Choose a next step"),
                         ["Open Live service inventory", "Stage serving image",
                          "Check saved nodes and fabric (checks nodes now)", "Back"])
        # The choice holds the Start output; Back adds no Continue.
        self.assertNotIn("[continue]", choices)

    def test_read_only_choices_return_to_the_same_choices(self):
        _, result, actions, choices, _ = self.refused(
            ["port_in_use", "fabric_incomplete", "docker_unavailable"],
            "Open Live service inventory", "Check saved nodes and fabric (checks nodes now)", "Host diagnostics",
            "Back", "Back", "Back")
        self.assertEqual(result.returncode, 0, result.stderr)
        # The inventory is taken before the first list and again after the inventory menu.
        self.assertEqual(actions[1:], [["pulsar", "inventory", "--json"], ["pulsar", "inventory", "menu"],
                                       ["pulsar", "inventory", "--json"], ["pulsar", "topology", "check"],
                                       ["pulsar", "doctor"]])
        self.assertEqual(choices.count("Start was refused: 3 blockers"), 4)
        # After the inventory menu, Start again leads the same choices.
        self.assertEqual(self.offered(choices, "Start was refused: 3 blockers. Choose a next step")[0],
                         "Open Live service inventory")
        self.assertEqual(choices.split("Start was refused: 3 blockers. Choose a next step\n")[2].splitlines()[:2],
                         ["Start again", "Open Live service inventory"])
        self.assertIn("[page] Checking saved nodes and fabric…", choices)

    def test_existing_service_offers_live_status_and_a_separately_confirmed_stop(self):
        spec, result, actions, choices, questions = self.refused(
            ["service_exists"], "Stop", "fixture-host", "Back", "Back", "Back", confirms=["yes", "yes"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.offered(choices, "Start was refused: 1 blocker. Choose a next step"),
                         ["Live status", "Stop", "Back"])
        # Stop refreshes the service inventory before its question (TUI-43);
        # service_exists alone takes no inventory of its own.
        self.assertEqual(actions[1:], [["pulsar", "inventory", "--json"], ["down.sh", spec, "--node", "fixture-node"]])
        self.assertEqual(len(questions.splitlines()), 2)
        # R1: after the Stop the choices return with Start again first; they
        # stand in for the Continue hold.
        self.assertEqual(choices.split("Start was refused: 1 blocker. Choose a next step\n")[2].split("\n\n")[0]
                         .splitlines(), ["Start again", "Live status", "Stop", "Back"])
        self.assertEqual(choices.count("[continue]"), 0)

    def test_declined_stop_returns_to_the_choices_and_changes_nothing(self):
        _, result, actions, choices, _ = self.refused(
            ["service_exists"], "Stop", "fixture-host", "Back", "Back", "Back", confirms=["yes", "no"])
        self.assertEqual(result.returncode, 0, result.stderr)
        # Only Start and the read-only inventory refresh ran; nothing was stopped.
        self.assertEqual([action[:2] for action in actions], [["pulsar", "start"], ["pulsar", "inventory"]])
        self.assertEqual(choices.count("Start was refused: 1 blocker"), 2)

    def test_launch_failure_is_named_and_offers_status_logs_and_stop(self):
        _, result, _, choices, _ = self.refused(
            [{"blocker": "health_timeout", "stage": "launch"}], "Back", "Back", "Back")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.offered(choices, "Start failed after launch: 1 blocker. Choose a next step"),
                         ["Live status", "Service logs", "Stop", "Back"])

    # TUI-41: Service logs reads what the failed start left, then returns to the choices.
    def test_service_logs_after_a_failed_start_reads_the_containers(self):
        spec, result, actions, choices, _ = self.refused(
            [{"blocker": "container_exited", "stage": "launch"}], "Service logs", "Back", "Back", "Back")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions[1:], [["pulsar", "logs", spec]])
        self.assertRegex(choices, rf"\[page\] Reading service logs… \| \S+/pulsar logs {spec}\n")
        self.assertEqual(choices.count("Start failed after launch: 1 blocker. Choose a next step"), 2)
        # A read that finds nothing (exit 1) or not everything (exit 3) also
        # returns to the choices, so Live status and Stop stay available.
        for rc in (1, 3):
            with self.subTest(rc=rc):
                self.setUp()
                _, result, actions, choices, _ = self.refused(
                    [{"blocker": "container_exited", "stage": "launch"}], "Service logs", "Back", "Back", "Back",
                    action_rc=rc)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(choices.count("Start failed after launch: 1 blocker. Choose a next step"), 2)
                self.assertNotIn("[continue]", choices)

    def test_missing_files_offer_the_operation_saved_records_point_to(self):
        _, _, _, choices, _ = self.refused(["model_files_not_ready"], "Back", "Back", "Back")
        self.assertEqual(self.offered(choices, "Start was refused: 1 blocker. Choose a next step"),
                         ["Download", "Back"])
        _, _, _, choices, _ = self.refused(["model_files_not_ready"], "Back", "Back", "Back", with_home=True)
        self.assertEqual(self.offered(choices, "Start was refused: 1 blocker. Choose a next step"),
                         ["Prepare", "Back"])

    def test_incomplete_membership_opens_the_topology_menu(self):
        _, result, actions, choices, _ = self.refused(
            ["topology_incomplete", "node_unreachable"], "Open Cluster topology (membership)", "Back", "Back", "Back")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.offered(choices, "Start was refused: 2 blockers. Choose a next step"),
                         ["Open Cluster topology (membership)", "Check saved nodes and fabric (checks nodes now)",
                          "Back"])
        self.assertEqual(actions[1:], [["pulsar", "topology", "menu"]])

    def test_a_launch_records_cleanup_decides_whether_stop_is_offered(self):
        _, _, _, choices, _ = self.refused(
            [{"blocker": "health_timeout", "stage": "launch", "cleanup": "removed"}], "Back", "Back")
        # Every rank's container was seen removed: nothing to stop, so no choice.
        self.assertNotIn("Choose a next step", choices)
        _, _, _, choices, _ = self.refused(
            [{"blocker": "container_start_failed", "stage": "launch", "cleanup": "unconfirmed"}],
            "Back", "Back", "Back")
        self.assertEqual(self.offered(choices, "Start failed after launch: 1 blocker. Choose a next step"),
                         ["Host diagnostics", "Live status", "Stop", "Back"])
        # A removal that could not be confirmed may have left containers to read.
        _, _, _, choices, _ = self.refused(
            [{"blocker": "health_timeout", "stage": "launch", "cleanup": "unconfirmed"}], "Back", "Back", "Back")
        self.assertEqual(self.offered(choices, "Start failed after launch: 1 blocker. Choose a next step"),
                         ["Live status", "Service logs", "Stop", "Back"])

    def test_failed_check_reruns_the_dry_run_with_full_diagnostics(self):
        spec, result, actions, choices, _ = self.refused(
            ["memory_check_failed"], "Rerun the checks with full diagnostics", "Back", "Back", "Back",
            launch={"dry_rc": 3})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions[1], ["pulsar", "start", spec, "--node", "fixture-node", "--dry-run", "--verbose"])
        # The rerun recorded the same blocker, so the choices follow its dry run.
        self.assertIn("Not ready to start: 1 blocker. Choose a next step", choices)

    def test_choices_never_grant_replacement_or_registry_pulls(self):
        _, _, actions, _, _ = self.refused(
            ["service_exists", "image_missing"], "Stage serving image", "fixture-host",
            "Pull exact digest from registry", "Back", "Back", confirms=["yes", "yes"])
        flat = [arg for action in actions for arg in action]
        self.assertNotIn("--replace", flat)
        self.assertNotIn("--pull-image", flat)
        self.assertIn(["--plan", "--json"], [action[-2:] for action in actions])

    def test_ctrl_c_at_the_choices_leaves_the_menu(self):
        _, result, actions, _, _ = self.refused(["port_in_use"], "<ctrl-c>")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual([action[:2] for action in actions], [["pulsar", "start"], ["pulsar", "inventory"]])

    # R1: a refused Start names the service in the way, offers its Stop, then Start again.
    PORT_BUSY = [{"blocker": "port_in_use", "detail": "port 8000"}]
    REFUSED_LIST = "Start was refused: 1 blocker. Choose a next step"

    def other_spec(self):
        """Another catalog spec of the same model, and the list position of the fixture spec beside it."""
        from release_spec.tests.test_serving_guard import FIXTURES, guarded
        refused = json.loads((FIXTURES / "spec.json").read_text())
        other = guarded(json.loads((FIXTURES / "spec.json").read_text()))
        return other, f"#{sorted([refused['spec_id'], other['spec_id']]).index(refused['spec_id'])}"

    def in_the_way(self, answers, *, confirms, conf, served=None, launch=None, additional_specs=(), **kwargs):
        """A refused Start (then one that succeeds) with another service on the fixture node."""
        Catalog = catalog_tests.Catalog
        return self.run_menu(answers, confirms=confirms, additional_specs=additional_specs,
                             launch={"start_rc_sequence": [1, 0], "blockers": self.PORT_BUSY, **(launch or {})},
                             inventory=Catalog.blocking_inventory(conf, served=served),
                             env_extra=lambda _: {"INVENTORY_FIXTURE_AFTER_STOP": Catalog.blocking_inventory(),
                                                  "FIXTURE_COLUMNS": "80"}, **kwargs)

    def lists(self, choices, title):
        return [block.split("\n\n", 1)[0].splitlines() for block in choices.split(title + "\n")[1:]]

    def test_refused_start_stops_the_service_in_the_way_then_starts_again(self):
        extra, position = self.other_spec()
        other = extra["spec_id"]
        stop = "Stop example/model on fixture-host (port 8000 · 89 GiB)"
        spec, result, actions, choices, questions = self.in_the_way(
            [position, "Start", "fixture-host", stop, "Start again", "Back", "Back"], confirms=["yes", "yes", "yes"],
            conf=other, additional_specs=(extra,))
        self.assertEqual(result.returncode, 0, result.stderr)
        start = ["pulsar", "start", spec, "--node", "fixture-node"]
        inventory = ["pulsar", "inventory", "--json"]
        # The capture, the refresh every Stop takes before its question, then the re-capture after it.
        self.assertEqual(actions, [start, inventory, inventory, ["down.sh", other], inventory, start])
        self.assertEqual(self.lists(choices, self.REFUSED_LIST),
                         [[stop, "Open Live service inventory", "Back"],
                          ["Start again", "Open Live service inventory", "Back"]])
        asked = questions.splitlines()
        self.assertEqual(len(asked), 3)
        self.assertTrue(asked[0].startswith("Start example/model on fixture-node"), asked[0])
        self.assertIn(f"Stop and remove the service containers of example/model [{other[:12]}] on fixture-host?",
                      asked[1])
        self.assertEqual(asked[2], asked[0])
        # Stop and Start each held their outcome until the next choice; one Continue at the end.
        self.assertEqual(choices.count("[continue]"), 1)
        self.assertNotIn("--replace", [arg for action in actions for arg in action])
        # The machine question is asked once.
        self.assertEqual(choices.count("Which machine should serve the model?"), 1)

    def test_a_service_outside_the_catalog_is_named_by_its_served_name(self):
        conf = "c" * 64
        stop = "Stop experiment-model on fixture-host (port 8000 · 89 GiB)"
        _, result, actions, choices, questions = self.in_the_way(
            ["#0", "Start", "fixture-host", stop, "Start again", "Back", "Back"], confirms=["yes", "yes", "yes"],
            conf=conf, served="experiment-model")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(["down.sh", conf], actions)
        self.assertEqual(self.lists(choices, self.REFUSED_LIST)[0], [stop, "Open Live service inventory", "Back"])
        asked = questions.splitlines()[1]
        self.assertIn(f"experiment-model [{conf[:12]}] on fixture-host?", asked)
        self.assertTrue(asked.endswith(menu.OUTSIDE_CATALOG), asked)

    def test_enter_after_a_fix_does_not_request_another_start(self):
        stop = "Stop experiment-model on fixture-host (port 8000 · 89 GiB)"
        _, result, actions, choices, questions = self.in_the_way(
            ["#0", "Start", "fixture-host", stop, "<enter>", "Back", "Back"],
            confirms=["yes", "yes"], conf="c" * 64, served="experiment-model")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.lists(choices, self.REFUSED_LIST)[1][0], "Start again")
        self.assertEqual([action[:2] for action in actions].count(["pulsar", "start"]), 1)
        self.assertEqual(len(questions.splitlines()), 2)

    def test_declining_start_again_changes_nothing_more(self):
        conf = "c" * 64
        stop = "Stop experiment-model on fixture-host (port 8000 · 89 GiB)"
        spec, result, actions, choices, questions = self.in_the_way(
            ["#0", "Start", "fixture-host", stop, "Start again", "Back", "Back"], confirms=["yes", "yes", "no"],
            conf=conf, served="experiment-model")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([action[:2] for action in actions].count(["pulsar", "start"]), 1)
        self.assertEqual(actions[-1], ["pulsar", "inventory", "--json"])
        self.assertEqual(len(questions.splitlines()), 3)
        self.assertIn("Nothing changed.", result.stdout)
        # Back at the recipe, with nothing left to hold.
        self.assertEqual(choices.count("[continue]"), 0)
        self.assertEqual(choices.count("Choose one operation"), 2)

    def test_check_launch_prerequisites_offers_start_now_with_start_s_own_question(self):
        conf = "c" * 64
        stop = "Stop experiment-model on fixture-host (port 8000 · 89 GiB)"
        spec, result, actions, choices, questions = self.in_the_way(
            ["#0", "Launch options…", "Check launch prerequisites", "fixture-host", stop, "Start now", "Back", "Back"],
            confirms=["yes", "yes"], conf=conf, served="experiment-model",
            launch={"dry_rc": 1, "start_rc_sequence": [0]})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions[0], ["pulsar", "start", spec, "--node", "fixture-node", "--dry-run"])
        self.assertEqual(actions[-1], ["pulsar", "start", spec, "--node", "fixture-node"])
        self.assertEqual(self.lists(choices, "Not ready to start: 1 blocker. Choose a next step")[1][0], "Start now")
        self.assertTrue(questions.splitlines()[-1].startswith("Start example/model on fixture-node"))
        self.assertEqual(choices.count("[continue]"), 1)

    def test_only_other_services_on_the_serving_node_are_offered(self):
        Catalog = catalog_tests.Catalog
        for name, inventory in (("refused spec itself", Catalog.live_inventory(node_id="fixture-node")),
                                ("another node", Catalog.blocking_inventory("c" * 64, node_id="node-elsewhere"))):
            with self.subTest(name):
                self.setUp()
                _, result, actions, choices, _ = self.refused(self.PORT_BUSY, "Back", "Back", "Back",
                                                              inventory=inventory)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.lists(choices, self.REFUSED_LIST), [["Open Live service inventory", "Back"]])

    def test_what_the_menu_cannot_stop_is_named_above_the_choices(self):
        document = json.loads(catalog_tests.Catalog.blocking_inventory())
        document["unmanaged_gpu_processes"] = [{"node": "worker", "pid": pid, "process_name": "/usr/bin/python3",
                                                "used_memory_mib": 12288} for pid in (4242, 4343)]
        _, result, _, choices, _ = self.refused([{"blocker": "memory_insufficient"}], "Back", "Back", "Back",
                                                inventory=json.dumps(document))
        self.assertEqual(result.returncode, 0, result.stderr)
        # The notes form one block after one blank line, each wrapped to the terminal.
        block = result.stdout.split("\n\nOn fixture-host: ", 1)[1].split("\n\n", 1)[0]
        self.assertEqual(" ".join(("On fixture-host: " + block).split()),
                         "On fixture-host: GPU process python3 (PID 4242) · 12 GiB · not started by Pulsar · "
                         "read-only On fixture-host: GPU process python3 (PID 4343) · 12 GiB · not started by "
                         "Pulsar · read-only")
        self.assertEqual(self.lists(choices, self.REFUSED_LIST), [["Open Live service inventory", "Back"]])

    def test_ctrl_c_while_checking_running_services_leaves_the_menu(self):
        _, result, actions, choices, _ = self.refused(self.PORT_BUSY, inventory_rc=130)
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual([action[:2] for action in actions], [["pulsar", "start"], ["pulsar", "inventory"]])
        self.assertNotIn(self.REFUSED_LIST, choices)

    def test_a_refusal_without_records_offers_nothing_new(self):
        _, result, _, choices, _ = self.refused([], "Back", "Back")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Choose a next step", choices)
        self.assertEqual(choices.count("[continue]"), 1)

    def test_refused_dry_run_offers_the_same_choices(self):
        _, result, _, choices, _ = self.shortcut(
            "Check launch prerequisites", "Back", launch={"dry_rc": 1, "blockers": ["image_missing"]})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.offered(choices, "Not ready to start: 1 blocker. Choose a next step"),
                         ["Stage serving image", "Back"])

    def test_interrupted_start_does_not_offer_a_retry(self):
        _, result, actions, choices, questions = self.run_menu(
            ["#0", "Start", "fixture-host", "Back", "Back"], confirms=["yes"],
            launch={"start_rc": 130, "blockers": ["memory_warning"]})
        self.assertEqual(len(actions), 1)
        self.assertEqual(len(questions.splitlines()), 1)
        self.assertIn("Live status (suggested)", choices.rsplit("Choose one operation\n", 1)[1])
        self.assertIn("not confirmed cleanup or partial effects", " ".join(result.stdout.split()))

    def test_ctrl_c_at_warning_confirmation_exits_without_retry(self):
        _, result, actions, _, _ = self.run_menu(
            ["#0", "Start", "fixture-host"], confirms=["yes", "<ctrl-c>"],
            launch={"start_rc": 1, "blockers": ["memory_warning"]})
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(len(actions), 1)

    def test_successful_start_does_not_offer_a_retry(self):
        _, result, actions, _, questions = self.run_menu(
            ["#0", "Start", "fixture-host", "Back", "Back"], confirms=["yes"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(actions), 1)
        self.assertEqual(len(questions.splitlines()), 1)

    def test_withdrawn_start_remains_available_with_one_informed_confirmation(self):
        spec, result, actions, _, questions = self.run_menu(
            ["#0", "Start", "fixture-host", "Back", "Back"], confirms=["yes"], review=WITHDRAWN_REVIEW)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [["pulsar", "start", spec, "--node", "fixture-node"]])
        self.assertEqual(len(questions.splitlines()), 1)
        self.assertIn("Withdrawn spec.", questions)
        for expected in (WITHDRAWN_REVIEW["reason"], WITHDRAWN_REVIEW["reviewed_at"]):
            self.assertIn(expected, " ".join(result.stdout.split()))
            self.assertIn(expected, " ".join(result.stderr.split()))

    def test_withdrawal_notice_is_repeated_before_the_existing_memory_confirmation(self):
        _, result, actions, _, questions = self.run_menu(
            ["#0", "Start", "fixture-host", "Back", "Back"], confirms=["yes", "yes"],
            review=WITHDRAWN_REVIEW, launch={"start_rc": 1, "blockers": ["memory_warning"]})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(actions), 2)
        self.assertEqual(len(questions.splitlines()), 2)
        self.assertEqual(questions.count("Withdrawn spec."), 2)
        self.assertEqual(result.stderr.count("Maintainer warning: withdrawn"), 2)

    def test_withdrawn_start_can_be_declined_without_an_action(self):
        _, result, actions, _, questions = self.run_menu(
            ["#0", "Start", "fixture-host", "Back", "Back"], confirms=["no"], review=WITHDRAWN_REVIEW)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(actions, [])
        self.assertEqual(len(questions.splitlines()), 1)
        self.assertIn(WITHDRAWN_REVIEW["reason"], " ".join(result.stderr.split()))


class LaunchPresentation(unittest.TestCase):
    def test_warning_acknowledgement_preserves_the_existing_backend_gates(self):
        for memory, expected in ((1, ["memory_insufficient", "port_in_use"]), (2, ["port_in_use"])):
            with self.subTest(memory=memory):
                fixture = start_tests.StartScenarios()
                fixture.setUp()
                self.addCleanup(fixture.doCleanups)
                result, codes = fixture.start("--accept-memory-warn", image="ok", memory=memory, busy_port=8000)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(codes, expected)
                self.assertFalse(fixture.ran("launched"))

    def test_warning_offer_uses_only_existing_check_blockers(self):
        warning = {"stage": "check", "blocker": "memory_warning"}
        self.assertTrue(menu.memory_warning_only([warning]))
        self.assertTrue(menu.memory_warning_only([warning, warning]))
        for records in ([], [None], [{**warning, "stage": "launch"}],
                        [warning, {"stage": "check", "blocker": "memory_insufficient"}]):
            with self.subTest(records=records):
                self.assertFalse(menu.memory_warning_only(records))

    def test_every_start_blocker_has_choices_or_a_reason_for_none(self):
        codes = set(start_blockers.BLOCKERS)
        self.assertEqual(set(menu.START_CHOICES) | menu.START_NO_CHOICE, codes)
        self.assertFalse(set(menu.START_CHOICES) & menu.START_NO_CHOICE)

    def test_start_choices_ignore_unknown_and_unchoosable_codes(self):
        row = menu_tests.row()
        records = [{"blocker": "not_a_code"}, None, {"blocker": "memory_warning"}, {"blocker": "guard_unsupported"}]
        self.assertEqual(menu.start_choices(records, row, "configured"), [])
        # An operation the recipe leaves out is not offered from here either.
        guarded = menu_tests.row(**menu_tests.GUARDED)
        self.assertEqual(menu.start_choices([{"blocker": "image_missing"}], guarded, "configured"),
                         [("image-stage", "Stage serving image")])
        historical = menu_tests.row(start_unsupported_reason="historical_spec")
        self.assertEqual(menu.start_choices([{"blocker": "image_missing"}], historical, "configured"), [])

    def image_plan(self):
        row = menu_tests.row(image={"digest": "example/image@sha256:" + "c" * 64})
        plan = {"kind": "pulsar-image-check", "operation": "stage-image", "model": row["spec_id"],
                "image": row["image"]["digest"], "mode": "pull-exact-digest", "nodes": 3,
                "ranks": [{"rank": n, "topology_index": n, "state": "missing"} for n in range(3)]}
        return row, {"schema_version": 1, "ok": True, "result": plan}

    def test_image_preview_names_the_pinned_image_and_every_rank_at_narrow_width(self):
        row, response = self.image_plan()
        output = io.StringIO()
        with patch("sys.stdout", output):
            self.assertTrue(menu.render_image_plan(row, response, {0: "node-a", 1: "node-b", 2: "node-c"},
                                                  mode="pull-exact-digest", width=44))
        text = output.getvalue()
        self.assertTrue(all(len(line) <= 44 for line in text.splitlines()))
        for name in ("node-a", "node-b", "node-c"):
            self.assertIn(name, text)
        self.assertIn(row["image"]["digest"], "".join(text.split()))

    # TUI-81: a rank holding the content under another name is staged too.
    def test_preview_says_a_pull_adds_the_pinned_name_to_content_already_there(self):
        row, response = self.image_plan()
        response["result"]["ranks"][1].update(state="other-name", present_as="pulsar-local/model:latest")
        response["result"]["ranks"][0]["state"] = response["result"]["ranks"][2]["state"] = "ok"
        names = {0: "node-a", 1: "node-b", 2: "node-c"}
        for mode, expected in (("pull-exact-digest", "will add the pinned name; the content is already here"),
                               ("stream-from-controller", "will stage; it holds the same content under another name")):
            with self.subTest(mode=mode):
                response["result"]["mode"] = mode
                output = io.StringIO()
                with patch("sys.stdout", output):
                    self.assertTrue(menu.render_image_plan(row, response, names, mode=mode, width=100))
                self.assertIn(f"Rank 1    node-b: {expected}", output.getvalue())
                self.assertIn("Rank 0    node-a: already present", output.getvalue())

    def test_missing_local_reference_prevents_copy_even_if_remote_machines_need_it(self):
        row, response = self.image_plan()
        plan = response["result"]
        plan["mode"] = "stream-from-controller"
        names = {0: "local-host", 1: "remote-a", 2: "remote-b"}
        for state in ("missing", "other-name"):
            with self.subTest(state=state), patch("sys.stdout", io.StringIO()) as output:
                plan["ranks"][0]["state"] = state
                self.assertFalse(menu.render_image_plan(row, response, names, mode=plan["mode"], width=44))
                self.assertNotIn("will stage", output.getvalue())
                self.assertIn("registry", output.getvalue())
                self.assertTrue(all(len(line) <= 44 for line in output.getvalue().splitlines()))

    def test_preview_refuses_a_different_spec_image_or_unknown_rank(self):
        row, response = self.image_plan()
        for changes in ({"model": "f" * 64}, {"image": "another/image"}, {"mode": "stream-from-controller"},
                        {"nodes": 2}, {"ranks": []}, {"ranks": [{"rank": n, "topology_index": 0, "state": "missing"} for n in range(3)]}):
            with self.subTest(changes=changes):
                value = copy.deepcopy(response)
                value["result"].update(changes)
                with self.assertRaises(ValueError):
                    menu.render_image_plan(row, value, {0: "node-a", 1: "node-b", 2: "node-c"}, mode="pull-exact-digest")

    def test_guarded_checks_remain_available_without_ordinary_start(self):
        row = menu_tests.row(**menu_tests.GUARDED)
        offered, _, _ = menu.operations(row, "configured")
        self.assertNotIn("start", offered)
        self.assertTrue(set(menu.LAUNCH) <= set(offered))
        row.update(start_unsupported_reason="historical_spec")
        offered, _, _ = menu.operations(row, "configured")
        self.assertFalse(set(menu.LAUNCH) & set(offered))


if __name__ == "__main__":
    unittest.main()
