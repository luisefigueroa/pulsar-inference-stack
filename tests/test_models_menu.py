"""Models and disk space…: the page, its intents and their plans, driven with doubles for ui.sh,
./pulsar and the node tools (tests/test_serve_menu.build_root). No command here reaches Docker,
SSH, a GPU or the Hugging Face Hub."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from model_library.state import ensure_directory, now  # noqa: E402
from tests.test_models_page import (DRAFT, G, MODEL, OTHER, OTHER_FILES, SPEC, archived, binding, budget,  # noqa: E402
                                    copy_record, entry, files, found_home, home, location, lost_copy, mixed_originals,
                                    node, prepare_preview, purge_preview, ready_model, recipe, restore_preview, write_backup)
from tests.test_serve_menu import Harness, build_root, root_environment  # noqa: E402
from tests.test_serve_plan import envelope  # noqa: E402

FIND = "Record model files found on the nodes…"
DOWNLOAD = "Download a model that has no recipe yet…"
READY = "Get a model with a recipe ready to serve…"
MOVE = "Move a model to another node…"
KEEP = "Keep a model on the cluster…"
BACKUP = "Back up a model to the archive…"
CHECK = "Check the archive copies…"


def page_menu(*, archives=False, second_lines=True):
    """The page's menu as the double logs it: each choice, then its second line where it has one."""
    protect = [KEEP, "    Free up space never removes it"]
    if archives:
        protect += [BACKUP, CHECK, "    compares hashes; changes nothing"]
    lines = ["Models and disk space", DOWNLOAD, "    files and hashes only, to one node",
             READY, "    files, copies and image; nothing starts",
             MOVE, "    copies, checks, then frees the old node", *protect,
             "Free up space…", "    remove a model's files or move them",
             FIND, "    files Pulsar has no record of", "Look again (checks nodes now)", "Back"]
    return [line for line in lines if second_lines or not line.startswith(" ")]


PAGE = page_menu()
WITH_ARCHIVES = page_menu(archives=True)
SCAN = ["model files --json", "model budget --json"]


def retention_plan(action, pinned):
    return envelope({"kind": "pulsar-retention-plan", "action": action,
                     "views": [copy_record(item, pinned=pinned) for item in ("n0", "n1", "n2")]})


def purge_plan(*nodes):
    return purge_preview(*[(item, "remove-copy" if item in nodes else "release-binding")
                           for item in ("n0", "n1", "n2")])


class Menu(Harness):
    MENUS = ("models-menu.sh", "serve-menu.sh", "cluster-review.sh")
    MENU = "models-menu.sh"

    def setUp(self):
        super().setUp()
        self.archive = self.root / "archive"
        self.archive.mkdir()
        self.entries(recipe())
        self.fixture("files", envelope(dict(files([ready_model()]), observed_at=now())))
        self.fixture("budget", envelope(budget()))
        self.fixture("purge-plan", purge_plan("n1", "n2"))
        self.fixture("pin-plan", retention_plan("pin", False))
        self.fixture("unpin-plan", retention_plan("unpin", True))

    def text(self, result):
        return " ".join(result.stdout.split())

    def with_archive(self):
        return {"PULSAR_COLD_ROOT": str(self.archive)}

    def use_archive_editor(self):
        # Run the shared editor and its configuration lock against this fixture checkout.
        pulsar = self.root / "pulsar"
        pulsar.write_text(pulsar.read_text().replace("case ",
            'if [ "$*" = "configure archive-root menu" ]; then\n'
            '  exec bash "$ARCHIVE_EDITOR" menu\nfi\ncase ', 1))
        return dict(ARCHIVE_EDITOR=str(ROOT / "scripts/configure-archive.sh"),
                    PULSAR_SETUP_ROOT=str(self.root), PULSAR_HOME_UI=str(self.root / "scripts/ui.sh"),
                    PULSAR_SELFTEST="1", PULSAR_JOB_TEST_ROOT=str(self.root))

    def storage_destination(self, name):
        # The real Storage screen writes one selection and exits with 20.
        (self.root / "scripts/storage_overview.py").write_text(
            'from pathlib import Path\nimport sys\n'
            'if sys.argv[3] == "disk":\n'
            f'    (Path(sys.argv[2]) / "selection").write_text({name!r})\n'
            '    raise SystemExit(20)\n')

    def storage(self, destination, *answers, **extra):
        from tests.test_serve_menu import UI_DOUBLE
        ui = self.root / "scripts/ui.sh"
        ui.write_text((ROOT / "scripts/ui.sh").read_text() + UI_DOUBLE)
        self.storage_destination(destination)
        result = self.run_menu(answers, "--storage", PULSAR_MENU_PARENT="Home › Storage",
                               **self.with_archive(), **extra)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.menus(), f"Storage did not open {destination}")
        self.assert_plain_choices()
        self.assert_no_unapproved_authority()
        return self.text(result)

    def assert_storage_step(self, command):
        preview = command + " --plan --json"
        self.assertEqual(self.commands(), SCAN + [preview, preview, command + " --yes"] + SCAN)

    def again(self):
        """Before another run of the menu in one test: it starts at its first answer, with its own logs."""
        for name in ("answers.n", "choose.log", "pulsar.log"):
            (self.root / name).unlink(missing_ok=True)
        for count in self.fixtures.glob("*.count"):
            count.unlink()


class Restore(Menu):
    def setUp(self):
        super().setUp()
        ui = self.root / "scripts/ui.sh"
        ui.write_text((ROOT / "scripts/ui.sh").read_text() + ui.read_text())
        self.storage_destination("archives")
        self.key = write_backup(self.archive)
        self.entries(recipe(manifest=self.key, home_node=None, snapshot_revision="c" * 40))
        self.fixture("files", envelope(files([])))
        self.fixture("restore-plan", restore_preview(self.archive, self.key))
        self.path = ["Restore a model…", "0", "0", "spark-2"]
        self.command = f"model restore {SPEC} --node spark-2"

    def restore(self, answers, rc=0):
        result = self.run_menu(answers, "--storage", PULSAR_MENU_PARENT="Home › Storage", **self.with_archive())
        self.assertEqual(result.returncode, rc, result.stdout + result.stderr)
        self.assert_plain_choices()
        self.assert_no_unapproved_authority()
        return self.text(result)

    def test_a_missing_archive_returns_to_back_instead_of_selecting_the_other_set(self):
        draft = write_backup(self.archive, "org/draft", 4)
        member = dict(model_id="org/model", model_commit="c" * 40, snapshot_manifest_id=self.key, home=None)
        self.entries(recipe(snapshots={"target": member, "draft": dict(member, model_id="org/draft",
                                                                       snapshot_manifest_id=draft)}))
        # Simulate an archive leaving the search directory during destination selection.
        ui = self.root / "scripts/ui.sh"
        before, after = ui.read_text().rsplit("choose_index() {", 1)
        ui.write_text(before + 'choose_index() {\n'
                      '  if [ "$1" = "Select a destination machine" ]; then\n'
                      f'    mv "$PULSAR_COLD_ROOT/pulsar-snapshots/{self.key}" "$PULSAR_COLD_ROOT/moved"\n'
                      '  fi\n' + after)
        text = self.restore(["Restore a model…", "0", "1", "Back", "enter", "Back", "Back"])
        self.assertIn("previous selection is no longer available", text)
        self.assertIn("target", self.menus()[2][2])
        self.assertIn("draft", self.menus()[4][1])
        self.assertEqual(self.default_log.read_text().splitlines()[4], "Select archived files\t1")
        self.assertEqual(self.menus()[5][0], "Select a catalog recipe")
        self.assertEqual(self.commands(), SCAN)

    def test_a_removed_recipe_keeps_the_file_step_and_back_returns_to_the_catalog(self):
        ui = self.root / "scripts/ui.sh"
        before, after = ui.read_text().rsplit("choose_index() {", 1)
        ui.write_text(before + 'choose_index() {\n'
                      '  if [ "$1" = "Select a catalog recipe" ]; then\n'
                      '    echo \'{"entries":[]}\' >"$CATALOG"\n'
                      '  fi\n' + after)
        text = self.restore(["Restore a model…", "0", "enter", "Back", "Back"])
        self.assertIn("selected recipe is no longer in the catalog", text)
        self.assertEqual(self.menus()[2:4], [["Select archived files", "Back"], ["Select a catalog recipe", "Back"]])
        self.assertEqual(self.commands(), SCAN)

    def test_conflicting_manifests_keep_the_current_step_without_a_restore_choice(self):
        member = dict(model_id="org/model", model_commit="c" * 40, snapshot_manifest_id=self.key, home=None)
        self.entries(recipe(snapshots={"target": member, "draft": dict(member, model_id="org/draft")}))
        for tail, rc in ((["esc", "Back", "Back"], 0), (["ctrl-c"], 130)):
            with self.subTest(tail=tail):
                self.again()
                text = self.restore(["Restore a model…", "0", *tail], rc=rc)
                self.assertIn("Could not load the restore choices", text)
                self.assertEqual(self.menus()[2], ["Select archived files", "Back"])
                if not rc:
                    self.assertEqual(self.menus()[3][0], "Select a catalog recipe")
                self.assertEqual(self.commands(), SCAN)

    def test_review_defaults_to_cancel_and_back_retraces_the_selection(self):
        self.restore([*self.path, "enter", "Back", "Back", "Back", "Back"])
        self.assertEqual(self.menus()[4], ["Review restore", "Cancel", "Restore model files"])
        self.assertEqual([row[0] for row in self.menus()[5:]],
                         ["Select a destination machine", "Select archived files", "Select a catalog recipe", "Archives"])
        self.assertEqual(self.commands(), SCAN + [self.command + " --plan --json"])
        self.assertEqual(self.ran(), [])

    def test_restore_previews_again_before_the_exact_command_without_downloading_or_starting(self):
        text = self.restore([*self.path, "Restore model files", "Continue", "Back"])
        self.assertEqual(self.commands(), SCAN + [self.command + " --plan --json"] * 2
                         + [self.command + " --yes"] + SCAN)
        self.assertIn("restored the selected files", text)

    def refreshed(self, *, node_id="n1", manifest=None):
        restored = entry(manifest or self.key, "org/model", [home(node_id)], size=3, specs=[SPEC])
        self.fixture("files", envelope(files([restored])), nth=2)

    def test_return_selects_back_and_prepare_requires_a_separate_choice(self):
        self.refreshed()
        (self.root / "scripts/serve-menu.sh").write_text('#!/usr/bin/env bash\necho "plan $*" >> "$PULSAR_LOG"\n')
        self.restore([*self.path, "Restore model files", "enter", "Back"])
        self.assertEqual(self.menus()[-2], ["Restore complete", "Prepare model…", "Inspect files…", "Back"])
        self.assertIn("Restore complete\t2", self.default_log.read_text())
        self.assertEqual(self.ran(), [self.command + " --yes"])
        self.again()
        self.restore([*self.path, "Restore model files", "Prepare model…", "Back"])
        self.assertEqual(self.ran(), [self.command + " --yes", f"plan --ready --selected-spec {SPEC}"])

    def test_inspect_uses_the_new_location_and_a_changed_destination_offers_no_next_task(self):
        self.refreshed()
        text = self.restore([*self.path, "Restore model files", "Inspect files…", "Back"])
        self.assertIn(self.key, text)
        self.assertIn("/fixture/home/n1", text)
        self.assertEqual(self.ran(), [self.command + " --yes"])
        self.again()
        self.refreshed(node_id="n0")
        text = self.restore([*self.path, "Restore model files", "Continue", "Back"])
        self.assertIn("could not confirm the files", text)
        self.assertEqual(self.ran(), [self.command + " --yes"])

    def test_failed_restore_never_offers_preparation(self):
        self.fixture("restore", rc=1)
        text = self.restore([*self.path, "Restore model files", "enter", "Back"])
        self.assertEqual(self.menus()[-2], ["Restore inspection", "Inspect files", "Back"])
        self.assertIn("Restore inspection\t1", self.default_log.read_text())
        self.assertIn("did not finish", text)
        self.assertFalse(any(menu[0] == "Restore complete" for menu in self.menus()))
        self.assertEqual(self.ran(), [self.command + " --yes"])

    def test_interrupted_restore_inspects_the_refreshed_destination_without_retrying(self):
        self.fixture("restore", rc=130)
        self.refreshed()
        text = self.restore([*self.path, "Restore model files", "Inspect files", "Continue", "Back"])
        for expected in ("was interrupted", "outcome is not confirmed", "Registered originals", "/fixture/home/n1",
                         self.key, "does not verify hashes or retry"):
            self.assertIn(expected, text)
        self.assertEqual(self.ran(), [self.command + " --yes"])
        self.assertEqual(self.commands().count("model files --json"), 2)
        self.assertFalse(any(menu[0] == "Restore complete" for menu in self.menus()))

    def test_failed_file_scan_after_restore_cannot_confirm_files_or_offer_preparation(self):
        for rc in (0, 130):
            with self.subTest(rc=rc):
                self.again()
                self.fixture("restore", rc=rc)
                self.refreshed()
                self.fixture("files", rc=2, nth=2)
                inspect = ["Inspect files"] if rc else []
                text = self.restore([*self.path, "1", *inspect, "Continue", "Back"])
                self.assertIn("The file scan failed" if rc else "could not confirm the files", text)
                self.assertNotIn("Registered originals", text)
                self.assertNotIn("Prepare model…", [label for menu in self.menus() for label in menu])
                self.assertEqual(self.ran(), [self.command + " --yes"])
                self.assertEqual(self.commands()[-1], "model files --json")

    def test_an_unavailable_restore_outcome_withholds_further_actions(self):
        self.refreshed()
        result = self.run_menu([*self.path, "1", "Continue", "Back"], "--storage",
                               PULSAR_MENU_PARENT="Home › Storage", FAIL_READ="outcome", FAIL_OUTPUT="empty",
                               **self.with_archive(), **self.fail_plan_read())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("outcome could not be displayed", self.text(result))
        self.assertFalse(any(menu[0] == "Restore complete" for menu in self.menus()))
        self.assertEqual(self.ran(), [self.command + " --yes"])

    def test_failed_preview_list_never_runs_previews_or_offers_restore(self):
        env = self.fail_plan_read()
        for code in (2, 130):
            with self.subTest(code=code):
                self.again()
                result = self.run_menu([*self.path, "Continue", "Back", "Back", "Back", "Back"], "--storage",
                                       PULSAR_MENU_PARENT="Home › Storage", FAIL_READ="previews",
                                       FAIL_READ_RC=str(code), FAIL_OUTPUT="partial", **self.with_archive(), **env)
                self.assertEqual(result.returncode, 130 if code == 130 else 0, result.stdout + result.stderr)
                if code == 2:
                    self.assertIn("Preview commands unavailable. No further steps ran.", result.stderr)
                self.assertFalse(any(menu[0] == "Review restore" for menu in self.menus()))
                self.assertEqual(self.commands(), SCAN)
                self.assertEqual(self.ran(), [])

    def test_an_incomplete_choice_list_cannot_authorize_restore(self):
        env = self.fail_plan_read()
        for output in ("empty", "partial"):
            for rc in (2, 130):
                with self.subTest(output=output, rc=rc):
                    self.again()
                    result = self.run_menu([*self.path, "Back", "Back", "Back", "Back"], "--storage",
                                           PULSAR_MENU_PARENT="Home › Storage", FAIL_READ="choices-of",
                                           FAIL_READ_RC=str(rc), FAIL_OUTPUT=output, **self.with_archive(), **env)
                    self.assertEqual(result.returncode, 130 if rc == 130 else 0, result.stdout + result.stderr)
                    if rc == 2:
                        self.assertIn("Plan choices unavailable", result.stderr)
                    self.assertFalse(any(menu[0] == "Review restore" for menu in self.menus()))
                    self.assertEqual(self.commands(), SCAN + [self.command + " --plan --json"])
                    self.assertEqual(self.ran(), [])

    def test_an_unreadable_restore_command_cannot_run_or_report_success(self):
        env = self.fail_plan_read()
        for output in ("empty", "partial"):
            with self.subTest(output=output):
                self.again()
                self.refreshed()
                result = self.run_menu([*self.path, "1", "Continue", "Back"], "--storage",
                                       PULSAR_MENU_PARENT="Home › Storage", FAIL_READ="command", FAIL_OUTPUT=output,
                                       **self.with_archive(), **env)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("reviewed command could not be read", self.text(result))
                self.assertFalse(any(menu[0] == "Restore complete" for menu in self.menus()))
                self.assertEqual(self.ran(), [])

    def shared_storage(self):
        # Drive only the landing choice. Keep the real collector, lock and shared records.
        helper = (ROOT / "scripts/storage_overview.py").read_text()
        (self.root / "scripts/storage_overview.py").write_text(helper.replace(
            'if __name__ == "__main__":', """
if __name__ == "__main__" and sys.argv[1] == "view":
    if sys.argv[3] == "disk":
        (Path(sys.argv[2]) / "selection").write_text("archives")
        raise SystemExit(20)
    cache = StorageCache(ROOT)
    atomic_json(ROOT / "returned.json", cache.record("files", cache.scope())["data"])
    raise SystemExit(0)
if __name__ == "__main__":
"""))

    def test_interrupted_shared_scan_after_restore_exits_without_retrying(self):
        self.shared_storage()
        self.refreshed()
        self.fixture("files", rc=130, nth=2)
        result = self.run_menu([*self.path, "Restore model files"], "--storage",
                               PULSAR_MENU_SESSION=str(self.root), PULSAR_MENU_PARENT="Home › Storage",
                               **self.with_archive())
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.assertEqual(self.ran(), [self.command + " --yes"])
        self.assertEqual(self.commands()[-1], "model files --json")

    def test_shared_storage_returns_to_the_same_new_files_as_the_restore_result(self):
        self.shared_storage()
        self.refreshed()
        result = self.run_menu([*self.path, "Restore model files", "enter", "Back"], "--storage",
                               PULSAR_MENU_SESSION=str(self.root), PULSAR_MENU_PARENT="Home › Storage",
                               **self.with_archive())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Prepare model…", self.menus()[-2])
        self.assertIn(self.key, (self.root / "returned.json").read_text())
        self.assertEqual(self.commands().count("model files --json"), 2)

    def test_destination_folder_change_after_review_prevents_restore(self):
        self.fixture("restore-plan", restore_preview(self.archive, self.key, destination_root="/other"), nth=2)
        text = self.restore([*self.path, "Restore model files", "Continue", "Back"])
        self.assertIn("storage records changed", text)
        self.assertEqual(self.ran(), [])

    def test_no_matching_archive_shows_the_reason_without_a_destination(self):
        self.entries(recipe(manifest=OTHER_FILES, home_node=None, snapshot_revision="c" * 40))
        text = self.restore(["Restore a model…", "0", "Back", "Back", "Back"])
        self.assertIn("no matching archive manifest", text)
        self.assertEqual(self.menus()[2], ["Select archived files", "Back"])
        self.assertEqual(self.commands(), SCAN)


class LocalModels(Menu):
    def setUp(self):
        super().setUp()
        self.entries(recipe(snapshot_revision="c" * 40))
        ui = self.root / "scripts/ui.sh"
        ui.write_text((ROOT / "scripts/ui.sh").read_text() + ui.read_text())

    def walk(self, answers, flag="--local", rc=0, **extra):
        result = self.run_menu(answers, flag, PULSAR_MENU_PARENT="Home › Models", **extra)
        self.assertEqual(result.returncode, rc, result.stdout + result.stderr)
        self.assert_plain_choices()
        self.assert_no_unapproved_authority()
        return result

    def preview_removal_after_archive_setup(self):
        ui = self.root / "scripts/ui.sh"
        ui.write_text("unset PULSAR_COLD_ROOT\n" + ui.read_text())
        self.fixture("archive-plan", envelope({"kind": "pulsar-archive-plan", "snapshot_manifest_id": MODEL,
                                               "home": home("n0"), "archive_root": str(self.archive)}))
        result = self.walk(["0", "Free up space…", "0", "Back up first, then remove…", "Set archive location…",
                            "Set archive location", str(self.archive), "yes", "Back", "enter", "Back", "Back"],
                           **self.use_archive_editor())
        self.assertIn(str(self.archive), (self.root / ".env").read_text())
        purge = f"model purge {SPEC} --plan --json"
        self.assertEqual(self.commands(), SCAN + [purge] + SCAN + [f"model archive create {SPEC} --plan --json", purge])
        self.assertIn("Set archive location\t1", self.default_log.read_text().splitlines())
        self.assertEqual(self.ran(), [])
        return result

    def test_removal_opens_archive_setup_then_rechecks_the_files_with_cancel_selected(self):
        self.preview_removal_after_archive_setup()
        self.assertEqual(self.menus()[-3], ["Free up space", "Cancel", "Back up, then remove model files"])

    def test_archive_setup_rechecks_a_purge_that_still_has_nothing_to_remove(self):
        self.fixture("purge-plan", purge_preview())
        result = self.preview_removal_after_archive_setup()
        self.assertEqual(self.menus()[-3], ["Free up space", "Cancel", "Back up, then remove model files"])
        self.assertNotIn("removal or backup choices changed", result.stderr)

    def test_a_skipped_purge_that_would_now_remove_copies_needs_a_new_review(self):
        self.fixture("purge-plan", purge_preview(), nth=1)
        result = self.preview_removal_after_archive_setup()
        self.assertEqual(self.menus()[-3], ["Plan not made", "Continue"])
        self.assertIn("removal or backup choices changed", result.stderr)

    def test_declining_archive_setup_during_removal_changes_nothing(self):
        self.walk(["0", "Free up space…", "0", "Back up first, then remove…", "enter", "Back", "Back"])
        self.assertIn(["Set archive location", "Set archive location…", "Back"], self.menus())
        self.assertFalse((self.root / ".env").exists())
        self.assertEqual(self.commands(), SCAN + [f"model purge {SPEC} --plan --json"])
        self.assertEqual(self.ran(), [])

    def test_failed_rescan_after_archive_setup_cannot_offer_a_removal(self):
        ui = self.root / "scripts/ui.sh"
        ui.write_text("unset PULSAR_COLD_ROOT\n" + ui.read_text())
        self.fixture("files", envelope(files([ready_model()])), nth=2, rc=3)
        result = self.walk(["0", "Free up space…", "0", "Back up first, then remove…", "Set archive location…",
                            "Set archive location", str(self.archive), "yes", "Back", "Continue", "Back", "Back"],
                           **self.use_archive_editor())
        self.assertIn("No backup or removal ran", self.text(result))
        self.assertNotIn("Back up, then remove model files", [item for menu in self.menus() for item in menu])
        self.assertEqual(self.ran(), [])

    def test_archive_setup_returns_to_a_new_backup_preview_without_starting_it(self):
        editor = self.use_archive_editor()
        ui = self.root / "scripts/ui.sh"
        ui.write_text("unset PULSAR_COLD_ROOT\n" + ui.read_text())
        self.fixture("archive-plan", envelope({"kind": "pulsar-archive-plan", "snapshot_manifest_id": MODEL,
                                               "home": home("n0"), "archive_root": str(self.archive)}))
        self.walk(["0", "Create backup…", "Set archive location…", "Set archive location", str(self.archive),
                   "yes", "Back", "enter", "Back", "Back"], **editor)
        self.assertIn(str(self.archive), (self.root / ".env").read_text())
        self.assertEqual(self.commands(), SCAN * 2 + [f"model archive create {SPEC} --plan --json"])
        self.assertEqual(self.menus()[-3], ["Create backup", "Cancel", "Create backup"])
        self.assertEqual(self.menus()[-2][0], "Manage model")
        self.assertEqual(self.ran(), [])

    def check_failed_archive_scan(self, action):
        editor = self.use_archive_editor()
        ui = self.root / "scripts/ui.sh"
        ui.write_text("unset PULSAR_COLD_ROOT\n" + ui.read_text())
        self.fixture("files", {}, nth=2, rc=3)
        result = self.walk(["0", action, "Set archive location…", "Set archive location", str(self.archive),
                            "yes", "Back", "enter", "Back", "Back"], **editor)
        text = self.text(result)
        self.assertIn("Model files are unknown because the model files scan exited 3 without a readable result", text)
        self.assertIn("Refresh model information", text)
        self.assertNotIn("backup choices changed", text)
        self.assertEqual(self.commands(), SCAN + ["model files --json"] + SCAN)
        self.assertEqual(self.ran(), [])

    def test_backup_reports_a_failed_scan_after_setting_the_location(self):
        self.check_failed_archive_scan("Create backup…")

    def test_verification_reports_a_failed_scan_after_setting_the_location(self):
        receipt = dict(archived(), root=str(self.archive))
        self.fixture("files", envelope(files([ready_model(archive=receipt)])))
        self.check_failed_archive_scan("Verify backup")

    def verify_after_setup(self, receipt_root):
        editor = self.use_archive_editor()
        ui = self.root / "scripts/ui.sh"
        ui.write_text("unset PULSAR_COLD_ROOT\n" + ui.read_text())
        receipt = dict(archived(), root=str(receipt_root))
        self.fixture("files", envelope(files([ready_model(archive=receipt)])))
        result = self.walk(["0", "Verify backup", "Set archive location…", "Set archive location", str(self.archive),
                            "yes", "Back", "enter", "Back", "Back"], **editor)
        self.assertEqual(self.commands(), SCAN * 2)
        self.assertEqual(self.ran(), [])
        return result

    def test_interrupted_model_list_does_not_offer_refresh(self):
        self.walk([], rc=130, FAIL_READ="local", FAIL_READ_RC="130", FAIL_OUTPUT="partial", **self.fail_plan_read())
        self.assertEqual(self.menus(), [])
        self.assertEqual(self.commands(), SCAN)

    def test_interrupted_model_selection_does_not_reopen_the_list(self):
        self.walk(["0"], rc=130, FAIL_READ="selected-model", FAIL_READ_RC="130",
                  FAIL_OUTPUT="partial", **self.fail_plan_read())
        self.assertEqual([row[0] for row in self.menus()], ["Models on this cluster"])
        self.assertEqual(self.commands(), SCAN)

    def check_archive_recheck_error(self, action, status):
        editor = self.use_archive_editor()
        ui = self.root / "scripts/ui.sh"
        ui.write_text("unset PULSAR_COLD_ROOT\n" + ui.read_text())
        answers = ["0", action, "Set archive location…", "Set archive location", str(self.archive), "yes", "Back"]
        if status != 130:
            answers.extend(["Continue", "Back"])
        result = self.walk(answers, rc=130 if status == 130 else 0, FAIL_READ="archive-recheck",
                           FAIL_READ_RC=str(status), FAIL_OUTPUT="partial", **editor, **self.fail_plan_read())
        self.assertEqual(self.commands(), SCAN * 2)
        self.assertEqual(self.ran(), [])
        text = self.text(result)
        if status == 130:
            self.assertNotIn("Could not recheck", text)
            self.assertEqual(self.menus()[-1][0], "Archive storage")
        else:
            self.assertIn("Could not recheck the model or backup choices", text)
            self.assertIn("Refresh model information", text)
            self.assertIn("No backup or verification ran", text)
            self.assertNotIn("backup choices changed", text)
            expected = self.menus()[0].copy()
            if action == "Verify backup":
                expected.insert(-2, "  Backup last verified 4 days ago")
            self.assertEqual(self.menus()[-2:], [[action.rstrip("…"), "Continue"], expected])

    def test_failed_backup_recheck_reports_the_problem_and_returns_to_models(self):
        self.check_archive_recheck_error("Create backup…", 2)

    def test_failed_verification_recheck_reports_the_problem_and_returns_to_models(self):
        receipt = dict(archived(), root=str(self.archive))
        self.fixture("files", envelope(files([ready_model(archive=receipt)])))
        self.check_archive_recheck_error("Verify backup", 2)

    def test_interrupted_backup_recheck_exits_without_another_menu(self):
        self.check_archive_recheck_error("Create backup…", 130)

    def test_interrupted_backup_result_keeps_the_backup_and_exits(self):
        self.fixture("archive-plan", envelope({"kind": "pulsar-archive-plan", "snapshot_manifest_id": MODEL,
                                               "home": home("n0"), "archive_root": str(self.archive)}))
        receipt = dict(archived(), root=str(self.archive))
        self.fixture("files", envelope(files([ready_model(archive=receipt)])), nth=2)
        self.walk(["0", "Create backup…", "Create backup"], rc=130, FAIL_READ="completed", FAIL_READ_RC="130",
                  FAIL_OUTPUT="partial", **self.with_archive(), **self.fail_plan_read())
        self.assertEqual(self.ran(), [f"model archive create {SPEC} --yes"])
        self.assertEqual([row[0] for row in self.menus()], ["Models on this cluster", "Manage model", "Create backup"])

    def test_verification_reopens_on_cancel_after_restoring_the_location(self):
        self.verify_after_setup(self.archive)
        self.assertEqual(self.menus()[-3][:2], ["Verify backup", "Cancel"])
        self.assertIn("Verify backup", self.menus()[-2])

    def test_verification_does_not_follow_an_old_receipt_after_changing_location(self):
        result = self.verify_after_setup(self.root / "other")
        self.assertIn("backup choices changed", self.text(result))
        self.assertNotIn("Verify backup", self.menus()[-2])
        self.assertIn("Create backup…", self.menus()[-2])

    def test_archive_override_stays_disabled_until_the_process_setting_changes(self):
        result = self.walk(["0", "Create backup…", "Set archive location…", "Set archive location",
                            str(self.archive), "yes", "Back", "enter", "Back", "Back"], **self.use_archive_editor())
        self.assertIn(str(self.archive), (self.root / ".env").read_text())
        self.assertIn("process environment overrides", self.text(result))
        self.assertEqual(len([menu for menu in self.menus() if menu[0] == "Set archive location"]), 2)
        self.assertIn("Set archive location\t1", self.default_log.read_text())
        self.assertEqual(self.commands(), SCAN * 2)

    def test_archive_setup_cancels_safely_when_a_directory_is_unavailable(self):
        result = self.walk(["enter", "Create backup…", "enter", "Back", "Back"],
                           PULSAR_COLD_ROOT=str(self.root / "missing"))
        self.assertIn("unavailable", self.text(result))
        self.assertEqual(self.commands(), SCAN)
        self.assertFalse((self.root / "missing").exists())
        self.assertFalse((self.root / ".env").exists())

    def test_successful_backup_can_be_reviewed_or_managed_without_an_automatic_check(self):
        self.fixture("archive-plan", envelope({"kind": "pulsar-archive-plan", "snapshot_manifest_id": MODEL,
                                              "home": home("n0"), "archive_root": str(self.archive)}))
        receipt = dict(archived(), root=str(self.archive))
        self.fixture("files", envelope(files([ready_model(archive=receipt)])), nth=2)
        path = ["0", "Create backup…", "Create backup"]
        self.walk([*path, "Verify backup…", "enter", "Back", "Back"], **self.with_archive())
        self.assertIn(["Backup complete", "Verify backup…", "Manage model…", "Back"], self.menus())
        self.assertIn(["Verify backup", "Cancel", "Verify backup"], self.menus())
        self.assertEqual(self.ran(), [f"model archive create {SPEC} --yes"])
        self.again()
        self.walk([*path, "Manage model…", "Back", "Back", "Back"], **self.with_archive())
        self.assertIn("Verify backup", self.menus()[-3])
        self.assertEqual(self.ran(), [f"model archive create {SPEC} --yes"])

    def test_failed_file_scan_after_backup_cannot_offer_verification_or_management(self):
        self.fixture("archive-plan", envelope({"kind": "pulsar-archive-plan", "snapshot_manifest_id": MODEL,
                                               "home": home("n0"), "archive_root": str(self.archive)}))
        receipt = dict(archived(), root=str(self.archive))
        self.fixture("files", envelope(files([ready_model(archive=receipt)])), nth=2, rc=1)
        result = self.walk(["0", "Create backup…", "1", "Continue", "Back", "Back"], **self.with_archive())
        self.assertIn("could not confirm the files", self.text(result))
        self.assertNotIn("Verify backup…", [label for menu in self.menus() for label in menu])
        self.assertEqual(self.ran(), [f"model archive create {SPEC} --yes"])

    def test_failed_file_scan_after_move_cannot_confirm_the_location(self):
        self.entries(recipe(nodes=1, snapshot_revision="c" * 40))
        self.fixture("files", envelope(files([entry(MODEL, "org/model", [home("n0")], specs=[SPEC])])))
        self.fixture("move-plan", envelope({"kind": "pulsar-home-move-plan", "source_node": "n0",
                                            "snapshot_manifest_id": MODEL, "destination_node": "n2",
                                            "transfer_route": "direct-ssh-roce"}))
        self.fixture("files", envelope(files([entry(MODEL, "org/model", [home("n2")], specs=[SPEC])])), nth=2, rc=1)
        result = self.walk(["0", "Move files…", "1", "1", "Continue", "Back", "Back"])
        self.assertIn("could not confirm the files", self.text(result))
        self.assertNotIn("Review new location…", [label for menu in self.menus() for label in menu])
        self.assertEqual(self.ran(), [f"model move {SPEC} --node spark-3 --yes"])

    def test_one_scan_supplies_the_model_list_locations_and_actions(self):
        result = self.walk(["enter", "Files and locations", "Back", "Back"], **self.with_archive())
        listing, model, again, returned = self.menus()
        self.assertEqual(listing, returned)
        self.assertIn("org/model @ cccccccc · files 11111111", listing)
        self.assertEqual(listing[-2:], ["Refresh model information", "Back"])
        self.assertEqual(model, ["Manage model", "Files and locations", "Open in catalog…", "Serve model…",
                                 "Prepare without starting…", "Protect serving copies…", "Create backup…",
                                 "Free up space…", "Back"])
        self.assertEqual(again, model)
        self.assertIn("c" * 40, result.stdout)
        self.assertIn(MODEL, result.stdout)
        self.assertIn("/fixture/prepared/n1", result.stdout)
        self.assertEqual(self.commands(), SCAN)

    def test_a_shared_recipe_selection_passes_the_exact_spec_and_ready_mode(self):
        shared = ready_model()
        shared["catalog_specs"].append({"spec_id": OTHER, "snapshot": "target", "model_id": "org/model"})
        self.fixture("files", envelope(files([shared])))
        self.entries(recipe(spec=OTHER, snapshot_revision="c" * 40), recipe(snapshot_revision="c" * 40))
        (self.root / "scripts/serve-menu.sh").write_text('#!/usr/bin/env bash\necho "plan $*" >> "$PULSAR_LOG"\n')
        self.walk(["enter", "Serve model…", "Back", "Prepare without starting…", "1", "Serve model…", "0",
                   "Back", "Back"])
        self.assertEqual(self.commands(), SCAN + [f"plan --ready --selected-spec {OTHER}", f"plan --selected-spec {SPEC}"])
        self.assertEqual(sum(menu[0] == "Select a recipe" for menu in self.menus()), 3)

    def test_the_catalog_gets_the_selected_spec_and_the_caller(self):
        pulsar = self.root / "pulsar"
        pulsar.write_text(pulsar.read_text().replace("case ",
            'if [ "$*" = "models menu" ]; then\n'
            '  echo "$PULSAR_CATALOG_OPEN_SPEC $PULSAR_CATALOG_BROWSE $PULSAR_MENU_PARENT" >> "$PULSAR_LOG"\n'
            '  exit 0\nfi\ncase ', 1))
        self.walk(["0", "Open in catalog…", "Back", "Back"])
        self.assertEqual(self.commands(), SCAN + [
            f"{SPEC} 1 Home › Models › Models on this cluster › org/model @ cccccccc · files 11111111"] + SCAN)

    def shared_catalog(self):
        for scan in (1, 2):
            shared = ready_model(pinned=scan == 2)
            shared["catalog_specs"].append({"spec_id": OTHER, "snapshot": "target", "model_id": "org/model"})
            self.fixture("files", envelope(files([shared])), nth=scan)
        self.entries(recipe(spec=OTHER, snapshot_revision="c" * 40), recipe(snapshot_revision="c" * 40))
        # Run both menus over the same saved catalog. Only the catalog reads and commands are doubles.
        scripts = self.root / "scripts"
        for name in ("model-storage.sh", "storage_overview.py"):
            (scripts / name).write_bytes((ROOT / "scripts" / name).read_bytes())
        (scripts / "lib.sh").touch()
        pulsar = self.root / "pulsar"
        pulsar.write_text(pulsar.read_text().replace("case ",
            'if [ "$*" = "models menu" ]; then\n'
            '  PULSAR_CATALOG_READ=pulsar exec bash scripts/model-storage.sh menu\nfi\ncase ', 1))
        python = self.root / "bin/python3"
        python.write_text(python.read_text().replace("case ",
            'if [[ $3 = show && $5 = --json ]]; then exec cat "$CATALOG_FILE"; fi\ncase ', 1))

    def test_reading_results_returns_to_the_same_shared_recipe_without_scanning(self):
        self.shared_catalog()
        result = self.walk(["enter", "Open in catalog…", "1", "Published results", "Back",
                            "enter", "View recipe", "esc", "Back", "Back", "Back"])
        self.assertIn(f"catalog results {OTHER}", result.stdout)
        self.assertIn(f"catalog show {OTHER}", result.stdout)
        self.assertEqual([line for line in self.default_log.read_text().splitlines()
                          if line.startswith("Select a recipe\t")][1:], ["Select a recipe\t1"] * 2)
        self.assertEqual(self.commands(), SCAN)

    def test_shared_recipe_operation_refreshes_the_model_instead_of_reopening_the_picker(self):
        self.shared_catalog()
        self.walk(["enter", "Open in catalog…", "1", "Advanced operations…", "Launch options…",
                   "Check serving image", "Continue", "Back", "Back", "Back"], PULSAR_MENU_SESSION=str(self.root))
        self.assertEqual(self.commands(), SCAN + [f"image check {OTHER}"] + SCAN)
        self.assertEqual([menu[0] for menu in self.menus()[-3:]],
                         ["Selected recipe", "Manage model", "Models on this cluster"])
        self.assertIn("Remove protection…", self.menus()[-2])

    def test_removed_shared_recipe_reloads_only_the_local_catalog(self):
        self.shared_catalog()
        updated = json.loads(self.catalog.read_text())
        updated["entries"] = [row for row in updated["entries"] if row["spec_id"] != OTHER]
        replacement = self.root / "remaining.json"
        replacement.write_text(json.dumps(updated))
        wrapper = self.root / "bin/python3"
        first, body = wrapper.read_text().split("\n", 1)
        wrapper.write_text(first + "\n" + r'''
if [[ $2 = model_library.catalog && $3 = show ]]; then
    cp -- "$REMAINING" "$CATALOG_FILE"
    exit 2
fi
''' + body)
        self.walk(["enter", "Open in catalog…", "1", "Continue", "Back", "Back"], REMAINING=str(replacement))
        self.assertEqual(self.commands(), SCAN)
        self.assertEqual(self.menus()[-2], ["Manage model", "Files and locations", "Back"])
        self.assertEqual(self.menus()[-1][-2:], ["Refresh model information", "Back"])

    def test_unavailable_shared_recipe_does_not_reopen_the_old_picker(self):
        self.shared_catalog()
        wrapper = self.root / "bin/python3"
        first, body = wrapper.read_text().split("\n", 1)
        wrapper.write_text(first + "\n" + r'''
if [[ $3 = "$FAIL_READ" && ( $2 = model_library.catalog_menu || $2 = model_library.catalog ) &&
      ( $AFTER_CHECK = 0 || -e $FIXTURES/other.count ) ]]; then
    if [ "$3" = view ]; then printf 'recipe\t3\torg/model\nheader\tPartial recipe\noption\tmain\tstart\tStart…\n'
    elif [ "$READ_RC" = 0 ]; then printf '{"entries":'
    else cat "$CATALOG_FILE"; fi
    exit "$READ_RC"
fi
''' + body)
        for read in ("show", "view"):
            for after in (0, 1):
                for rc in (0, 2, 130):
                    with self.subTest(read=read, after=after, rc=rc):
                        self.again()
                        answers = ["enter", "Open in catalog…", "1"]
                        commands = SCAN.copy()
                        if after:
                            answers += ["Advanced operations…", "Launch options…", "Check serving image", "Continue"]
                            commands += [f"image check {OTHER}"]
                        if rc != 130:
                            answers += ["Continue", "Back", "Back"]
                            if after:
                                commands += SCAN
                        result = self.walk(answers, rc=130 if rc == 130 else 0, FAIL_READ=read,
                                           AFTER_CHECK=str(after), READ_RC=str(rc), PULSAR_MENU_SESSION=str(self.root),
                                           PULSAR_MODEL_LIBRARY_DIR=str(self.root / f"library-{read}-{after}-{rc}"))
                        titles = [menu[0] for menu in self.menus()]
                        self.assertEqual(titles.count("Select a recipe"), 1)
                        self.assertEqual(titles.count("Selected recipe"), after)
                        self.assertEqual(self.commands(), commands)
                        if rc != 130:
                            self.assertIn("could not read the selected recipe", result.stderr)
                            self.assertEqual(titles[-2:], ["Manage model", "Models on this cluster"])
                            action = "Remove protection…" if after else "Protect serving copies…"
                            self.assertIn(action, self.menus()[-2])

    def test_protection_refreshes_the_same_model_even_when_the_list_reorders(self):
        extra = entry(OTHER_FILES, "other/model", [home("n1")])
        self.fixture("files", envelope(files([extra, ready_model(pinned=True)])), nth=2)
        self.walk(["enter", "Protect serving copies…", "Protect serving copies", "Continue", "Back", "Back"])
        self.assertIn("Remove protection…", self.menus()[-2])
        self.assertNotIn("Protect serving copies…", self.menus()[-2])
        self.assertEqual(self.default_log.read_text().splitlines()[-1], "Models on this cluster\t1")
        self.assertEqual(self.commands(), SCAN + [f"model pin {SPEC} --plan --json"] * 2
                         + [f"model pin {SPEC} --yes"] + SCAN)

    def test_a_removed_model_cannot_silently_select_another_model(self):
        extra = entry(OTHER_FILES, "other/model", [home("n1")])
        self.fixture("files", envelope(files([extra])), nth=2)
        result = self.walk(["enter", "Protect serving copies…", "Protect serving copies", "Continue", "Back"])
        self.assertIn("changed or disappeared", result.stderr)
        self.assertEqual(sum(menu[0] == "Manage model" for menu in self.menus()), 1)
        self.assertIn("other/model @ cccccccc · files 33333333", self.menus()[-1])
        self.assertEqual(self.default_log.read_text().splitlines()[-1], "Models on this cluster\t2")

    def test_manual_refresh_requests_new_evidence_and_keeps_unavailable_machines_unknown(self):
        self.fixture("files", envelope(files([], nodes=[node("n0", "spark-1", unread=True)])), nth=2)
        result = self.walk(["Refresh model information", "Back"], "--refresh")
        self.assertIn("Files unknown on spark-1", self.text(result))
        self.assertNotIn("No model file sets", self.text(result))
        self.assertEqual(self.commands(), SCAN * 2)

    def test_interrupt_in_the_selected_model_leaves_the_session(self):
        self.walk(["enter", "ctrl-c"], rc=130)
        self.assertEqual(self.commands(), SCAN)


class ThePage(Menu):
    def test_entering_reads_the_files_and_the_budget_once_and_shows_room_and_models(self):
        result = self.run_menu(["Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [PAGE])
        self.assertEqual(self.commands(), SCAN)
        text = self.text(result)
        self.assertIn("Room spark-1 2.00 TiB free · room for 1.00 TiB", text)
        self.assertIn("Models org/model · 212 GiB · home on spark-1 (also its copy there) · copies on spark-2 and "
                      "spark-3 ready to start (checked 2 hours ago) · not kept · no archive recorded", text)
        self.assertIn("Backups need the archive location: Cluster… → Settings…", text)
        self.assert_plain_choices()

    def test_with_an_archive_location_back_up_and_check_are_offered(self):
        result = self.run_menu(["Back"], **self.with_archive())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [WITH_ARCHIVES])

    def test_the_choices_are_grouped_and_a_blank_line_ends_each_group_but_the_last(self):
        result = self.run_menu(["Back"], **self.with_archive())
        self.assertEqual(result.returncode, 0, result.stderr)
        logged = self.choose_log.read_text().split("-- end of menu --")[0].splitlines()[1:]
        groups = [group.splitlines() for group in "\n".join(logged).split("\n\n")]
        self.assertEqual([[line for line in group if not line.startswith(" ")] for group in groups],
                         [[DOWNLOAD, READY, MOVE], [KEEP, BACKUP, CHECK], ["Free up space…"],
                          [FIND, "Look again (checks nodes now)", "Back"]])

    def test_a_short_terminal_shows_the_labels_alone_so_the_page_stays_above_its_choices(self):
        page_log = self.root / "paged.log"
        result = self.run_menu(["Back"])
        page = len(result.stdout.strip("\n").splitlines())
        cards, labels = 17, 8  # the menu's rows with and without second lines and group gaps
        # Rows for the page, a blank line, the choices and Gum's five rows.
        for rows, second_lines, paged in ((page + 1 + cards + 5, True, False),
                                          (page + 1 + cards + 4, False, False),
                                          (page + 1 + labels + 5, False, False),
                                          (page + 1 + labels + 4, True, True)):
            with self.subTest(rows=rows):
                self.again()
                page_log.unlink(missing_ok=True)
                result = self.run_menu(["Free up space…", "Back", "Back"], ROWS=str(rows), PAGE_LOG=str(page_log))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.menus()[0], page_menu(second_lines=second_lines))
                # Too short for the labels alone too: the page opens in the pager, then the full choices.
                self.assertEqual(page_log.exists() and "paged" in page_log.read_text().splitlines()[0:1], paged)
                # A choice is reached by its label either way.
                self.assertEqual(self.menus()[1][0], "Free up space")

    def test_screens_reuse_the_scan_until_a_plan_runs_or_look_again(self):
        result = self.run_menu(["Free up space…", "Back", "Keep a model on the cluster…", "Back", "Free up space…",
                                "Remove org/model from spark-2 and spark-3: frees 424 GiB", "Cancel", "Back",
                                "Look again (checks nodes now)", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        # One scan for every screen and the Cancel; the plan's own preview runs once; Look again scans again.
        self.assertEqual(self.commands(), SCAN + [f"model purge {SPEC} --plan --json"] + SCAN)

    def test_a_copy_the_scan_did_not_find_is_not_read_as_ready_and_look_again_says_so_again(self):
        # The saved check found the files ready; since then the copy on spark-3 is gone.
        self.fixture("files", envelope(files([entry(MODEL, "org/model", [
            home("n0", binding()), location("n1", "prepared", binding()),
            location("n2", "prepared", binding(), state="missing")], specs=[SPEC])])))
        result = self.run_menu(["Look again (checks nodes now)", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), SCAN + SCAN)
        text = self.text(result)
        # The scan's age is counted from when the fixtures were made, so it is not part of what is compared.
        self.assertEqual(text.count("Models and disk space · checked "), 2)
        self.assertEqual(text.count(" files not found on spark-3 · not kept · no archive recorded"), 2)
        self.assertNotIn("ready to start", text)

    def test_a_node_that_did_not_answer_is_named_and_nothing_destructive_is_offered(self):
        nodes = [node("n0", "spark-1"), node("n1", "spark-2"), node("n2", "spark-3", unread=True)]
        self.fixture("files", envelope(files([ready_model()], nodes=nodes)))
        result = self.run_menu(["Free up space…", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[1], ["Free up space", "Back"])
        text = self.text(result)
        self.assertIn("spark-3 not checked, so its files and room are unknown", text)
        self.assertIn("spark-3 could not be checked, so the files and room there are unknown, not absent.", text)

    def test_a_scan_that_could_not_run_is_not_read_as_no_models(self):
        self.fixture("files", rc=3)
        (self.fixtures / "files.json").unlink()
        result = self.run_menu(["Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("✗ Models and disk space could not be checked: the model files scan exited 3",
                      self.text(result))
        self.assertEqual(self.menus(), [["Models and disk space", "Look again", "Back"]])
        self.assertEqual(self.default_log.read_text().splitlines(), ["Models and disk space\t1"])


class SharedStorageMenu(Menu):
    MENUS = (*Menu.MENUS, "storage_overview.py")

    def test_unwritable_refresh_lock_falls_back_to_direct_node_checks(self):
        env = {"PULSAR_MENU_SESSION": str(self.root)}
        self.assertEqual(self.run_menu(["Back"], **env).returncode, 0)
        directory = Path(root_environment(self.root)["PULSAR_MODEL_LIBRARY_DIR"]) / ".storage-overview"
        lock = directory / "refresh.lock"
        if os.geteuid() == 0:
            # Root bypasses file permissions. A directory also prevents opening this lock for writing.
            lock.unlink()
            lock.mkdir()
        else:
            lock.chmod(0o400)
        (directory / "storage").touch()
        self.again()
        result = self.run_menu(["Back"], **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), SCAN)
        self.assertEqual(self.menus(), [PAGE])

    def test_revisit_uses_saved_checks_and_look_again_runs_both(self):
        env = {"PULSAR_MENU_SESSION": str(self.root)}
        result = self.run_menu(["Back"], **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), SCAN)
        self.again()
        result = self.run_menu(["Look again (checks nodes now)", "Back"], **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), SCAN)
        self.assertEqual(self.menus(), [PAGE, PAGE])
        self.assertEqual(self.text(result).count("Checking model files on every node"), 1)
        self.assertIn("Files checked less than a minute ago · Budget checked less than a minute ago", self.text(result))

    def test_cached_page_still_rechecks_an_approved_purge_before_execution(self):
        env = {"PULSAR_MENU_SESSION": str(self.root)}
        self.assertEqual(self.run_menu(["Back"], **env).returncode, 0)
        self.again()
        self.fixture("purge-plan", purge_plan("n0", "n1", "n2"), nth=2)
        result = self.run_menu(["Free up space…", "Remove org/model from spark-2 and spark-3: frees 424 GiB",
                                "Go ahead", "Continue", "Back", "Back"], **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("it would also delete copies on spark-1", self.text(result))
        self.assertEqual(self.commands(), [f"model purge {SPEC} --plan --json"] * 2 + SCAN)
        self.assertEqual(self.ran(), [])


class FreeUpSpace(Menu):
    def test_interrupted_screen_cannot_open_the_file_choices(self):
        result = self.run_menu(["Free up space…"], FAIL_READ="screen", FAIL_READ_RC="130",
                               FAIL_OUTPUT="partial", **self.fail_plan_read())
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual([row[0] for row in self.menus()], ["Models and disk space"])
        self.assertEqual(self.commands(), SCAN)

    def test_storage_distinguishes_originals_from_serving_copies_before_approval(self):
        self.storage("free", "Remove org/model from the cluster: frees 636 GiB", "enter",
                     "Remove org/model from spark-2 and spark-3: frees 424 GiB", "enter", "Back")
        self.assertEqual(len(self.menus()), 5)
        self.assertEqual(self.menus()[1], ["Free up space", "Cancel", "Remove model from cluster",
                                           "Back up first, then remove…"])
        self.assertEqual(self.menus()[3], ["Free up space", "Cancel", "Remove serving copies"])
        self.assertEqual(self.commands(), SCAN + [f"model purge {SPEC} --plan --json"] * 2)

    def test_storage_clears_the_reviewed_unfinished_copy(self):
        stage = {"path": "/fixture/views/.pending-a", "kind": "incomplete", "preparation_spec_id": SPEC,
                 "preparation_snapshot_manifest_id": MODEL, "container_references": []}
        self.fixture("files", envelope(files([], nodes=[node("n0", "spark-1", unfinished=[stage])])))
        preview = purge_preview()
        preview["result"]["incomplete_preparations"] = [
            {"node_id": "n0", "stage": stage["path"], "spec_id": SPEC, "snapshot_manifest_id": MODEL}]
        self.fixture("purge-plan", preview)
        self.storage("free", "Clear 1 unfinished copy of org/model on spark-1: space to recover is unknown",
                     "Clear unfinished copies", "Continue", "Back")
        self.assertEqual(self.menus()[1], ["Free up space", "Cancel", "Clear unfinished copies"])
        self.assert_storage_step(f"model purge {SPEC}")

    def test_storage_removes_protection_without_removing_the_files(self):
        self.fixture("files", envelope(files([ready_model(pinned=True)])))
        text = self.storage("free", "Remove protection from org/model", "Remove protection", "Continue", "Back")
        self.assertIn("Serving copies of org/model are protected on spark-1, spark-2 and spark-3.", text)
        self.assertIn("Nothing is copied or deleted.", text)
        self.assertIn("removed protection from org/model", text)
        self.assertNotIn("Stop keeping", text)
        self.assertEqual(self.menus()[1], ["Free up space", "Cancel", "Remove protection"])
        self.assert_storage_step(f"model unpin {SPEC}")

    def test_storage_checks_the_other_file_set_before_offering_either_removal(self):
        from tests.test_models_page import served
        member = {"model_id": "org/model", "model_commit": "c" * 40, "archive": None}
        self.entries(recipe(snapshots={
            "target": {**member, "snapshot_manifest_id": MODEL, "home": {"node_id": "n0"}},
            "draft": {**member, "model_id": "org/draft", "snapshot_manifest_id": DRAFT, "home": {"node_id": "n1"}}}))
        for state in ("available", "protected", "mounted"):
            with self.subTest(state=state):
                self.again()
                copy = location("n2", "prepared", binding(pinned=state == "protected"),
                                users=[served("n2")] if state == "mounted" else [])
                draft = entry(DRAFT, "org/draft", [home("n1", binding()), copy], 4 * G, specs=[SPEC])
                draft["catalog_specs"][0]["snapshot"] = "draft"
                self.fixture("files", envelope(files([ready_model(), draft])))
                text = self.storage("free", "Back")
                if state == "available":
                    self.assertEqual(self.menus()[0][1:-1], ["Remove org/model from the cluster: frees 644 GiB",
                                                             "Remove org/model from spark-2 and spark-3: frees 428 GiB"])
                else:
                    self.assertIn("spark-3", text)
                    expected = ["Remove protection from org/model"] if state == "protected" else []
                    self.assertEqual(self.menus()[0][1:-1], expected)
                self.assertEqual(self.commands(), SCAN)

    def test_removing_from_serving_nodes_is_a_purge_plan_that_starts_on_cancel_then_looks_again(self):
        result = self.run_menu(["Free up space…", "Remove org/model from spark-2 and spark-3: frees 424 GiB",
                                "Go ahead", "Continue", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[1][0], "Free up space")
        self.assertEqual(self.menus()[2], ["Free up space", "Cancel", "Go ahead"])
        self.assertIn("Free up space\t0", self.default_log.read_text().splitlines())
        text = self.text(result)
        self.assertIn("1. Delete the copies of org/model on spark-2 and spark-3 (424 GiB).", text)
        self.assertIn("Its home on spark-1, the copy Pulsar keeps, stays, so serving it again copies from there, "
                      "with no download.", text)
        self.assertIn("✓ Done: org/model is removed from spark-2 and spark-3.", text)
        commands_shown = " ".join(result.stdout.replace("\\\n", "").split())
        self.assertIn(f"Same as: ./pulsar model purge {SPEC} --yes", commands_shown)
        # The plan's preview, its own again at its turn, the purge, then a new scan for the page.
        self.assertEqual(self.commands(), SCAN + [f"model purge {SPEC} --plan --json"] * 2
                         + [f"model purge {SPEC} --yes"] + SCAN)
        self.assert_plain_choices()

    def backup_before_removal(self, *, checked=True, extra=None, fail=False, answer=None, scan_rc=0,
                              expected_rc=0, **env):
        self.fixture("archive-plan", envelope({"kind": "pulsar-archive-plan", "home": home("n0"),
                                               "archive_root": str(self.archive), "snapshot_manifest_id": MODEL}))
        record = dict(archived(), root=str(self.archive)) if checked else None
        updated = ready_model(archive=record)
        if extra:
            extra(updated)
        self.fixture("files", envelope(files([updated])), nth=2, rc=scan_rc)
        if fail:
            self.fixture("archive", rc=1)
        answers = ["Free up space…", "Remove org/model from the cluster: frees 636 GiB",
                   "Back it up first, then remove it", "Go ahead", answer or "Continue", "Back", "Back"]
        result = self.run_menu(answers, **self.with_archive(), **env)
        self.assertEqual(result.returncode, expected_rc, result.stderr)
        self.assertEqual(self.ran(), [f"model archive create {SPEC} --yes"])
        return self.text(result)

    def test_interrupted_removal_check_reports_the_completed_backup_and_exits(self):
        text = self.backup_before_removal(expected_rc=130, FAIL_READ="after-backup", FAIL_READ_RC="130",
                                          FAIL_OUTPUT="partial", **self.fail_plan_read())
        self.assertIn("Completed backup step", text)
        self.assertIn("No removal ran", text)
        self.assertIn("the removal plan could not be rebuilt", text)

    def test_removal_requires_a_verified_backup_on_the_new_scan(self):
        text = self.backup_before_removal(checked=False)
        self.assertIn("no verified backup was confirmed", text)
        self.assertIn("No removal ran", text)
        self.assertIn("Completed backup step", text)

    def test_an_unsuccessful_scan_after_backup_cannot_authorize_removal_with_a_readable_document(self):
        text = self.backup_before_removal(scan_rc=1)
        self.assertIn("No removal ran", text)
        self.assertIn("files could not be checked after backup", text)

    def test_a_failed_backup_cannot_start_removal(self):
        text = self.backup_before_removal(fail=True)
        self.assertIn("No removal ran", text)
        self.assertNotIn("Completed backup step", text)

    def test_a_backup_record_failure_can_leave_a_copy_but_cannot_start_removal(self):
        # Archive creation exits 1 when saving the record fails after publishing the files.
        self.fixture("archive", rc=1)
        text = self.backup_before_removal()
        self.assertIn("No removal ran", text)
        self.assertIn("The backup may already exist", text)
        self.assertNotIn("before it changed anything", text)
        self.assertNotIn("Completed backup step", text)

    def test_a_rejected_backup_before_action_still_cannot_start_removal(self):
        self.fixture("archive", rc=2)
        text = self.backup_before_removal()
        self.assertIn("No removal ran", text)
        self.assertIn("refused before it changed anything", text)
        self.assertNotIn("The backup may already exist", text)
        self.assertNotIn("Completed backup step", text)

    def test_interrupting_the_purge_preview_after_backup_reports_that_no_removal_ran(self):
        from tests.test_serve_menu import UI_DOUBLE
        self.fixture("archive-plan", envelope({"kind": "pulsar-archive-plan", "home": home("n0"),
                                               "archive_root": str(self.archive), "snapshot_manifest_id": MODEL,
                                               "archive_action": "copy"}))
        record = dict(archived(0), root=str(self.archive))
        self.fixture("files", envelope(files([ready_model(archive=record)])), nth=3)
        # The first two previews build the original and combined plans.
        self.fixture("purge-plan", rc=130, nth=3)
        (self.root / "scripts/ui.sh").write_text((ROOT / "scripts/ui.sh").read_text() + UI_DOUBLE)
        self.storage_destination("free")
        result = self.run_menu(["0", "Back up first, then remove…", "Back up, then remove model files",
                                "Continue", "Back"],
                               "--storage", PULSAR_MENU_PARENT="Home › Storage", **self.with_archive())
        self.assertEqual(self.ran(), [f"model archive create {SPEC} --yes"])
        text = self.text(result)
        self.assertIn("the preview was interrupted", text)
        self.assertIn("Completed backup step", text)
        self.assertIn("No removal ran", text)
        self.assertNotIn("Its outcome is not confirmed", text)
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertNotIn(["Free up space", "Continue"], self.menus())

    def test_backup_before_removal_rechecks_a_recorded_second_set_before_any_purge(self):
        receipt = dict(archived(manifest=DRAFT), root=str(self.archive))
        self.entries(recipe(snapshots={
            "target": {"model_id": "org/model", "model_commit": "c" * 40, "snapshot_manifest_id": MODEL},
            "draft": {"model_id": "org/draft", "model_commit": "c" * 40, "snapshot_manifest_id": DRAFT,
                      "archive": receipt}}))
        draft = entry(DRAFT, "org/draft", [home("n1")], 4 * G, specs=[SPEC], archive=receipt)
        draft["catalog_specs"][0]["snapshot"] = "draft"
        self.fixture("files", envelope(files([ready_model(), draft])))
        # Preview both steps, then check each one again at execution.
        steps = [(MODEL, "n0", "copy"), (DRAFT, "n1", "verify")]
        for index, (manifest, host, action) in enumerate(steps * 2, 1):
            self.fixture("archive-plan", envelope({"kind": "pulsar-archive-plan", "home": home(host),
                                                   "archive_root": str(self.archive), "snapshot_manifest_id": manifest,
                                                   "archive_action": action}), nth=index)
        self.fixture("archive", rc=1, nth=2)
        text = self.storage("free", "Remove org/model from the cluster: frees 640 GiB",
                            "Back up first, then remove…", "Back up, then remove model files", "Continue", "Back")
        self.assertEqual(self.ran(), [f"model archive create {SPEC} --snapshot target --yes",
                                      f"model archive create {SPEC} --snapshot draft --yes"])
        self.assertIn("Verify the originals of draft · org/draft on spark-2 and the existing backup", text)
        self.assertIn("Completed backup step: target · org/model", text)
        self.assertIn("No removal ran", text)

        # Failed verification leaves the old receipt. The first step saved a new one.
        self.again()
        target = ready_model(archive=dict(archived(0), root=str(self.archive)))
        self.fixture("files", envelope(files([target, draft])))
        reopened = self.storage("free", "0", "Cancel", "Back")
        self.assertIn("Backup recorded (verified 4 days ago)", reopened)
        self.assertIn("Recovery may need a download", reopened)
        self.assertIn(["Free up space", "Cancel", "Remove model from cluster",
                       "Back up first, then remove…"], self.menus())
        self.assertEqual(self.ran(), [])

    def test_backup_and_removal_run_once_for_two_roles_of_one_manifest(self):
        from model_library.catalog import project
        from model_library.state import Store
        from release_spec.serving import freeze
        contracts = ROOT / "tests/fixtures/contracts"
        draft = json.loads((contracts / "draft.json").read_text())
        manifest = json.loads((contracts / "manifest.json").read_text())
        draft["schema_version"] = 2
        draft["recipe"]["required_snapshots"] = {"draft": dict(draft["recipe"]["model"])}
        draft["recipe"]["engine_args"] += ["--speculative_config.model", "pulsar-snapshot:draft"]
        frozen = freeze(draft, {"target": manifest, "draft": manifest})
        spec, key = frozen["spec_id"], manifest["manifest_id"]
        self.entries(project(frozen, Store(self.root / "model-library")))
        original = home("n0")
        model = entry(key, manifest["model_id"], [original], manifest["total_bytes"], specs=[spec])
        model["model_commit"] = manifest["snapshot_revision"]
        model["catalog_specs"].append(dict(model["catalog_specs"][0], snapshot="draft"))
        self.fixture("files", envelope(files([model])))
        receipt = dict(archived(0, manifest=key), root=str(self.archive))
        self.fixture("files", envelope(files([dict(model, archive=receipt)])), nth=3)
        preview = {"kind": "pulsar-archive-plan", "snapshot_manifest_id": key, "home": original,
                   "archive_root": str(self.archive), "archive_action": "copy"}
        self.fixture("archive-plan", envelope(preview))
        self.fixture("remove-plan", envelope({"kind": "pulsar-home-removal-plan", "eligible": True,
                                              "snapshot_manifest_id": key, "home": original, "blockers": []}))
        text = self.storage("free", "0", "Back up first, then remove…", "Back up, then remove model files",
                            "Continue", "Back")
        self.assertEqual(self.ran(), [f"model archive create {spec} --snapshot target --yes",
                                      f"model remove {spec} --snapshot target --yes"])
        self.assertIn("target and draft · example/model", text)
        self.assertIn("✓ Done", text)

    def test_a_verified_backup_in_a_different_location_cannot_start_removal(self):
        text = self.backup_before_removal(extra=lambda entry: entry["archive"].update(root="/fixture/other"))
        self.assertIn("No removal ran", text)

    def test_a_change_after_backup_returns_to_cancel_before_any_removal(self):
        text = self.backup_before_removal(extra=lambda entry: entry.update(payload_bytes=200 * G), answer="Cancel")
        self.assertIn("Review the new removal plan", text)
        self.assertIn("400 GiB", text)
        self.assertIn("Its archive stays, verified", text.split("Review the new removal plan.", 1)[1])
        self.assertEqual(self.menus()[4], ["Free up space", "Cancel", "Go ahead"])
        self.assertEqual(self.default_log.read_text().splitlines()[2:5], ["Free up space\t0"] * 3)

    def test_first_backup_preview_cannot_switch_folders_before_removal(self):
        wrong = home("n0", path="/fixture/other")
        self.fixture("archive-plan", envelope({"kind": "pulsar-archive-plan", "home": wrong,
                                               "archive_root": str(self.archive), "snapshot_manifest_id": MODEL}))
        text = self.storage("free", "0", "Back up first, then remove…", "Cancel", "Back")
        self.assertEqual(self.ran(), [])
        self.assertIn("original folder changed", text)
        self.assertEqual(self.menus()[2], ["Free up space", "Cancel"])

    def test_delayed_removal_rechecks_the_original_folder_after_backup(self):
        ui = self.root / "scripts/ui.sh"
        ui.write_text((ROOT / "scripts/ui.sh").read_text() + ui.read_text())
        self.storage_destination("free")
        original = home("n0")
        record = dict(archived(0), root=str(self.archive))
        model = entry(MODEL, "org/model", [original], specs=[SPEC])
        self.fixture("files", envelope(files([model])))
        self.fixture("files", envelope(files([dict(model, archive=record)])), nth=3)
        self.fixture("archive-plan", envelope({"kind": "pulsar-archive-plan", "home": original,
                                               "archive_root": str(self.archive), "snapshot_manifest_id": MODEL}))
        removal = {"kind": "pulsar-home-removal-plan", "eligible": True, "snapshot_manifest_id": MODEL,
                   "home": original, "blockers": []}
        self.fixture("remove-plan", envelope(removal))
        replacement = home("n0", hub_path="/fixture/new", path="/fixture/new/files")
        self.fixture("remove-plan", envelope(dict(removal, home=replacement)), nth=2)
        answers = ["0", "Back up first, then remove…", "Back up, then remove model files", "Continue"]
        result = self.run_menu(answers, "--storage", PULSAR_MENU_PARENT="Home › Storage", **self.with_archive())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [f"model archive create {SPEC} --yes"])
        self.assertIn("original folder changed", self.text(result))

    def test_removing_from_the_cluster_without_an_archive_can_back_it_up_first(self):
        record = dict(archived(), root=str(self.archive))
        self.fixture("files", envelope(files([ready_model(archive=record)])), nth=2)
        self.fixture("archive-plan", envelope({"kind": "pulsar-archive-plan", "home": home("n0"),
                                               "archive_root": str(self.archive), "snapshot_manifest_id": MODEL}))
        self.fixture("remove-plan", envelope({"kind": "pulsar-home-removal-plan", "eligible": True,
                                              "snapshot_manifest_id": MODEL, "home": home("n0"), "blockers": []}))
        result = self.run_menu(["Free up space…", "Remove org/model from the cluster: frees 636 GiB",
                                "Back it up first, then remove it", "Go ahead", "Continue", "Back", "Back"],
                               **self.with_archive())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[2], ["Free up space", "Cancel", "Go ahead", "Back it up first, then remove it"])
        self.assertEqual(self.menus()[3], ["Free up space", "Cancel", "Go ahead"])
        text = self.text(result)
        self.assertIn("It has no verified archive, so getting it back means downloading it again (212 GiB).", text)
        self.assertIn("1. Copy the model files from its home on spark-1 into the archive (212 GiB). An archive "
                      "already there is verified, never replaced.", text)
        self.assertEqual(self.ran(), [f"model archive create {SPEC} --yes", f"model purge {SPEC} --yes",
                                      f"model remove {SPEC} --yes"])
        commands = self.commands()
        start = commands.index(f"model archive create {SPEC} --yes")
        self.assertEqual(commands[start + 1:start + 3], SCAN)
        self.assertLess(start + 2, commands.index(f"model purge {SPEC} --yes"))
        # Remove home's own preview runs only at its turn, after Purge.
        self.assertEqual(self.commands().count(f"model remove {SPEC} --plan --json"), 1)
        commands_shown = " ".join(result.stdout.replace("\\\n", "").split())
        self.assertIn(f"Same as: ./pulsar model archive create {SPEC[:12]} --yes ./pulsar model purge {SPEC} "
                      f"--yes ./pulsar model remove {SPEC} --yes", commands_shown)
        self.assert_plain_choices()

    def test_a_preview_that_reads_stdin_does_not_take_the_previews_after_it(self):
        # ssh to a remote node reads its standard input; the plan's later previews still run.
        self.fixture("archive-plan", envelope({"kind": "pulsar-archive-plan", "home": home("n0"),
                                               "archive_root": str(self.archive), "snapshot_manifest_id": MODEL}))
        self.fixture("remove-plan", envelope({"kind": "pulsar-home-removal-plan", "eligible": True,
                                              "snapshot_manifest_id": MODEL, "home": home("n0"), "blockers": []}))
        answers = ["Free up space…", "Remove org/model from the cluster: frees 636 GiB",
                   "Back it up first, then remove it", "Cancel", "Back", "Back"]
        expected = self.run_menu(answers, **self.with_archive())
        self.assertEqual(expected.returncode, 0, expected.stderr)
        previews = [command for command in self.commands() if command.endswith("--plan --json")]
        self.assertGreater(len(previews), 1, self.commands())
        self.log.unlink()
        self.answers.with_suffix(".n").unlink(missing_ok=True)
        for path in self.fixtures.glob("*.count"):
            path.unlink()
        # Backing it up first previews the archive, then the purge, before the plan shows.
        self.assertLess(previews.index(f"model archive create {SPEC} --plan --json"),
                        previews.index(f"model purge {SPEC} --plan --json", 1))
        (self.fixtures / "archive-plan.reads-stdin").touch()
        result = self.run_menu(answers, **self.with_archive())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([command for command in self.commands() if command.endswith("--plan --json")], previews)

    def test_a_step_whose_own_preview_deletes_more_stops_before_it_changes_anything(self):
        self.fixture("purge-plan", purge_plan("n0", "n1", "n2"), nth=2)
        result = self.run_menu(["Free up space…", "Remove org/model from spark-2 and spark-3: frees 424 GiB",
                                "Go ahead", "Continue", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [])
        self.assertIn("✗ Step 1 did not run: it would also delete copies on spark-1. Pulsar stopped before it, so it "
                      "can ask again.", self.text(result))

    def test_same_paths_with_replaced_records_need_a_new_review(self):
        changed = purge_plan("n1", "n2")
        changed["result"]["plan"]["views"][1]["verification"] = {"files": {"weights": [4, 5]}}
        self.fixture("purge-plan", changed, nth=2)
        result = self.run_menu(["Free up space…", "Remove org/model from spark-2 and spark-3: frees 424 GiB",
                                "Go ahead", "Continue", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [])
        self.assertIn("Step 1 did not run: the storage records changed after review", self.text(result))

    def test_an_added_copy_on_an_approved_machine_blocks_the_run(self):
        extra = purge_preview(("n0", "release-binding"), ("n1", "remove-copy"), ("n2", "remove-copy"),
                              ("n2", "remove-copy"))
        extra["result"]["plan"]["views"][-1].update(snapshot_manifest_id=DRAFT, hub_path="/fixture/draft/n2")
        self.fixture("purge-plan", extra, nth=2)
        result = self.run_menu(["Free up space…", "Remove org/model from spark-2 and spark-3: frees 424 GiB",
                                "Go ahead", "Continue", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [])
        self.assertIn("Step 1 did not run: the serving copies or their use by other recipes changed", self.text(result))

    def test_clear_does_not_run_when_a_different_unfinished_copy_has_replaced_the_first(self):
        stage = {"path": "/fixture/views/.pending-a", "kind": "incomplete", "preparation_spec_id": SPEC,
                 "preparation_snapshot_manifest_id": MODEL, "container_references": []}
        self.fixture("files", envelope(files([], nodes=[node("n0", "spark-1", unfinished=[stage])])))
        for index, path in enumerate((stage["path"], "/fixture/views/.pending-b"), 1):
            preview = purge_preview()
            preview["result"]["incomplete_preparations"] = [
                {"node_id": "n0", "stage": path, "spec_id": SPEC, "snapshot_manifest_id": MODEL}]
            self.fixture("purge-plan", preview, nth=index)
        result = self.run_menu(["Free up space…", "Clear 1 unfinished copy of org/model on spark-1: "
                                "space to recover is unknown", "Go ahead", "Continue", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [])
        self.assertIn("Step 1 did not run: the unfinished copies changed", self.text(result))

    def test_removing_a_model_whose_copy_two_recipes_share_runs_through_to_its_home(self):
        self.entries(recipe(), recipe(OTHER, "org/model", MODEL, nodes=2, engine_args=["--max-model-len", "8192"]))
        self.fixture("files", envelope(files([entry(MODEL, "org/model", [
            home("n0", binding(), binding(OTHER)), location("n1", "prepared", binding(), binding(OTHER))],
            specs=[SPEC, OTHER])])))
        # While both recipes use the copy, each one's Purge only releases it. The fourth preview is the
        # second recipe's own at its turn, after the first Purge ran: the copy is then its alone to delete.
        both = (("n0", "release-binding"), ("n1", "release-binding"))
        self.fixture("purge-plan", purge_preview(*both, shared=True))
        self.fixture("purge-plan", purge_preview(*both, spec=OTHER, shared=True), nth=2)
        self.fixture("purge-plan", purge_preview(("n0", "release-binding"), ("n1", "remove-copy"), spec=OTHER), nth=4)
        self.fixture("remove-plan", envelope({"kind": "pulsar-home-removal-plan", "eligible": True,
                                              "snapshot_manifest_id": MODEL, "home": home("n0"), "blockers": []}))
        result = self.run_menu(["Free up space…", "Remove org/model from the cluster: frees at least 212 GiB",
                                "Go ahead", "Continue", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        text = self.text(result)
        self.assertIn("1. Release the copies of org/model (3 machines); their files stay for the steps after it, and "
                      "this step deletes none.", text)
        self.assertIn("2. Delete the copies of org/model (2 machines) on spark-2 (212 GiB).", text)
        self.assertEqual(self.ran(), [f"model purge {SPEC} --yes", f"model purge {OTHER} --yes",
                                      f"model remove {SPEC} --yes"])
        self.assertIn("✓ Done: org/model is removed from the cluster.", text)
        self.assert_plain_choices()

    def test_a_kept_model_offers_only_to_stop_keeping_it_which_is_its_own_plan(self):
        self.fixture("files", envelope(files([ready_model(pinned=True)])))
        result = self.run_menu(["Free up space…", "Stop keeping org/model", "Go ahead", "Continue", "Back",
                                "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[1], ["Free up space", "Stop keeping org/model", "Back"])
        self.assertIn("org/model is kept on spark-1, spark-2 and spark-3, so Free up space… does not offer it.",
                      self.text(result))
        # Unpinning is the operator's own choice and plan; nothing is purged with it.
        self.assertEqual(self.ran(), [f"model unpin {SPEC} --yes"])

    def test_failed_move_choices_cannot_select_a_recipe_or_open_a_plan(self):
        self.entries(recipe(OTHER, nodes=1), recipe(nodes=1))
        self.fixture("files", envelope(files([entry(MODEL, "org/model", [home("n0")], specs=[OTHER, SPEC])])))
        result = self.run_menu([MOVE, "Move org/model from spark-1", "spark-3 (1.80 TiB free after its reserve)",
                                "Back", "Back", "Back"], FAIL_READ="move-recipes", FAIL_OUTPUT="partial",
                               **self.fail_plan_read())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Which recipe should move the files?", [page[0] for page in self.menus()])
        self.assertEqual(self.commands(), SCAN)

    def test_a_shared_move_asks_for_the_recipe_and_preserves_the_destination_on_back(self):
        self.entries(recipe(OTHER, nodes=1), recipe(nodes=1))
        self.fixture("files", envelope(files([entry(MODEL, "org/model", [home("n0")], specs=[OTHER, SPEC])])))
        self.fixture("move-plan", envelope({"kind": "pulsar-home-move-plan", "source_node": "n0",
                                            "snapshot_manifest_id": MODEL, "destination_node": "n2",
                                            "transfer_route": "direct-ssh-roce"}))
        destination = "spark-3 (1.80 TiB free after its reserve)"
        selected = f"org/model (recipe 1 of 2) · {OTHER[:12]}"
        result = self.run_menu([MOVE, "Move org/model from spark-1", destination, "Back", destination,
                                selected, "Cancel", selected, "Go ahead", "Continue", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [f"model move {OTHER} --node spark-3 --yes"])
        menus = [page for page in self.menus() if page[0] == "Which recipe should move the files?"]
        self.assertEqual(len(menus), 3)
        self.assertIn(SPEC[:12], menus[0][1])
        self.assertIn(OTHER[:12], menus[0][2])
        self.assertIn("Which machine should keep the files?\t1", self.default_log.read_text())
        self.assertIn("Which recipe should move the files?\t1", self.default_log.read_text())
        self.assertEqual(self.commands().count("model files --json"), 2)

    def test_moving_a_home_off_a_node_past_its_reserve_is_a_named_step(self):
        self.entries(recipe(OTHER, "org/other", OTHER_FILES, home_node="n0", nodes=1))
        self.fixture("files", envelope(files([entry(OTHER_FILES, "org/other", [home("n0")], 60 * G, specs=[OTHER])])))
        self.fixture("budget", envelope(budget(short=("n0",))))
        self.fixture("move-plan", envelope({"kind": "pulsar-home-move-plan", "source_node": "n0",
                                            "snapshot_manifest_id": OTHER_FILES,
                                            "destination_node": "n1", "transfer_route": "direct-ssh-roce"}))
        result = self.run_menu(["Free up space…", "1", "Go ahead", "Continue", "Back", "Back"], COLUMNS="60")
        self.assertEqual(result.returncode, 0, result.stderr)
        # Removing it frees as much, so it comes first; at 60 columns the move's label is a card of lines.
        menu = self.menus()[1]
        self.assertEqual(menu[1], "Remove org/other from the cluster: frees 60.0 GiB")
        card = menu[2:menu.index("Back")]
        self.assertGreater(len(card), 1)
        self.assertTrue(all(len(line) <= 60 for line in card), card)
        self.assertEqual(" ".join(" ".join(card).split()),
                         "Move the files of org/other from spark-1 to spark-2: frees 60.0 GiB on spark-1")
        self.assertEqual(self.ran(), [f"model move {OTHER} --node spark-2 --yes"])
        self.assertIn("Nothing is lost: the files on spark-1 are deleted only after the copy on spark-2 verifies.",
                      self.text(result))


class FilesWithNoRecipe(Menu):
    """A home no recipe uses, as Download a model that has no recipe yet… leaves it: the page reaches
    it with the manifest file that download saved."""

    def setUp(self):
        super().setUp()
        from release_spec import build_snapshot_manifest
        manifest = build_snapshot_manifest(model_id="new/model", snapshot_revision="c" * 40, files=[
            {"path": "weights.bin", "size": 3, "sha256": "b" * 64}])
        self.files_id = manifest["manifest_id"]
        self.manifest = self.root / ".pulsar" / "manifests" / "new" / "model@cccccccccccc.json"
        # As on the download and recovery paths, .pulsar must be private.
        ensure_directory(self.manifest.parent)
        self.manifest.write_text(json.dumps(manifest))
        self.scan()
        for key, kind in (("remove-plan", "pulsar-home-removal-plan"), ("archive-plan", "pulsar-archive-plan")):
            self.fixture(key, envelope({"kind": kind, "snapshot_manifest_id": self.files_id,
                                        **({"archive_root": str(self.archive)} if key == "archive-plan" else {}),
                                        "home": home("n1"), "eligible": True, "blockers": []}))

    def scan(self, archive=None):
        self.fixture("files", envelope(files([ready_model(), entry(self.files_id, "new/model", [home("n1")], 100 * G,
                                                                   archive=archive)])))

    def test_storage_uses_the_saved_manifest_to_move_files_without_a_recipe(self):
        self.fixture("move-plan", envelope({"kind": "pulsar-home-move-plan", "snapshot_manifest_id": self.files_id,
                                            "source_node": "n1", "destination_node": "n2",
                                            "transfer_route": "controller-stream-relay"}))
        self.storage("move", "Move new/model @ cccccccc from spark-2", "spark-3 (1.80 TiB free after its reserve)",
                     "Move model files", "Continue", "Back")
        self.assert_storage_step(f"model move --manifest {self.manifest} --node spark-3")

    def test_storage_backs_up_and_verifies_the_same_manifest_without_a_recipe(self):
        self.storage("archives", "Back up a model…", "Back up new/model @ cccccccc", "Create backup",
                     "Continue", "Back", "Back")
        self.assert_storage_step(f"model archive create --manifest {self.manifest}")
        self.scan(archive={"verified": True, "verified_at": "2020-01-01T00:00:00Z", "root": str(self.archive),
                           "snapshot_manifest_id": self.files_id})
        self.again()
        self.storage("archives", "Verify backups…", "Verify backup of new/model @ cccccccc", "Verify backup",
                     "Continue", "Back", "Back")
        self.assertEqual(self.commands(), SCAN + [f"model archive verify --manifest {self.manifest}"] + SCAN)

    def check_storage_archive_setup(self):
        ui = self.root / "scripts/ui.sh"
        ui.write_text("unset PULSAR_COLD_ROOT\n" + (ROOT / "scripts/ui.sh").read_text() + ui.read_text())
        self.storage_destination("free")
        choice = "Remove new/model @ cccccccc from the cluster: frees 100 GiB"
        result = self.run_menu([choice, "Back up first, then remove…", "Set archive location…",
                                "Set archive location", str(self.archive), "yes", "Back", "enter", "Back"],
                               "--storage", PULSAR_MENU_PARENT="Home › Storage", **self.use_archive_editor())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(str(self.archive), (self.root / ".env").read_text())
        remove = f"model remove --manifest {self.manifest} --plan --json"
        archive = f"model archive create --manifest {self.manifest} --plan --json"
        self.assertEqual(self.commands(), SCAN + [remove] + SCAN + [archive, remove])
        self.assertEqual(self.menus()[-2], ["Free up space", "Cancel", "Back up, then remove model files"])
        self.assertEqual(self.menus()[-1], self.menus()[0])
        self.assertEqual(self.ran(), [])
        return self.text(result)

    def test_storage_rechecks_the_selected_manifest_after_archive_setup_without_removing_files(self):
        text = self.check_storage_archive_setup()
        self.assertIn("Choose Back up first, then remove… to set the archive location.", text)

    def test_storage_rechecks_a_receipt_at_the_newly_available_location(self):
        (self.root / ".env").write_text(f"PULSAR_COLD_ROOT={self.root / 'unavailable'}\n")
        self.scan(dict(archived(manifest=self.files_id), root=str(self.archive)))
        self.assertNotIn("removal or backup choices changed", self.check_storage_archive_setup())

    def test_local_list_limits_a_download_to_manifest_operations(self):
        ui = self.root / "scripts/ui.sh"
        ui.write_text((ROOT / "scripts/ui.sh").read_text() + ui.read_text())
        result = self.run_menu(["1", "Files and locations", "Free up space…", "0", "Cancel", "Back", "Back"],
                               "--local", PULSAR_MENU_PARENT="Home › Models", **self.with_archive())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[1], ["Manage model", "Files and locations", "Move files…",
                                           "Create backup…", "Free up space…", "Back"])
        self.assertIn(["Free up space", "Cancel", "Remove files without a recipe",
                       "Back up first, then remove…"], self.menus())
        self.assertNotIn("Pulsar has no cleanup", result.stdout)
        self.assertEqual(self.commands(), SCAN + [f"model remove --manifest {self.manifest} --plan --json"])
        self.assertEqual(self.ran(), [])

    def test_a_mismatched_revision_cannot_use_the_manifest(self):
        ui = self.root / "scripts/ui.sh"
        ui.write_text((ROOT / "scripts/ui.sh").read_text() + ui.read_text())
        data = entry(self.files_id, "new/model", [home("n1")])
        data["model_commit"] = "c" * 39 + "d"
        self.fixture("files", envelope(files([data])))
        result = self.run_menu(["enter", "Back", "Back"], "--local", PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("same revision to the same machine", self.text(result))
        self.assertEqual(self.menus()[1], ["Manage model", "Files and locations", "Back"])
        self.assertEqual(self.commands(), SCAN)

    REMOVE = "Remove new/model @ cccccccc from the cluster: frees 100 GiB"

    def test_free_up_space_removes_it_through_its_manifest_after_backing_it_up_when_asked(self):
        record = dict(archived(), snapshot_manifest_id=self.files_id, root=str(self.archive))
        self.fixture("files", envelope(files([ready_model(), entry(self.files_id, "new/model", [home("n1")], 100 * G,
                                                                   archive=record)])), nth=2)
        result = self.run_menu(["Free up space…", self.REMOVE, "Back it up first, then remove it", "Go ahead",
                                "Continue", "Back", "Back"], **self.with_archive())
        self.assertEqual(result.returncode, 0, result.stderr)
        text = self.text(result)
        self.assertIn("new/model @ cccccccc · 100 GiB on spark-2 · no recipe in this catalog uses these files · no "
                      "archive recorded", text)
        # The plan starts on Cancel; backing it up first is a choice of its own, never a default.
        self.assertEqual(self.menus()[2], ["Free up space", "Cancel", "Go ahead", "Back it up first, then remove it"])
        self.assertEqual(self.menus()[3], ["Free up space", "Cancel", "Go ahead"])
        self.assertIn("Free up space\t0", self.default_log.read_text())
        self.assertIn("Remove new/model @ cccccccc from the cluster Pulsar will:", text)
        self.assertIn("1. Copy the files of new/model @ cccccccc from its home on spark-2 into the archive (100 GiB).",
                      text)
        self.assertIn("2. Delete the home of new/model @ cccccccc on spark-2 (100 GiB)", text)
        self.assertEqual(self.ran(), [f"model archive create --manifest {self.manifest} --yes",
                                      f"model remove --manifest {self.manifest} --yes"])
        # Each step's own preview ran with the same file: for the first plan, for the plan that
        # backs it up first, and again when each step's turn came.
        archive, remove = (f"model archive create --manifest {self.manifest} --plan --json",
                           f"model remove --manifest {self.manifest} --plan --json")
        self.assertEqual([line for line in self.commands() if "--plan --json" in line],
                         [remove, archive, remove, archive, remove])
        self.assertIn("✓ Done: new/model @ cccccccc is removed from the cluster.", text)
        # A long command breaks between its arguments, never inside the path.
        self.assertIn("Same as: ./pulsar model archive create", text)
        self.assertEqual(text.count(f"--manifest {self.manifest}"), 2)
        self.assert_plain_choices()
        self.assert_no_unapproved_authority()

    def test_a_manifest_file_that_names_other_files_at_the_preview_stops_the_plan(self):
        self.fixture("remove-plan", envelope({"kind": "pulsar-home-removal-plan", "snapshot_manifest_id": "o" * 64,
                                              "home": {"node_id": "n1"}, "eligible": True, "blockers": []}))
        result = self.run_menu(["Free up space…", self.REMOVE, "Cancel", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[2], ["Free up space", "Cancel"])
        self.assertIn("Blocked: Step 1 cannot run as planned: its manifest file names other files now than when the "
                      "plan was made.", self.text(result))
        self.assertEqual(self.ran(), [])

    def test_a_manifest_file_that_changes_before_its_step_runs_stops_before_anything_is_deleted(self):
        self.fixture("remove-plan", envelope({"kind": "pulsar-home-removal-plan", "snapshot_manifest_id": "o" * 64,
                                              "home": {"node_id": "n1"}, "eligible": True, "blockers": []}), nth=2)
        result = self.run_menu(["Free up space…", self.REMOVE, "Go ahead", "Continue", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("✗ Step 1 did not run: its manifest file names other files now than when the plan was made.",
                      self.text(result))
        self.assertEqual(self.ran(), [])

    def test_without_the_saved_file_nothing_is_offered_for_it(self):
        self.manifest.unlink()
        result = self.run_menu(["Free up space…", "Back", "Back"], **self.with_archive())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(self.REMOVE, self.menus()[1])
        self.assertIn("their manifest, the list of the files and their hashes, is not saved in this checkout, so this "
                      "page does not remove them.", self.text(result))
        self.assertEqual(self.ran(), [])

    def test_back_up_and_check_reach_it_by_the_same_file(self):
        result = self.run_menu([BACKUP, "Back up new/model @ cccccccc", "Go ahead", "Continue", "Back", "Back"],
                               **self.with_archive())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Back up org/model", self.menus()[1])
        self.assertEqual(self.ran(), [f"model archive create --manifest {self.manifest} --yes"])
        self.assertIn("✓ Done: new/model @ cccccccc is backed up.", self.text(result))
        self.scan(archive={"verified": True, "verified_at": "2020-01-01T00:00:00Z", "root": str(self.archive),
                           "snapshot_manifest_id": self.files_id})
        self.again()
        result = self.run_menu([CHECK, "Check the archive of new/model @ cccccccc", "Go ahead", "Continue", "Back",
                                "Back"], **self.with_archive())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [f"model archive verify --manifest {self.manifest}"])
        self.assertIn("✓ Done: the archive of new/model @ cccccccc matched its expected file hashes.",
                      self.text(result))
        self.assert_plain_choices()

    def test_move_a_model_asks_the_node_and_runs_the_move_the_operator_named(self):
        self.fixture("move-plan", envelope({"kind": "pulsar-home-move-plan", "snapshot_manifest_id": self.files_id,
                                            "source_node": "n1", "destination_node": "n2",
                                            "transfer_route": "controller-stream-relay"}))
        result = self.run_menu([MOVE, "Move new/model @ cccccccc from spark-2",
                                "spark-3 (1.80 TiB free after its reserve)", "Go ahead", "Continue", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        text = self.text(result)
        # org/model has copies that depend on its home, so it is named with why it stays, not offered.
        self.assertEqual(self.menus()[1], ["Move a model to another node", "Move new/model @ cccccccc from spark-2",
                                           "Back"])
        self.assertIn("org/model (212 GiB) stays on spark-1: its copies on spark-1, spark-2 and spark-3 depend on it",
                      text)
        self.assertEqual(self.menus()[2], ["Which machine should keep the files?",
                                           "spark-1 (1.80 TiB free after its reserve)",
                                           "spark-3 (1.80 TiB free after its reserve)", "Back"])
        self.assertEqual(self.menus()[3], ["Move a model to another node", "Cancel", "Go ahead"])
        self.assertIn("Move a model to another node\t0", self.default_log.read_text())
        self.assertEqual(self.ran(), [f"model move --manifest {self.manifest} --node spark-3 --yes"])
        self.assertIn("✓ Done: the files of new/model @ cccccccc are on spark-3.", text)
        self.assert_plain_choices()
        self.assert_no_unapproved_authority()

    def test_move_rechecks_destination_reuse_before_dispatch(self):
        move = {"kind": "pulsar-home-move-plan", "snapshot_manifest_id": self.files_id, "source_node": "n1",
                "destination_node": "n2", "transfer_route": "controller-stream-relay"}
        self.fixture("move-plan", envelope(move))
        self.fixture("move-plan", envelope({**move, "destination_present": True}), nth=2)
        result = self.run_menu([MOVE, "Move new/model @ cccccccc from spark-2",
                                "spark-3 (1.80 TiB free after its reserve)", "Go ahead", "Continue", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [])
        self.assertIn("Step 1 did not run: the storage records changed after review", self.text(result))

    def test_move_a_model_runs_nothing_on_back_or_cancel(self):
        for answers in ([MOVE, "Back", "Back"],
                        [MOVE, "Move new/model @ cccccccc from spark-2", "Back", "Back", "Back"],
                        [MOVE, "Move new/model @ cccccccc from spark-2", "esc", "Back", "Back"],
                        [MOVE, "Move new/model @ cccccccc from spark-2", "spark-1 (1.80 TiB free after its reserve)",
                         "Cancel", "Back", "Back"]):
            with self.subTest(answers=answers):
                self.again()
                result = self.run_menu(answers)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.ran(), [])
                # No move is previewed before the operator names the node.
                self.assertEqual([line for line in self.commands() if line.startswith("model move")],
                                 [] if answers[-3] != "Cancel" else
                                 [f"model move --manifest {self.manifest} --node spark-1 --plan --json"])

    def test_it_moves_off_a_node_past_its_reserve_by_the_same_file(self):
        self.fixture("budget", envelope(budget(short=("n1",))))
        self.fixture("move-plan", envelope({"kind": "pulsar-home-move-plan", "snapshot_manifest_id": self.files_id,
                                            "source_node": "n1", "destination_node": "n0",
                                            "transfer_route": "direct-ssh-roce"}))
        move = "Move the files of new/model @ cccccccc from spark-2 to spark-1: frees 100 GiB on spark-2"
        # At 80 columns the label is a card of two lines, chosen by its place.
        result = self.run_menu(["Free up space…", "2", "Go ahead", "Continue", "Back", "Back"])
        self.assertEqual(" ".join(" ".join(self.menus()[1][3:5]).split()), move)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [f"model move --manifest {self.manifest} --node spark-1 --yes"])
        self.assertIn("✓ Done: the files of new/model @ cccccccc are on spark-1.", self.text(result))


class Intents(Menu):
    def test_storage_moves_the_selected_recipe_to_the_chosen_machine(self):
        self.entries(recipe(nodes=1))
        self.fixture("files", envelope(files([entry(MODEL, "org/model", [home("n0")], specs=[SPEC])])))
        self.fixture("move-plan", envelope({"kind": "pulsar-home-move-plan", "source_node": "n0",
                                            "snapshot_manifest_id": MODEL, "destination_node": "n2",
                                            "transfer_route": "direct-ssh-roce"}))
        self.storage("move", "Move org/model from spark-1", "spark-3 (1.80 TiB free after its reserve)",
                     "Move model files", "Continue", "Back")
        self.assert_storage_step(f"model move {SPEC} --node spark-3")

    def test_storage_creates_and_verifies_the_selected_recipe_backup(self):
        self.fixture("archive-plan", envelope({"kind": "pulsar-archive-plan", "home": home("n0"),
                                               "archive_root": str(self.archive), "snapshot_manifest_id": MODEL}))
        self.storage("archives", "Back up a model…", "Back up org/model", "Create backup", "Continue", "Back", "Back")
        self.assert_storage_step(f"model archive create {SPEC}")
        self.entries(recipe(archive=dict(archived(), root=str(self.archive))))
        self.again()
        text = self.storage("archives", "Verify backups…", "Verify backups of org/model", "Verify backup",
                            "Continue", "Back", "Back")
        self.assertIn("every backup of org/model matched its expected file hashes", text)
        self.assertEqual(self.commands(), SCAN + [f"model archive verify {SPEC}"] + SCAN)

    def test_storage_opens_the_shared_archive_editor_and_back_saves_nothing(self):
        self.storage("archives", "Archive location…", "Back", "Back", **self.use_archive_editor())
        self.assertEqual(self.menus()[1][0], "Archive storage")
        self.assertEqual(self.menus()[2], self.menus()[0])
        self.assertEqual(self.commands(), SCAN * 2)
        self.assertFalse((self.root / ".env").exists())

    def test_keep_a_model_ready_is_pin_by_that_name(self):
        result = self.run_menu(["Keep a model on the cluster…", "Keep org/model on the cluster", "Go ahead", "Continue", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[1], ["Keep a model on the cluster", "Keep org/model on the cluster", "Back"])
        self.assertEqual(self.menus()[2], ["Keep a model on the cluster", "Cancel", "Go ahead"])
        text = self.text(result)
        self.assertIn("Pulsar marks them as kept (pins them), so Free up space… never offers them and Purge refuses "
                      "them until you stop keeping it.", text)
        self.assertEqual(self.ran(), [f"model pin {SPEC} --yes"])
        self.assertIn(f"Same as: ./pulsar model pin {SPEC[:12]} --yes", text)
        self.assert_plain_choices()

    def test_backup_stops_when_the_file_set_or_archive_location_changes(self):
        current = {"kind": "pulsar-archive-plan", "home": home("n0"), "archive_action": "verify",
                   "archive_root": str(self.archive), "snapshot_manifest_id": MODEL}
        self.fixture("archive-plan", envelope(current))
        for change in ({"snapshot_manifest_id": DRAFT}, {"archive_root": str(self.root / "another")},
                       {"archive_action": "copy"}):
            self.fixture("archive-plan", envelope({**current, **change}), nth=2)
            result = self.run_menu(["Back up a model to the archive…", "Back up org/model", "Go ahead", "Continue",
                                    "Back", "Back"], **self.with_archive())
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Step 1 did not run", self.text(result))
            self.assertEqual(self.ran(), [])
            self.again()

    def test_back_up_a_model_covers_both_of_its_snapshots_in_one_plan(self):
        member = {"model_id": "org/model", "model_commit": "c" * 40, "archive": None}
        self.entries(recipe(snapshots={
            "target": {**member, "snapshot_manifest_id": MODEL, "home": {"node_id": "n0"}},
            "draft": {**member, "model_id": "org/draft", "snapshot_manifest_id": DRAFT, "home": {"node_id": "n1"}}}))
        self.fixture("files", envelope(files([ready_model(), entry(DRAFT, "org/draft", [home("n1", binding())], 4 * G,
                                                                    specs=[SPEC])])))
        for index, (manifest, host) in enumerate([(MODEL, "n0"), (DRAFT, "n1")] * 2, 1):
            self.fixture("archive-plan", envelope({"kind": "pulsar-archive-plan", "home": home(host),
                                                   "archive_root": str(self.archive), "snapshot_manifest_id": manifest}),
                         nth=index)
        result = self.run_menu(["Back up a model to the archive…", "Back up org/model", "Go ahead", "Continue", "Back", "Back"],
                               **self.with_archive())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [f"model archive create {SPEC} --snapshot target --yes",
                                      f"model archive create {SPEC} --snapshot draft --yes"])
        text = self.text(result)
        self.assertIn("2. Copy the files of org/draft (a model it also loads) from its home on spark-2 into the "
                      "archive (4.00 GiB).", text)
        self.assertIn("✓ Done: org/model is backed up.", text)
        self.assertIn(f"Spec [{SPEC[:12]}]", text)
        self.assertIn("target · org/model", text)
        self.assertIn("draft · org/draft", text)
        self.assert_plain_choices()

    def test_check_the_archives_runs_verify_with_nothing_to_preview(self):
        self.entries(recipe(archive=dict(archived(), root=str(self.archive))))
        result = self.run_menu(["Check the archive copies…", "Check the archives of org/model", "Go ahead", "Continue",
                                "Back", "Back"], **self.with_archive())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [f"model archive verify {SPEC}"])
        self.assertNotIn("model archive verify --plan", " ".join(self.commands()))
        self.assertIn("✓ Done: every archive of org/model matched its expected file hashes.", self.text(result))

    def test_get_a_model_ready_opens_the_serve_plan_without_start_and_reuses_the_scan_on_back(self):
        result = self.run_menu(["Get a model with a recipe ready to serve…", "Back", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[1][0], "Get a model ready")
        self.assertEqual(self.menus()[2], PAGE)
        self.assertEqual(self.commands().count("model files --json"), 1)


class LookForFiles(Menu):
    def register(self, *answers, **extra):
        from tests.test_serve_menu import UI_DOUBLE
        ui = self.root / "scripts/ui.sh"
        ui.write_text((ROOT / "scripts/ui.sh").read_text() + UI_DOUBLE)
        return self.run_menu(answers, "--register", PULSAR_MENU_PARENT="Home › Models", **extra)

    def shared_original(self):
        self.entries(*(recipe(spec, home_node=None, snapshot_revision="c" * 40) for spec in (SPEC, OTHER)))
        folder = found_home("n0")
        page = entry(MODEL, "org/model", [folder], specs=[SPEC, OTHER])
        self.fixture("files", envelope(files([page])))
        self.fixture("files", envelope(files([{**page, "locations": [{**folder, "registered_home": True}]}])), nth=2)
        self.fixture("acquire-plan", envelope({"kind": "pulsar-acquisition-plan", "action": "reuse",
                                               "manifest": {"manifest_id": MODEL},
                                               "home": {"node_id": "n0", "hub_path": folder["hub_path"],
                                                        "snapshot_manifest_id": MODEL}}))

    def test_storage_registers_unregistered_files_only_for_the_chosen_recipe(self):
        self.shared_original()
        self.storage("find", "1", "Register existing files", "Back")
        self.assertEqual(len(self.menus()), 3)
        self.assertIn(OTHER[:8], self.menus()[0][2])
        self.assertEqual(self.menus()[1], ["Review unregistered files", "Cancel", "Register existing files"])
        self.assert_storage_step(f"model acquire {OTHER} --node spark-1")

    def test_registration_asks_before_choosing_a_recipe_and_returns_to_the_verified_model(self):
        self.shared_original()
        pulsar = self.root / "pulsar"
        pulsar.write_text(pulsar.read_text().replace(
            "key=acquire-plan ;;", 'key=acquire-plan; echo "${_PULSAR_STORAGE_REVIEW:-}" >> "$TMPDIR/preview" ;;'))
        result = self.register("1", "Register existing files", "Review registered files…", "Back")
        self.assertEqual((self.root / "preview").read_text().splitlines(), ["reuse:preview", "reuse:preview"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[0][0], "Register files for which recipe?")
        self.assertIn(OTHER[:8], self.menus()[0][2])
        self.assertEqual(self.menus()[1], ["Register existing model files", "Cancel", "Register existing files"])
        self.assertEqual(self.menus()[-1][0], "Manage model")
        preview = f"model acquire {OTHER} --node spark-1 --plan --json"
        self.assertEqual(self.commands(), SCAN + [preview, preview, f"model acquire {OTHER} --node spark-1 --yes"] + SCAN)
        self.assertIn("No download, copy, replacement or deletion is allowed.", self.text(result))
        self.assert_plain_choices()

    def test_interrupted_registration_result_does_not_open_another_model(self):
        self.shared_original()
        result = self.register("1", "Register existing files", "Review registered files…", FAIL_READ="registered-files",
                               FAIL_READ_RC="130", FAIL_OUTPUT="partial", **self.fail_plan_read())
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(self.ran(), [f"model acquire {OTHER} --node spark-1 --yes"])
        self.assertEqual(self.menus()[-1][0], "Registration complete")

    def test_failed_file_scan_after_registration_cannot_select_a_model(self):
        self.shared_original()
        self.fixture("files", nth=2, rc=2)
        result = self.register("1", "1", "Review registered files…", "Continue")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("could not confirm the registered files", self.text(result))
        self.assertNotIn("Manage model", [menu[0] for menu in self.menus()])
        self.assertEqual(self.ran(), [f"model acquire {OTHER} --node spark-1 --yes"])
        self.assertEqual(self.commands()[-1], "model files --json")

    def test_registration_keeps_cancel_first_and_blocks_a_changed_folder(self):
        self.shared_original()
        result = self.register("0", "enter")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), SCAN + [f"model acquire {SPEC} --node spark-1 --plan --json"])
        self.again()
        self.fixture("acquire-plan", envelope({"kind": "pulsar-acquisition-plan", "action": "reuse",
                                               "manifest": {"manifest_id": MODEL},
                                               "home": {"node_id": "n0", "hub_path": "/another",
                                                        "snapshot_manifest_id": MODEL}}), nth=2)
        result = self.register("0", "Register existing files", "Continue")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [])
        self.assertIn("original folder changed", self.text(result))
        self.assertNotIn("Registration complete", [menu[0] for menu in self.menus()])

    def test_registration_explains_existing_originals_outside_the_chosen_machines_without_switching_recipes(self):
        self.entries(recipe(SPEC, nodes=2, home_node=None, snapshot_revision="c" * 40),
                     recipe(OTHER, home_node=None, snapshot_revision="c" * 40))
        original = entry(MODEL, "org/model", [found_home("n2"), lost_copy("n1")], specs=[SPEC, OTHER])
        self.fixture("files", envelope(files([original])))
        result = self.register("0", "enter")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("original files of org/model on spark-3", self.text(result))
        self.assertIn(self.menus()[0][2], self.text(result))
        self.assertNotIn("restores or downloads", self.text(result))
        self.assertEqual(self.menus()[-1], ["Register existing model files", "Cancel"])
        self.assertEqual(self.commands(), SCAN)

    def test_registration_keeps_a_recipe_with_partially_recoverable_originals_in_the_picker(self):
        rows, scan = mixed_originals()
        self.entries(*rows)
        self.fixture("files", envelope(scan))
        result = self.register("0", "enter")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("target · org/model registered first", self.text(result))
        self.assertIn("needs draft · org/draft", self.text(result))
        self.assertIn("Models… → Browse catalog… → Prepare without starting", self.text(result))
        self.assertIn("restores or downloads", self.text(result))
        self.assertEqual(self.menus()[-1], ["Register existing model files", "Cancel"])
        self.assertEqual(self.commands(), SCAN)

    def test_registration_sends_ambiguous_originals_to_inventory_without_download_advice(self):
        self.entries(recipe(home_node=None, snapshot_revision="c" * 40))
        original = entry(MODEL, "org/model", [found_home("n0"), found_home("n2"), lost_copy("n1")], specs=[SPEC])
        self.fixture("files", envelope(files([original])))
        result = self.register("enter")
        self.assertEqual(result.returncode, 0, result.stderr)
        text = self.text(result)
        self.assertIn("spark-1 and spark-3", text)
        self.assertIn("File inventory", text)
        self.assertNotIn("restores or downloads", text)
        self.assertEqual(self.menus(), [["Register existing model files", "Cancel"]])
        self.assertEqual(self.commands(), SCAN)

    def test_registration_withholds_a_copy_before_approval(self):
        self.entries(recipe(snapshot_revision="c" * 40))
        self.fixture("files", envelope(files([entry(MODEL, "org/model", [home("n0"), lost_copy("n1")], specs=[SPEC])])))
        proposal = prepare_preview(("n0", "home-view"), ("n1", "adopt"), ("n2", "copy"))
        proposal["result"].update(spec_id=SPEC, snapshot_manifest_id=MODEL)
        proposal["result"]["actions"][1]["path"] = lost_copy("n1")["hub_path"]
        self.fixture("prepare-plan", proposal)
        result = self.register("enter")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [["Register existing model files", "Cancel"]])
        self.assertIn("preparation needs another operation", self.text(result))
        self.assertEqual(self.commands(), SCAN + [f"model prepare {SPEC} --adopt-unrecorded --plan --json"])

    def test_registration_points_to_the_models_refresh_choice_when_a_machine_is_unavailable(self):
        self.entries(recipe(home_node=None, snapshot_revision="c" * 40))
        missing = [node("n0", "spark-1"), node("n1", "spark-2", unread=True)]
        page = entry(MODEL, "org/model", [found_home("n0")], specs=[SPEC])
        self.fixture("files", envelope(files([page], nodes=missing)))
        result = self.register("enter")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Refresh model information", self.text(result))
        self.assertNotIn("Look again", self.text(result))
        self.assertEqual(self.ran(), [])

    def test_registration_explains_unusable_files_without_a_recipe(self):
        self.fixture("files", envelope(files([entry(MODEL, "org/model", [found_home("n0")])])))
        result = self.register("enter")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [["Register existing model files", "Cancel"]])
        self.assertIn("there is no recipe", self.text(result))
        self.assertEqual(self.commands(), SCAN)

    def test_it_records_a_home_through_downloads_reuse_then_takes_over_the_copies_with_the_flag(self):
        pulsar = self.root / "pulsar"
        pulsar.write_text(pulsar.read_text().replace(
            "key=acquire-plan ;;", 'key=acquire-plan; echo "${_PULSAR_STORAGE_REVIEW:-}" > "$TMPDIR/preview" ;;'))
        self.entries(recipe(home_node=None))
        self.fixture("files", envelope(files([entry(MODEL, "org/model", [found_home("n0"), lost_copy("n1"),
                                                                         lost_copy("n2")], specs=[SPEC])])))
        self.fixture("acquire-plan", envelope({"kind": "pulsar-acquisition-plan", "action": "reuse",
                                               "manifest": {"manifest_id": MODEL},
                                               "home": {"node_id": "n0", "snapshot_manifest_id": MODEL}}))
        self.fixture("prepare-plan", prepare_preview(("n0", "home-view"), ("n1", "adopt"), ("n2", "adopt")))
        result = self.run_menu([FIND, "Go ahead", "Continue", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[1], ["Record model files", "Cancel", "Go ahead"])
        self.assertIn("Record model files" + chr(9) + "0", self.default_log.read_text().splitlines())
        text = self.text(result)
        self.assertIn("1. Record the files of org/model found on spark-1 (212 GiB) as its home, the copy Pulsar keeps. "
                      "Download checks them first; nothing is downloaded.", text)
        self.assertIn("2. Take over the copies of org/model found on spark-2 and spark-3 after checking every file",
                      text)
        self.assertEqual((self.root / "preview").read_text().strip(), "reuse:preview")
        # Nothing ran before Go ahead: each step's own preview runs at its turn, then the step.
        self.assertEqual(self.commands(), SCAN + [
            f"model acquire {SPEC} --node spark-1 --plan --json", f"model acquire {SPEC} --node spark-1 --yes",
            f"model prepare {SPEC} --adopt-unrecorded --plan --json", f"model prepare {SPEC} --adopt-unrecorded --yes"]
            + SCAN)
        self.assertIn(f"Same as: ./pulsar model acquire {SPEC[:12]} --node spark-1 --yes ./pulsar model prepare "
                      f"{SPEC[:12]} --adopt-unrecorded --yes", text)
        self.assert_plain_choices()

    def test_files_download_would_fetch_instead_of_reusing_stop_the_plan_before_anything_runs(self):
        self.entries(recipe(home_node=None))
        self.fixture("files", envelope(files([entry(MODEL, "org/model", [found_home("n0")], specs=[SPEC])])))
        self.fixture("acquire-plan", envelope({"kind": "pulsar-acquisition-plan", "selected_node": "n0"}))
        result = self.run_menu([FIND, "Go ahead", "Continue", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [])
        self.assertIn("✗ Step 1 did not run: the files found on spark-1 do not match the recipe, so Download would "
                      "fetch them from Hugging Face; this plan never downloads.", self.text(result))


class WithoutGum(unittest.TestCase):
    def test_the_page_names_the_commands_behind_its_choices(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build_root(root, ("models-menu.sh",), gum=True)
            env = {key: value for key, value in os.environ.items() if not key.startswith(("PULSAR_", "GUM_"))}
            env.update(root_environment(root))
            result = subprocess.run(["bash", str(root / "scripts" / "models-menu.sh")], env=env, text=True,
                                    capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("needs an interactive terminal with Gum", result.stderr)
            for command in ("./pulsar model files", "./pulsar model budget", "./pulsar model purge SPEC --plan",
                            "./pulsar model remove SPEC --plan", "./pulsar model move SPEC --node NODE --plan",
                            "./pulsar model pin SPEC --plan", "./pulsar model archive create SPEC --plan",
                            "./pulsar model archive verify SPEC", "./pulsar model acquire SPEC --node NODE --plan",
                            "./pulsar model prepare SPEC --adopt-unrecorded --plan",
                            "./pulsar model remove --manifest FILE --plan"):
                self.assertIn(f"  {command}", result.stderr)
            self.assertFalse((root / "pulsar.log").exists())


COMMIT = "c" * 40
NEW = "org/new-model"


def acquire_plan(action="download", search="searched", host="n1"):
    document = {"kind": "pulsar-acquisition-plan", "action": action, "model_id": NEW, "snapshot_revision": COMMIT,
                "selected_node": host, "existing_homes": [],
                "source": {"kind": "pulsar-download-source", "schema_version": 1,
                           "model_id": NEW, "snapshot_revision": COMMIT,
                           "files": [{"path": "config.json", "size": G, "git_oid": "a" * 40},
                                     {"path": "weights.bin", "size": 211 * G, "sha256": "b" * 64}]},
                "archive_search": {"state": search, "archives": [], "root": "/backup",
                                   "model_id": NEW, "snapshot_revision": COMMIT} if search else None}
    if action == "reuse":
        document["home"] = {"node_id": host, "schema_version": 1, "kind": "pulsar-home",
                            "snapshot_manifest_id": "a" * 64, "hub_path": "/models", "path": "/models/files",
                            "verification": {"snapshot_manifest_id": "a" * 64}, "verified_at": now()}
    return envelope(document)


class UnfinishedDownloads(Menu):
    ID = "a" * 32
    TOKEN = "b" * 64
    RESUME = f"model acquire --recover {ID} --node n1"
    DISCARD = f"model acquire --discard-acquisition {ID} --node n1"

    def setUp(self):
        super().setUp()
        ui = self.root / "scripts/ui.sh"
        ui.write_text((ROOT / "scripts/ui.sh").read_text() + ui.read_text())
        self.manifest = self.root / ".pulsar" / "manifests" / "org" / f"new-model@{COMMIT[:12]}.json"
        self.scan = files([])
        self.record = {"acquisition_id": self.ID, "model_id": NEW, "snapshot_revision": COMMIT, "phase": "downloading"}
        self.scan["nodes"][1]["unidentified"] = [{"kind": "incomplete", "path": "/unused", "acquisition": self.record}]
        self.fixture("files", envelope(self.scan))
        self.preview = {"kind": "pulsar-acquisition-recovery-plan", "action": "recover", "selected_node": "n1",
                        "acquisition_id": self.ID, "model_id": NEW, "snapshot_revision": COMMIT, "review_token": self.TOKEN,
                        "verified_files": 1, "missing_files": 1, "invalid_files": 1, "total_files": 3,
                        "verified_bytes": 100 * G, "download_bytes": 112 * G, "total_bytes": 212 * G,
                        "available_bytes": 700 * G, "reserve_bytes": 50 * G, "blockers": []}
        self.fixture("acquire-plan", envelope(self.preview))

    def walk(self, *answers, flag="--local", rc=0, **extra):
        self.again()
        result = self.run_menu(answers, flag, PULSAR_MENU_PARENT="Home › Models", **extra)
        self.assertEqual(result.returncode, rc, result.stdout + result.stderr)
        self.assert_plain_choices()
        self.assertNotIn(self.TOKEN, result.stdout + result.stderr)
        return self.text(result)

    def test_resume_from_models_checks_the_exact_download_saves_its_manifest_and_refreshes(self):
        from release_spec import build_snapshot_manifest
        saved = build_snapshot_manifest(model_id=NEW, snapshot_revision=COMMIT, files=[
            {"path": "weights.bin", "size": 3, "sha256": "b" * 64}])
        self.fixture("files", envelope(files([entry(saved["manifest_id"], NEW, [home("n1")])])), nth=2)
        self.fixture("saved", saved)
        pulsar = self.root / "pulsar"
        pulsar.write_text(pulsar.read_text().replace("key=acquire ;;",
                          'key=acquire; cp "$FIXTURES/saved.json" "$MANIFEST" ;;'))
        text = self.walk("0", "Resume download…", "Resume download", "Manage downloaded model…", "Back", "Back",
                         MANIFEST=str(self.manifest), ROWS="8")
        self.assertIn("Unfinished download on spark-2", " ".join(self.menus()[0]))
        self.assertIn(f"Resume {NEW} on spark-2", text)
        self.assertIn(f"Commit {COMMIT}", text)
        self.assertIn("Verified 1 (100 GiB)", text)
        self.assertIn("Missing 1 Invalid 1", text)
        self.assertIn("Download 112 GiB", text)
        self.assertIn("Available 700 GiB", text)
        self.assertIn("Save a new manifest", text)
        self.assertIn("Manage model", [menu[0] for menu in self.menus()])
        self.assertEqual(self.commands(), SCAN + [self.RESUME + " --plan --json",
                         f"{self.RESUME} --manifest-out {self.manifest} --review-token {self.TOKEN} --yes"] + SCAN)

    def test_discard_requires_its_own_plan_and_confirmation_and_refreshes_the_list(self):
        self.fixture("acquire-plan", envelope(dict(self.preview, action="discard", download_bytes=0)))
        self.fixture("files", envelope(files([])), nth=2)
        text = self.walk("0", "Discard unfinished download…", "Permanently discard files", "Continue", "enter")
        self.assertIn(f"Discard {NEW} on spark-2", text)
        self.assertIn("Permanently delete only this unfinished download", text)
        self.assertEqual(self.menus()[2], ["Discard unfinished download", "Cancel", "Permanently discard files"])
        self.assertEqual(self.commands(), SCAN + [self.DISCARD + " --plan --json",
                         f"{self.DISCARD} --review-token {self.TOKEN} --yes"] + SCAN)
        self.assertEqual(self.menus()[-1], ["Models on this cluster", "Refresh model information", "Back"])
        self.assertFalse(self.manifest.parent.exists())

    def record_only(self):
        self.scan["nodes"][1]["unidentified"][0]["path"] = f"/fixture/homes/.pending-{self.ID}"
        self.record.update(phase="discarding", cleanup_scope="record_only", stage_state="absent")
        self.fixture("files", envelope(self.scan))
        self.preview.update(kind="pulsar-acquisition-record-cleanup-plan", action="discard",
                            cleanup_scope="record_only", stage_state="absent",
                            download_bytes=0, reclaimable_bytes=0, verified_bytes=0,
                            verified_files=0, invalid_files=0, missing_files=3)
        self.fixture("acquire-plan", envelope(self.preview))

    def test_finish_cleanup_reviews_only_the_record_and_refreshes_the_list(self):
        self.record_only()
        self.fixture("files", envelope(files([])), nth=2)
        text = self.walk("0", "Finish cleanup…", "Remove acquisition record", "Continue", "enter", ROWS="8")
        self.assertIn("Acquisition record on spark-2", " ".join(self.menus()[0]))
        self.assertEqual(self.menus()[1], ["Download recovery", "Finish cleanup…", "Back"])
        self.assertEqual(self.menus()[2], ["Finish cleanup", "Cancel", "Remove acquisition record"])
        for part in (NEW, COMMIT, "spark-2", self.ID, "The staging directory is absent.",
                     "Remove only the acquisition record.", "No model files will change."):
            self.assertIn(part, text)
        for part in ("Resume", "Permanently", "discard files", "verified files"):
            self.assertNotIn(part, text + self.choose_log.read_text())
        self.assertEqual(self.commands(), SCAN + [self.DISCARD + " --plan --json",
                         f"{self.DISCARD} --review-token {self.TOKEN} --yes"] + SCAN)
        self.assertEqual(self.menus()[-1], ["Models on this cluster", "Refresh model information", "Back"])
        self.assertFalse(self.manifest.parent.exists())

    def test_cleanup_defaults_back_then_cancel_and_never_applies_on_interrupt(self):
        self.record_only()
        for answer in ("enter", "esc", "ctrl-c"):
            for choices in ([], ["Finish cleanup…"]):
                with self.subTest(answer=answer, choices=choices):
                    self.walk("0", *choices, answer, "Back", rc=130 if answer == "ctrl-c" else 0)
                    self.assertIn("Download recovery\t1", self.default_log.read_text())
                    if choices:
                        self.assertIn("Finish cleanup\t0", self.default_log.read_text())
                    self.assertEqual(self.commands(), SCAN + ([self.DISCARD + " --plan --json"] if choices else []))
                    self.assertFalse(self.manifest.parent.exists())

    def test_cleanup_refuses_changed_scope_identity_or_file_state_before_confirmation(self):
        self.record_only()
        for change in ({"cleanup_scope": "stage"}, {"stage_state": "present"}, {"action": "recover"},
                       {"selected_node": "n0"}, {"acquisition_id": "d" * 32}, {"model_id": "other/model"},
                       {"snapshot_revision": "d" * 40}, {"download_bytes": 1}, {"reclaimable_bytes": 1},
                       {"verified_bytes": 1}, {"verified_files": 1, "missing_files": 2},
                       {"invalid_files": 1, "missing_files": 2}, {"review_token": ""}):
            with self.subTest(change=change):
                self.fixture("acquire-plan", envelope(dict(self.preview, **change)))
                self.walk("0", "Finish cleanup…", "Continue", "Back")
                self.assertNotIn("Remove acquisition record", self.choose_log.read_text())
                self.assertEqual(self.commands(), SCAN + [self.DISCARD + " --plan --json"] + SCAN)

    def test_record_and_file_discard_plans_cannot_substitute_for_each_other(self):
        ordinary = dict(self.preview, action="discard", download_bytes=0)
        self.record_only()
        self.fixture("acquire-plan", envelope(ordinary))
        self.walk("0", "Finish cleanup…", "Continue", "Back")
        self.assertNotIn("Remove acquisition record", self.choose_log.read_text())
        self.assertEqual(self.ran(), [])
        del self.record["cleanup_scope"], self.record["stage_state"]
        self.fixture("files", envelope(self.scan))
        self.fixture("acquire-plan", envelope(self.preview))
        self.walk("0", "Continue discard…", "Continue", "Back")
        self.assertNotIn("Permanently discard files", self.choose_log.read_text())
        self.assertEqual(self.ran(), [])

    def test_unconfirmed_record_cleanup_has_no_action(self):
        self.record_only()
        for change in ({"phase": "downloading"}, {"stage_state": "unknown"}, {"cleanup_scope": "unknown"}):
            with self.subTest(change=change):
                self.scan["nodes"][1]["unidentified"][0]["acquisition"] = dict(self.record, **change)
                self.fixture("files", envelope(self.scan))
                self.walk("Back")
                self.assertEqual(self.menus()[0], ["Models on this cluster", "Refresh model information", "Back"])
                self.assertEqual(self.commands(), SCAN)

    def test_interrupted_discard_with_files_never_offers_resume_and_keeps_file_confirmation(self):
        self.record["phase"] = "discarding"
        self.fixture("files", envelope(self.scan))
        self.fixture("acquire-plan", envelope(dict(self.preview, action="discard", download_bytes=0)))
        text = self.walk("0", "Continue discard…", "enter", "Back")
        self.assertEqual(self.menus()[1], ["Download recovery", "Continue discard…", "Back"])
        self.assertEqual(self.menus()[2], ["Continue discard", "Cancel", "Permanently discard files"])
        self.assertNotIn("Resume", self.choose_log.read_text())
        self.assertIn("Permanently delete only this unfinished download", text)
        self.assertEqual(self.commands(), SCAN + [self.DISCARD + " --plan --json"])

    def test_failed_cleanup_rechecks_the_inventory_once_and_never_replays(self):
        self.record_only()
        for rc in (1, 130):
            with self.subTest(rc=rc):
                self.fixture("acquire", rc=rc)
                text = self.walk("0", "Finish cleanup…", "Remove acquisition record", "Continue", "Back")
                self.assertIn("outcome is not confirmed", text)
                self.assertIn("Finish cleanup…", " ".join(self.menus()[-1]))
                self.assertEqual(self.commands(), SCAN + [self.DISCARD + " --plan --json",
                                 f"{self.DISCARD} --review-token {self.TOKEN} --yes"] + SCAN)

    def test_check_after_an_interrupted_download_offers_only_the_matching_record_cleanup(self):
        self.record_only()
        self.fixture("files", envelope(files([])), nth=1)
        self.fixture("acquire-plan", acquire_plan(), nth=1)
        self.fixture("acquire-plan", acquire_plan(), nth=2)
        self.fixture("acquire", rc=130)
        self.walk(NEW, "main", "spark-2", "Download 212 GiB to spark-2", "Check model files",
                  "Finish cleanup…", "enter", flag="--download")
        self.assertEqual(self.menus()[-2:], [["Download recovery", "Finish cleanup…", "Back"],
                                             ["Finish cleanup", "Cancel", "Remove acquisition record"]])
        self.assertEqual(len(self.ran()), 1)
        self.assertEqual(self.commands()[-3:], SCAN + [self.DISCARD + " --plan --json"])

    def test_back_cancel_refresh_and_interrupt_never_apply(self):
        self.walk("0", "enter", "Refresh model information", "Back")
        self.assertEqual(self.commands(), SCAN + SCAN)
        self.assertIn("Download recovery\t2", self.default_log.read_text())
        for action, choice, command in (("recover", "Resume download…", self.RESUME),
                                        ("discard", "Discard unfinished download…", self.DISCARD)):
            for answer in ("enter", "esc", "ctrl-c"):
                with self.subTest(action=action, answer=answer):
                    self.fixture("acquire-plan", envelope(dict(self.preview, action=action,
                                 download_bytes=112 * G if action == "recover" else 0)))
                    self.walk("0", choice, answer, "Back", rc=130 if answer == "ctrl-c" else 0)
                    self.assertEqual(self.menus()[2][1], "Cancel")
                    self.assertEqual(self.commands(), SCAN + [command + " --plan --json"])
                    self.assertFalse(self.manifest.parent.exists())

    def test_failed_or_changed_review_never_reaches_apply(self):
        for change, rc in (({"action": "discard"}, 0), ({"acquisition_id": "d" * 32}, 0), ({"selected_node": "n0"}, 0),
                           ({"snapshot_revision": "d" * 40}, 0), ({"model_id": "other/model"}, 0),
                           ({"review_token": "invalid"}, 0), ({"missing_files": True}, 0),
                           ({"blockers": ["Insufficient space"]}, 0), ({}, 1)):
            with self.subTest(change=change, rc=rc):
                self.fixture("acquire-plan", envelope(dict(self.preview, **change)), rc=rc)
                text = self.walk("0", "Resume download…", "Continue", "Back")
                if change.get("blockers"):
                    self.assertIn("Insufficient space", text)
                self.assertEqual(self.commands(), SCAN + [self.RESUME + " --plan --json"] + SCAN)
                self.assertFalse(self.manifest.parent.exists())

    def test_reassigned_machine_after_approval_never_reaches_apply(self):
        changed = json.loads(self.topology.read_text())
        changed["nodes"][1]["hostname"] = "other"
        self.fixture("after-review", changed)
        text = self.walk("0", "Resume download…", "Resume download", "Continue", "Back")
        self.assertIn("Nothing ran", text)
        self.assertEqual(self.commands(), SCAN + [self.RESUME + " --plan --json"] + SCAN)

    def test_unrecorded_or_unconfirmed_files_have_no_recovery_action(self):
        import copy
        for change in ("no record", "duplicate", "unsafe", "incomplete", "wrong machine", "preparation"):
            with self.subTest(change=change):
                scan = copy.deepcopy(self.scan)
                machine = scan["nodes"][1]
                item = machine["unidentified"][0]
                if change == "no record":
                    del item["acquisition"]
                elif change == "duplicate":
                    machine["unidentified"].append(item)
                elif change == "unsafe":
                    item["acquisition"]["acquisition_id"] = "/some/path"
                elif change == "incomplete":
                    scan["nodes"][0]["scopes"][0]["status"] = "partial"
                elif change == "wrong machine":
                    machine["hostname"] = "other"
                else:
                    item["preparation_spec_id"] = SPEC
                self.fixture("files", envelope(scan))
                self.walk("Back")
                self.assertEqual(self.menus()[0], ["Models on this cluster", "Refresh model information", "Back"])
                self.assertEqual(self.commands(), SCAN)

    def test_a_failed_inventory_with_a_readable_result_cannot_offer_recovery(self):
        self.fixture("files", envelope(self.scan), rc=1)
        text = self.walk("Back")
        self.assertIn("The file check failed", text)
        self.assertEqual(self.menus()[0], ["Models on this cluster", "Refresh model information", "Back"])
        self.assertEqual(self.commands(), SCAN)

    def test_discard_failure_rechecks_files_without_trying_another_download(self):
        self.fixture("acquire-plan", envelope(dict(self.preview, action="discard", download_bytes=0)))
        self.fixture("acquire", rc=1)
        text = self.walk("0", "Discard unfinished download…", "Permanently discard files", "Continue", "Back")
        self.assertIn("outcome is not confirmed", text)
        self.assertEqual(self.commands(), SCAN + [self.DISCARD + " --plan --json",
                         f"{self.DISCARD} --review-token {self.TOKEN} --yes"] + SCAN)
        self.assertIn("Unfinished download on spark-2", " ".join(self.menus()[-1]))

    def test_conflicting_manifest_blocks_resume_but_does_not_change_discard(self):
        self.manifest.parent.mkdir(parents=True)
        self.manifest.write_text("unrelated data")
        text = self.walk("0", "Resume download…", "Continue", "Back")
        self.assertIn("Pulsar will not replace it", text)
        self.assertEqual(self.ran(), [])
        self.fixture("acquire-plan", envelope(dict(self.preview, action="discard", download_bytes=0)))
        self.walk("0", "Discard unfinished download…", "Cancel", "Back")
        self.assertEqual(self.menus()[2][1], "Cancel")
        self.assertEqual(self.manifest.read_text(), "unrelated data")
        self.assertEqual(self.ran(), [])

    def test_complete_files_need_no_transfer_and_recovery_is_readable_on_a_narrow_terminal(self):
        from tests.test_ui_confirm import ANSI_TEXT
        self.fixture("acquire-plan", envelope(dict(self.preview, verified_files=3, missing_files=0, invalid_files=0,
                                                   verified_bytes=212 * G, download_bytes=0)))
        outputs = []
        for mode in ("never", "always"):
            result = self.run_menu(["0", "Resume download…", "Cancel", "Back"], "--local",
                                   PULSAR_COLOR=mode, COLUMNS="44")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("No download needed.", result.stdout)
            self.assertIn(self.ID, result.stdout)
            outputs.append(result.stdout)
            self.assertEqual(self.ran(), [])
            self.again()
        self.assertNotIn("\x1b", outputs[0])
        self.assertIn("\x1b", outputs[1])
        self.assertEqual(outputs[0], ANSI_TEXT.sub("", outputs[1]))
        self.assertTrue(all(len(line) <= 44 for line in outputs[0].splitlines()), outputs[0])

    def test_interrupted_download_opens_only_its_own_record_after_checking_files(self):
        self.fixture("files", envelope(files([])), nth=1)
        self.fixture("acquire-plan", acquire_plan(), nth=1)
        self.fixture("acquire-plan", acquire_plan(), nth=2)
        self.fixture("acquire", rc=130)
        self.walk(NEW, "main", "spark-2", "Download 212 GiB to spark-2", "Check model files",
                  "Resume download…", "Cancel", flag="--download")
        self.assertEqual(len(self.ran()), 1)
        self.assertEqual(self.commands()[-3:], SCAN + [self.RESUME + " --plan --json"])
        self.assertNotIn("Review download again…", self.choose_log.read_text())

    def test_failed_resume_preserves_the_manifest_refreshes_and_never_replays(self):
        from release_spec import build_snapshot_manifest
        saved = build_snapshot_manifest(model_id=NEW, snapshot_revision=COMMIT, files=[
            {"path": "weights.bin", "size": 3, "sha256": "b" * 64}])
        self.manifest.parent.mkdir(parents=True)
        self.manifest.write_text(json.dumps(saved))
        for rc in (1, 130):
            with self.subTest(rc=rc):
                self.fixture("acquire", rc=rc)
                text = self.walk("0", "Resume download…", "Resume download", "Continue", "Back")
                self.assertIn("Keep the existing manifest", text)
                self.assertIn("outcome is not confirmed", text)
                self.assertEqual(self.commands(), SCAN + [self.RESUME + " --plan --json",
                                 f"{self.RESUME} --review-token {self.TOKEN} --yes"] + SCAN)
                self.assertEqual(self.manifest.read_text(), json.dumps(saved))


class DownloadWithoutARecipe(Menu):
    """Download a model that has no recipe yet…: model acquire with a model and a commit, never a spec."""
    PLAN = f"model acquire --model-id {NEW} --model-commit main --node spark-2 --plan --json"
    # The same preview again directly before the run, with the exact commit.
    CHECK = f"model acquire --model-id {NEW} --model-commit {COMMIT} --node spark-2 --plan --json"

    def manifest(self):
        return self.root / ".pulsar" / "manifests" / "org" / f"new-model@{COMMIT[:12]}.json"

    def run_menu(self, answers, *arguments, **extra):
        # Each run of the menu starts at its first answer, with its own logs.
        for name in ("answers.n", "choose.log", "pulsar.log"):
            (self.root / name).unlink(missing_ok=True)
        for count in self.fixtures.glob("*.count"):
            count.unlink()
        return super().run_menu(answers, *arguments, **extra)

    def go(self, *last, **extra):
        return self.run_menu([DOWNLOAD, NEW, "main", "spark-2", *last], **extra)

    def form(self, *answers, **extra):
        from tests.test_serve_menu import UI_DOUBLE
        ui = self.root / "scripts/ui.sh"
        ui.write_text((ROOT / "scripts/ui.sh").read_text() + UI_DOUBLE)
        return self.run_menu(answers, "--download", PULSAR_MENU_PARENT="Home › Models", **extra)

    def test_interrupted_destination_list_cannot_open_a_download_form(self):
        result = self.form(FAIL_READ="nodes", FAIL_READ_RC="130", FAIL_OUTPUT="partial", **self.fail_plan_read())
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(self.menus(), [])
        self.assertEqual(self.commands(), SCAN)

    def test_download_uses_the_selected_id_for_aliases_and_duplicate_hostnames(self):
        self.fixture("acquire-plan", acquire_plan())
        for hostname in ("head", "local", "this-node", "shared"):
            with self.subTest(hostname=hostname):
                machines = [node("n0", "shared"), node("n1", hostname), node("n2", "spark-3")]
                self.fixture("files", envelope(files([], nodes=machines)))
                self.machine_labels = (f"{hostname} [n1]",)
                result = self.form(NEW, "main", "1", "2", "Back")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"{hostname} [n1]", self.menus()[0])
                if hostname == "shared":
                    self.assertIn("shared [n0]", self.menus()[0])
                self.assertIn(f"Download 212 GiB to {hostname} [n1]", self.menus()[1])
                check = self.CHECK.replace("spark-2", "n1")
                run = check.replace("--plan --json", f"--manifest-out {self.manifest()} --yes")
                self.assertEqual(self.commands(), SCAN + [self.PLAN.replace("spark-2", "n1"), check, run])
                self.assertIn(f"Same as: ./pulsar {run}", self.text(result).replace(" \\ ", " "))

    def test_download_rejects_the_wrong_machine_even_with_duplicate_hostnames(self):
        self.fixture("files", envelope(files([], nodes=[node("n0", "shared"), node("n1", "shared")])))
        self.fixture("acquire-plan", acquire_plan(host="n0"))
        result = self.form(NEW, "main", "1", "Continue", "Cancel")
        self.assertEqual(self.commands(), SCAN + [self.PLAN.replace("spark-2", "n1")])
        self.assertIn("did not confirm the selected machine", self.text(result))

    def test_standalone_download_omits_unidentified_machines_and_reuses_the_selected_id(self):
        self.fixture("files", envelope(files([], nodes=[node("", "unidentified"), node("n1", "head")])))
        self.fixture("acquire-plan", acquire_plan())
        result = self.run_menu([DOWNLOAD, NEW, "main", "0", "Cancel", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[1], ["Which machine should keep the files?", "head [n1]", "Back"])
        self.assertEqual(self.commands(), SCAN + [self.PLAN.replace("spark-2", "n1")])

    def test_form_repeats_only_invalid_fields_and_refreshes_review_after_back(self):
        self.fixture("acquire-plan", acquire_plan(host="n0"), nth=1)
        self.fixture("acquire-plan", acquire_plan())
        log = self.root / "input.log"
        result = self.form("invalid", NEW, "bad ref", "main", "spark-1", "Back", "Back", "release/v2",
                           "spark-2", "enter", INPUT_LOG=str(log))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([line.split()[1] for line in log.read_text().splitlines()], ["1", "1", "2", "2", "2"])
        self.assertEqual(self.commands(), SCAN + [self.PLAN.replace("spark-2", "spark-1"),
                                                  self.PLAN.replace("main", "release/v2")])
        self.assertEqual(self.menus()[-1], ["Step 4 of 4 · Review download", "Cancel", "Back",
                                            "Download 212 GiB to spark-2"])
        self.assertIn(f"{NEW} at commit {COMMIT}", self.text(result))
        self.assertIn("Requested revision release/v2", self.text(result))
        self.assertFalse(self.manifest().parent.exists())
        self.assert_plain_choices()

    def test_form_preserves_rejected_text_but_drops_the_revision_for_a_different_model(self):
        log = self.root / "prefill.log"
        result = self.form("org", NEW, "bad ref", "main", "Back", "broken rev", "esc",
                           "bad id", NEW, "esc", "other/model", "main", "Cancel", PREFILL_LOG=str(log))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(log.read_text().splitlines(),
                         ["", "org", "", "bad ref", "main", "broken rev", NEW, "bad id", "broken rev", NEW, ""])
        self.assertEqual(self.commands(), SCAN)

    def test_form_escape_steps_back_and_interrupt_never_confirms(self):
        self.fixture("acquire-plan", acquire_plan())
        for tail, status in ((["esc", "esc", "esc", "esc"], 0), (["ctrl-c"], 130),
                             (["Back", "Cancel"], 0), (["Back", "Back", "ctrl-c"], 130)):
            with self.subTest(tail=tail):
                result = self.form(NEW, "main", "spark-2", *tail)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual(self.commands(), SCAN + [self.PLAN])
                self.assertEqual(self.menus()[-1][0], "Destination machine" if len(tail) > 1 else
                                 "Step 4 of 4 · Review download")
        self.assertIn("Destination machine\t1", self.default_log.read_text())

    def test_form_drops_the_previous_machine_on_a_different_revision(self):
        self.fixture("acquire-plan", acquire_plan())
        result = self.form(NEW, "main", "spark-2", "Back", "Back", "v2", "Cancel")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), SCAN + [self.PLAN])
        defaults = [line for line in self.default_log.read_text().splitlines() if line.startswith("Destination machine")]
        self.assertEqual(defaults, ["Destination machine\t0", "Destination machine\t1", "Destination machine\t0"])

    def test_form_can_correct_the_destination_after_a_blocked_preview(self):
        self.fixture("acquire-plan", acquire_plan())
        result = self.form(NEW, "main", "spark-1", "Continue", "spark-2", "Cancel")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("did not confirm the selected machine", self.text(result))
        self.assertEqual(self.commands(), SCAN + [self.PLAN.replace("spark-2", "spark-1"), self.PLAN])
        self.assertEqual(sum(menu[1] == "Cancel" for menu in self.menus()), 1)

    def test_form_opens_only_the_exact_manifest_at_the_verified_destination(self):
        from release_spec import build_snapshot_manifest
        self.fixture("acquire-plan", acquire_plan())
        saved = build_snapshot_manifest(model_id=NEW, snapshot_revision=COMMIT, files=[
            {"path": "weights.bin", "size": 3, "sha256": "b" * 64}])
        self.manifest().parent.mkdir(parents=True)
        self.manifest().write_text(json.dumps(saved))
        for machine in ("n1", "n0"):
            with self.subTest(machine=machine):
                snapshots = [entry("d" * 64, NEW, [home("n1")]), entry(saved["manifest_id"], NEW, [home(machine)])]
                self.fixture("files", envelope(files(snapshots)), nth=2)
                last = ["Back"] if machine == "n1" else ["Continue"]
                result = self.form(NEW, "main", "spark-2", "Download 212 GiB to spark-2",
                                   "Manage downloaded model…", *last, **self.with_archive())
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.commands(), SCAN + [self.PLAN, self.CHECK,
                                                          self.CHECK.replace("--plan --json", "--yes")] + SCAN)
                self.assertEqual(json.loads(self.manifest().read_text()), saved)
                self.assertNotIn("this page cannot back them up", self.text(result))
                if machine == "n1":
                    self.assertEqual(self.menus()[-1], ["Manage model", "Files and locations", "Move files…",
                                                        "Create backup…", "Free up space…", "Back"])
                else:
                    self.assertIn("could not be confirmed on spark-2", self.text(result))
                    self.assertNotIn("Manage model", [menu[0] for menu in self.menus()])

    def test_form_does_not_follow_a_reassigned_hostname_or_replaced_manifest(self):
        from release_spec import build_snapshot_manifest
        self.fixture("acquire-plan", acquire_plan())
        saved, replacement = [build_snapshot_manifest(model_id=NEW, snapshot_revision=COMMIT, files=[
            {"path": "weights.bin", "size": 3, "sha256": digit * 64}]) for digit in ("b", "d")]
        self.manifest().parent.mkdir(parents=True)
        pulsar = self.root / "pulsar"
        pulsar.write_text(pulsar.read_text().replace("key=acquire ;;",
                          'key=acquire; cp "$AFTER" "$MANIFEST" ;;'))
        after = self.root / "after.json"
        for document, destination in ((saved, "n0"), (replacement, "n1")):
            with self.subTest(destination=destination):
                self.manifest().write_text(json.dumps(saved))
                after.write_text(json.dumps(document))
                other = "n0" if destination == "n1" else "n1"
                scan = files([entry(document["manifest_id"], NEW, [home(destination)])],
                             nodes=[node(other, "spark-1"), node(destination, "spark-2"), node("n2", "spark-3")])
                self.fixture("files", envelope(scan), nth=2)
                result = self.form(NEW, "main", "spark-2", "Download 212 GiB to spark-2",
                                   "Manage downloaded model…", "Continue", AFTER=str(after), MANIFEST=str(self.manifest()))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(self.manifest().read_text()), document)
                self.assertIn("could not be confirmed on spark-2", self.text(result))
                self.assertNotIn("Manage model", [menu[0] for menu in self.menus()])
                self.assertEqual(self.commands(), SCAN + [self.PLAN, self.CHECK,
                                                          self.CHECK.replace("--plan --json", "--yes")] + SCAN)

    def failed_download(self, *tail, failure=130, status=0):
        self.fixture("acquire-plan", acquire_plan())
        self.fixture("acquire", rc=failure)
        result = self.form(NEW, "main", "spark-2", "Download 212 GiB to spark-2", *tail)
        self.assertEqual(result.returncode, status, result.stderr)
        self.assertIn("outcome is not confirmed", self.text(result))
        self.assertNotIn("Download complete", [menu[0] for menu in self.menus()])
        self.assertEqual(len(self.ran()), 1)
        self.assert_plain_choices()
        return result

    def test_failed_download_recovery_defaults_to_back_and_never_replays_a_download(self):
        for tail, status in ((["enter"], 0), (["esc"], 0), (["ctrl-c"], 130), (["Home"], 90),
                             (["Check model files", "enter"], 0), (["Check model files", "ctrl-c"], 130)):
            with self.subTest(tail=tail):
                result = self.failed_download(*tail, status=status)
                self.assertIn("was interrupted", self.text(result))
                self.assertEqual(self.commands(), SCAN + [self.PLAN, self.CHECK, self.ran()[0]]
                                 + (SCAN if len(tail) > 1 else []))
                self.assertIn("Download recovery\t1", self.default_log.read_text())

    def test_recovery_rebuilds_the_preview_for_the_commit_that_ran_only_after_checking_the_files(self):
        result = self.failed_download("Check model files", "Review download again…", "enter", failure=1)
        self.assertIn("did not finish", self.text(result))
        self.assertEqual(self.commands(), SCAN + [self.PLAN, self.CHECK, self.ran()[0]] + SCAN + [self.CHECK])
        self.assertEqual(self.menus()[-1][:2], ["Step 4 of 4 · Review download", "Cancel"])
        self.assertIn("Requested revision " + COMMIT, self.text(result))

    def test_interruption_after_registration_offers_the_matching_files_without_a_retry(self):
        from release_spec import build_snapshot_manifest
        saved = build_snapshot_manifest(model_id=NEW, snapshot_revision=COMMIT, files=[
            {"path": "weights.bin", "size": 3, "sha256": "b" * 64}])
        self.manifest().parent.mkdir(parents=True)
        self.manifest().write_text(json.dumps(saved))
        found = entry(saved["manifest_id"], NEW, [home("n1")])
        self.fixture("files", envelope(files([found])), nth=2)
        self.failed_download("Check model files", "Manage downloaded model…", "Back")
        self.assertEqual(self.menus()[-2], ["Download recovery", "Manage downloaded model…", "Back"])
        self.assertEqual(self.menus()[-1][0], "Manage model")
        self.assertEqual(self.commands(), SCAN + [self.PLAN, self.CHECK, self.ran()[0]] + SCAN)

    def test_failed_file_check_cannot_open_another_download_review_even_with_a_readable_inventory(self):
        self.fixture("files", envelope(files([])), nth=2, rc=1)
        result = self.failed_download("Check model files", "Continue")
        self.assertIn("could not confirm the destination", self.text(result))
        self.assertEqual(self.menus()[-1], ["Check model files", "Continue"])
        self.assertEqual(self.commands(), SCAN + [self.PLAN, self.CHECK, self.ran()[0], "model files --json"])

    def test_post_download_checks_cannot_join_a_scan_that_started_before_the_command_returned(self):
        # Ordinary scans ask the session first. A shared refresh can still
        # contain an observation from before the download, even with --again.
        helper = self.root / "scripts/storage_overview.py"
        helper.write_text('import sys\nwith open("shared", "a") as log:\n'
                          '    print(*sys.argv[3:], file=log)\nraise SystemExit(10)\n')
        self.fixture("acquire-plan", acquire_plan())
        self.fixture("files", envelope(files([])), nth=2, rc=1)
        for rc, choice in ((0, "Manage downloaded model…"), (130, "Check model files")):
            with self.subTest(rc=rc):
                (self.root / "shared").write_text("")
                self.fixture("acquire", rc=rc)
                result = self.form(NEW, "main", "spark-2", "Download 212 GiB to spark-2",
                                   choice, "Continue", PULSAR_MENU_SESSION=str(self.root))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((self.root / "shared").read_text().splitlines(), [""])
                self.assertEqual(len(self.ran()), 1)
                self.assertEqual(self.commands(), SCAN + [self.PLAN, self.CHECK, self.ran()[0], "model files --json"])
                self.assertIn("Refresh model information", self.text(result))

    def test_recovery_and_download_choices_exclude_retired_machines(self):
        from model_library.file_inventory import OUTSIDE_MEMBERSHIP
        inventory = files([])
        inventory["nodes"].append(dict(node("n9", "retired", unread=True), error=OUTSIDE_MEMBERSHIP))
        self.fixture("files", envelope(inventory))
        self.failed_download("Check model files", "enter")
        self.assertNotIn("retired", self.menus()[0])
        self.assertEqual(self.menus()[-1], ["Download recovery", "Review download again…", "Back"])
        self.assertEqual(self.commands(), SCAN + [self.PLAN, self.CHECK, self.ran()[0]] + SCAN)

    def test_recovery_refuses_a_reassigned_machine_an_incomplete_scan_or_a_different_home(self):
        partial = files([])
        partial["nodes"][1]["scopes"][0]["status"] = "partial"
        for changed in (partial, files([], nodes=files([])["nodes"][:2]),
                        files([], nodes=[*files([])["nodes"], node("n3", "other")]),
                        files([], nodes=[node("n0", "spark-2"), node("n1", "spark-1")]),
                        files([], nodes=[node("n0", "spark-1", unread=True), node("n1", "spark-2")]),
                        files([entry(MODEL, NEW, [home("n0")])]),
                        dict(files([]), issues=["incomplete inventory"])):
            with self.subTest(nodes=changed["nodes"]):
                self.fixture("files", envelope(changed), nth=2)
                result = self.failed_download("Check model files", "Continue")
                self.assertIn("could not confirm the destination", self.text(result))
                self.assertEqual(self.commands(), SCAN + [self.PLAN, self.CHECK, self.ran()[0]] + SCAN)

    def test_form_reports_missing_manifest_and_never_guesses_a_selection(self):
        self.fixture("acquire-plan", acquire_plan())
        result = self.form(NEW, "main", "spark-2", "Download 212 GiB to spark-2",
                           "Manage downloaded model…", "Continue")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [self.CHECK.replace("--plan --json", f"--manifest-out {self.manifest()} --yes")])
        self.assertIn("same revision to the same machine", self.text(result))
        self.assertNotIn("Manage model", [menu[0] for menu in self.menus()])

    def test_download_creates_private_manifest_directories_with_a_group_writable_umask(self):
        self.fixture("acquire-plan", acquire_plan())
        previous = os.umask(0o002)
        try:
            result = self.go("Download 212 GiB to spark-2", "Continue", "Back")
        finally:
            os.umask(previous)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.ran()), 1)
        for directory in self.manifest().parents[:3]:
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700, directory)

    def test_download_refuses_a_checkout_alias_before_the_no_follow_manifest_write(self):
        self.fixture("acquire-plan", acquire_plan())
        actual = self.root
        alias = Path(self.enterContext(tempfile.TemporaryDirectory())) / "checkout"
        alias.symlink_to(actual, target_is_directory=True)
        self.root = alias
        result = self.go("Download 212 GiB to spark-2", "Back")
        self.assertIn("Open the checkout at its physical path", result.stderr)
        self.assertEqual(self.ran(), [])
        self.assertFalse((actual / ".pulsar").exists())

    def test_download_never_uses_a_linked_organization_directory(self):
        self.fixture("acquire-plan", acquire_plan())
        ensure_directory(self.manifest().parent.parent)
        target = self.root / "another-organization"
        target.mkdir()
        self.manifest().parent.symlink_to(target, target_is_directory=True)
        result = self.go("Download 212 GiB to spark-2", "Back")
        self.assertIn("Cannot prepare the manifest directory", result.stderr)
        self.assertEqual(self.ran(), [])
        self.assertEqual(list(target.iterdir()), [])

    def test_download_never_creates_a_manifest_directory_through_a_symlink(self):
        self.fixture("acquire-plan", acquire_plan())
        state = self.root / ".pulsar"
        state.mkdir(mode=0o700)
        target = self.root / "elsewhere"
        target.mkdir()
        (state / "manifests").symlink_to(target, target_is_directory=True)
        result = self.go("Download 212 GiB to spark-2", "Back")
        self.assertIn("Cannot prepare the manifest directory", result.stderr)
        self.assertEqual(self.ran(), [])
        self.assertEqual(list(target.iterdir()), [])
        self.assertTrue((state / "manifests").is_symlink())

    def test_it_asks_model_commit_and_node_then_runs_the_exact_commit_and_saves_the_manifest(self):
        self.fixture("acquire-plan", acquire_plan())
        result = self.go("Download 212 GiB to spark-2", "Continue", "Back",
                         INPUT_LOG=str(self.root / "input.log"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "input.log").read_text().splitlines(),
                         ["Which model on Hugging Face?\tORG/NAME",
                          f"Which commit, branch or tag of {NEW}?\tmain"])
        self.assertEqual(self.menus()[1], ["Which machine should keep the files?", "spark-1", "spark-2", "spark-3", "Back"])
        self.assertEqual(self.menus()[2], ["Download a model", "Cancel", "Download 212 GiB to spark-2"])
        # The cursor starts on Cancel.
        self.assertIn("Download a model\t0", self.default_log.read_text())
        run = f"model acquire --model-id {NEW} --model-commit {COMMIT} --node spark-2 --manifest-out {self.manifest()} --yes"
        # The branch names the preview only; the run names the commit it printed. Then the page looks again.
        self.assertEqual(self.commands(), SCAN + [self.PLAN, self.CHECK, run] + SCAN)
        text = self.text(result)
        self.assertIn(f"1. Download {NEW} at commit cccccccccccc from Hugging Face to spark-2 (2 files, 212 GiB) and "
                      "check the SHA-256 of every file. The files become its home, the copy Pulsar keeps.", text)
        self.assertIn("2. Save the list of its files and their hashes (its manifest). A recipe written later for "
                      f"this model starts from this file: {self.manifest()} The archive", text)
        self.assertIn("The archive was searched and holds no copy of these files.", text)
        self.assertIn("Nothing is prepared for serving and nothing starts.", text)
        self.assertIn(f"✓ Done: {NEW} at commit cccccccccccc is on spark-2, downloaded and checked.", text)
        self.assertIn("No recipe uses these files yet, so this page cannot back them up or remove them.", text)
        # A long command breaks only between its arguments, each line but the last ending " \\".
        commands = text.replace(" \\ ", " ")
        self.assertIn(f"./pulsar model archive create --manifest {self.manifest()} --plan", commands)
        self.assertIn(f"./pulsar model remove --manifest {self.manifest()} --plan", commands)
        # The command shown is the command that ran, and nothing more.
        self.assertIn(f"Same as: ./pulsar {run} Models and disk space", commands)
        self.assertNotIn("--repo-root", text)
        self.assertTrue(self.manifest().parent.is_dir())
        self.assert_plain_choices()

    def test_cancel_and_back_run_nothing(self):
        self.fixture("acquire-plan", acquire_plan())
        for answers in (["Cancel", "Back"], ["esc", "Back"]):
            result = self.go(*answers)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [])
        for answers in ([DOWNLOAD, "esc", "Back"], [DOWNLOAD, NEW, "esc", "Back"], [DOWNLOAD, NEW, "main", "Back", "Back"]):
            result = self.run_menu(answers)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.commands(), SCAN)
        self.assertFalse(self.manifest().parent.exists())

    def test_a_refusal_of_a_second_copy_is_shown_as_the_command_said_it_and_nothing_runs(self):
        reason = ("an archive already holds org/new-model at " + COMMIT + " (/archive/pulsar-snapshots/x); nothing "
                  "was downloaded. Next: ./pulsar model restore --manifest /archive/pulsar-snapshots/x/manifest.json "
                  "--node spark-2 --plan")
        self.fixture("acquire-plan", envelope(error={"code": "prerequisite_failed", "message": reason}), rc=1)
        result = self.go("Continue", "Back")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), SCAN + [self.PLAN])
        text = self.text(result)
        self.assertIn(f"✗ {NEW} at main was not downloaded to spark-2: an archive already holds", text)
        self.assertIn("Next: ./pulsar model restore --manifest /archive/pulsar-snapshots/x/manifest.json", text)
        self.assertIn("Nothing was changed.", text)
        self.assertNotIn("Cancel", [label for menu in self.menus() for label in menu])

    def test_files_already_on_the_node_are_kept_without_a_download_and_a_saved_manifest_is_not_replaced(self):
        self.fixture("acquire-plan", acquire_plan("reuse", search=None))
        self.manifest().parent.mkdir(parents=True)
        from release_spec import build_snapshot_manifest
        kept = json.dumps(build_snapshot_manifest(model_id=NEW, snapshot_revision=COMMIT, files=[
            {"path": "weights.bin", "size": 3, "sha256": "b" * 64}]))
        self.manifest().write_text(kept)
        result = self.go("Keep the files found on spark-2", "Continue", "Back")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [f"model acquire --model-id {NEW} --model-commit {COMMIT} --node spark-2 --yes"])
        self.assertEqual(self.manifest().read_text(), kept)
        text = self.text(result)
        self.assertIn("Nothing is downloaded.", text)
        self.assertIn(f"This file exists and is never replaced: {self.manifest()} Nothing is prepared", text)
        self.assertIn(f"Its manifest was already in this file: {self.manifest()} No recipe uses", text)
        self.assertIn("; nothing was downloaded.", text)

    def test_a_file_that_is_not_this_models_manifest_is_never_used_and_never_replaced(self):
        from scripts.download_page import manifest_path
        # Two model names never share a path, whatever dashes they hold.
        self.assertNotEqual(manifest_path(self.root, "org--team/model", COMMIT),
                            manifest_path(self.root, "org/team--model", COMMIT))
        self.fixture("acquire-plan", acquire_plan())
        self.manifest().parent.mkdir(parents=True)
        from release_spec import build_snapshot_manifest
        rows = [{"path": "weights.bin", "size": 3, "sha256": "b" * 64}]
        # Another commit with the same first 12 characters, another model, a file that names this model and
        # commit but is not a valid manifest (the commands that take it would refuse it), and one that is no JSON.
        for other in (json.dumps(build_snapshot_manifest(model_id=NEW, snapshot_revision=COMMIT[:12] + "d" * 28,
                                                         files=rows)),
                      json.dumps(build_snapshot_manifest(model_id="org/other", snapshot_revision=COMMIT, files=rows)),
                      json.dumps({"model_id": NEW, "snapshot_revision": COMMIT, "files": []}), "not json"):
            self.manifest().write_text(other)
            result = self.go("Continue", "Back")
            self.assertEqual(result.returncode, 0, result.stderr)
            text = self.text(result)
            self.assertIn("exists and is not the manifest of this model and commit. This page never replaces a file. "
                          f"Move this file away, then choose this again: {self.manifest()} Nothing was changed.", text)
            self.assertEqual(self.ran(), [])
            self.assertEqual(self.manifest().read_text(), other)

    def test_the_review_tracks_the_manifest_even_if_the_name_and_commit_do_not_change(self):
        from release_spec import build_snapshot_manifest
        from scripts.download_page import plan

        def review():
            return plan(acquire_plan(), 0, model=NEW, ref="main", host="spark-2", node="n1",
                        repo_root=self.root, brief=True)[1]

        self.assertEqual(review()["save"], 1)
        self.manifest().parent.mkdir(parents=True)
        scopes = []
        for digest in ("b", "d"):
            kept = build_snapshot_manifest(model_id=NEW, snapshot_revision=COMMIT, files=[
                {"path": "weights.bin", "size": 3, "sha256": digest * 64}])
            self.manifest().write_text(json.dumps(kept))
            facts = review()
            self.assertEqual(facts["action"], "download")
            self.assertEqual(facts["save"], 0)
            scopes.append(facts["scope"])
        self.assertNotEqual(*scopes)

    def test_a_change_to_the_reviewed_node_files_or_archive_requires_a_new_decision(self):
        for change in ("node", "size", "path", "digest", "archive", "folder", "revision", "missing file identity"):
            with self.subTest(change=change):
                self.fixture("acquire-plan", acquire_plan(), nth=1)
                updated = acquire_plan()
                plan = updated["result"]
                weights = plan["source"]["files"][1]
                if change == "node":
                    plan["selected_node"] = "n2"
                elif change == "size":
                    weights["size"] += 1  # Same displayed size.
                elif change == "path":
                    weights["path"] = "other.bin"
                elif change == "digest":
                    weights["sha256"] = "d" * 64
                elif change == "archive":
                    plan["archive_search"]["state"] = "unreadable"
                elif change == "folder":
                    plan["archive_search"]["root"] = "/other-backup"
                elif change == "revision":
                    plan["source"]["snapshot_revision"] = "d" * 40
                else:
                    del weights["sha256"]
                self.fixture("acquire-plan", updated, nth=2)
                result = self.go("Download 212 GiB to spark-2", "Continue", "Back")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.ran(), [])
                self.assertEqual(self.commands(), SCAN + [self.PLAN, self.CHECK] + SCAN)
                self.assertIn("changed after the plan was shown", self.text(result))
                self.assertFalse(self.manifest().exists())

    def test_a_new_verification_of_the_same_home_is_allowed_but_a_different_home_is_not(self):
        for moved in (False, True):
            with self.subTest(moved=moved):
                self.fixture("acquire-plan", acquire_plan("reuse", search=None), nth=1)
                updated = acquire_plan("reuse", search=None)
                checked = updated["result"]["home"]
                checked["verified_at"] = "2026-06-01T01:02:03Z"
                if moved:
                    checked["path"] = "/models/other"
                self.fixture("acquire-plan", updated, nth=2)
                result = self.go("Keep the files found on spark-2", "Continue", "Back")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(self.ran()), 0 if moved else 1)
                self.assertEqual("changed after the plan was shown" in self.text(result), moved)

    def test_reuse_rechecks_any_archive_search_in_addition_to_the_existing_home(self):
        for change in ("added", "removed", "state", "root", "identity"):
            with self.subTest(change=change):
                original = acquire_plan("reuse", search=None if change == "added" else "searched")
                updated = acquire_plan("reuse", search=None if change == "removed" else "searched")
                search = updated["result"]["archive_search"]
                if change == "state":
                    search["state"] = "unreadable"
                elif change == "root":
                    search["root"] = "/other-backup"
                elif change == "identity":
                    search["snapshot_revision"] = "e" * 40
                self.fixture("acquire-plan", original, nth=1)
                self.fixture("acquire-plan", updated, nth=2)
                result = self.go("Keep the files found on spark-2", "Continue", "Back")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.ran(), [])
                self.assertEqual(self.commands(), SCAN + [self.PLAN, self.CHECK] + SCAN)
                self.assertIn("changed after the plan was shown", self.text(result))

    def test_a_readable_mismatch_names_what_the_preview_did_not_confirm(self):
        from scripts.download_page import plan
        for field, reason in (("commit", "requested commit"), ("source", "valid file list"),
                              ("search", "archive search"), ("home", "existing home")):
            with self.subTest(field=field):
                preview = acquire_plan("reuse")
                document = preview["result"]
                if field == "source":
                    del document["source"]
                elif field == "search":
                    document["archive_search"]["model_id"] = "org/other"
                elif field == "home":
                    document["home"]["node_id"] = "n2"
                text, facts = plan(preview, 0, model=NEW, ref="d" * 40 if field == "commit" else COMMIT,
                                   host="spark-2", node="n1", repo_root=self.root)
                self.assertEqual(facts["action"], "blocked")
                self.assertIn(reason, " ".join(text.split()))
                self.assertNotIn("could not be read", text)

    def test_an_initial_preview_for_a_different_machine_never_offers_a_download(self):
        self.fixture("acquire-plan", acquire_plan(host="n2"))
        result = self.go("Continue", "Back")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), SCAN + [self.PLAN])
        self.assertNotIn("Cancel", [label for menu in self.menus() for label in menu])
        self.assertIn("the preview did not confirm the selected machine", self.text(result))
        self.assertNotIn("could not be read", self.text(result))
        self.assertFalse(self.manifest().exists())

    def test_files_that_were_to_be_kept_and_are_gone_at_the_run_never_become_a_download(self):
        # Approved: keep the files found. Before the run the command's own preview says download.
        self.fixture("acquire-plan", acquire_plan("reuse", search=None), nth=1)
        self.fixture("acquire-plan", acquire_plan("download"), nth=2)
        result = self.go("Keep the files found on spark-2", "Continue", "Back")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [])
        self.assertEqual(self.commands(), SCAN + [self.PLAN, self.CHECK] + SCAN)
        text = self.text(result)
        self.assertIn("✗ Nothing ran: what the command would do changed after the plan was shown. Choose this again "
                      "to see the plan as it is now.", text)
        self.assertNotIn("Done:", text)
        # A preview that fails at that moment stops the run the same way.
        self.fixture("acquire-plan", acquire_plan(), nth=1)
        self.fixture("acquire-plan", envelope(error={"code": "prerequisite_failed", "message": "no"}), rc=1, nth=2)
        result = self.go("Download 212 GiB to spark-2", "Continue", "Back")
        self.assertEqual(self.ran(), [])
        self.assertIn("✗ Nothing ran:", self.text(result))

    def test_with_no_node_that_answered_it_offers_no_node_and_runs_nothing(self):
        nodes = [node(identity, host, unread=True) for identity, host in (("n0", "spark-1"), ("n1", "spark-2"))]
        self.fixture("files", envelope(files([], nodes=nodes)))
        result = self.run_menu([DOWNLOAD, NEW, "main", "Continue", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("No machine answered the check, so there is nowhere to download to.", self.text(result))
        self.assertNotIn("Which machine should keep the files?", [menu[0] for menu in self.menus()])
        self.assertEqual(self.commands(), SCAN)

    def test_what_is_typed_never_reaches_a_command_unless_it_is_a_model_name_and_a_ref(self):
        for answers, words in (([DOWNLOAD, "org/new model; rm", "Continue", "Back"], "That is not a model name."),
                               ([DOWNLOAD, "--yes", "Continue", "Back"], "That is not a model name."),
                               ([DOWNLOAD, NEW, "--plan", "Continue", "Back"], "That is not a commit, a branch or a tag.")):
            result = self.run_menu(answers)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(words, self.text(result))
        self.assertEqual(self.ran(), [])
        self.assertFalse(any("acquire" in line for line in self.commands()))

    def test_a_failed_or_unreadable_step_is_said_and_the_archive_that_could_not_be_read_too(self):
        self.fixture("acquire-plan", acquire_plan(search="unreadable"))
        self.fixture("acquire", rc=1)
        result = self.go("Download 212 GiB to spark-2", "Continue", "Back")
        self.assertEqual(result.returncode, 0, result.stderr)
        text = self.text(result)
        self.assertIn("Not checked: The archive location could not be read in full, so whether it holds these files "
                      "is unknown.", text)
        self.assertIn(f"✗ {NEW} at commit cccccccccccc was not put on spark-2. The reason is above.", text)
        self.assertNotIn("✓ Done", text)
        # A preview that is not the plan this page reads never offers a run.
        self.fixture("acquire-plan", envelope({"kind": "pulsar-acquisition-plan", "snapshot_revision": "main"}))
        result = self.go("Continue", "Back")
        self.assertIn("its preview could not be read", self.text(result))
        self.assertEqual(self.ran(), [])


if __name__ == "__main__":
    unittest.main()
