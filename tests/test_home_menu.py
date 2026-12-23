"""Interactive ./pulsar menu: the intent home, its status from saved records, and Help."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

HOME = ["Pulsar Inference Stack", "Serve a model…", "Running services…", "Models…", "Storage…", "Cluster…",
        "Help and troubleshooting…", "Exit"]
MODELS = ["Home › Models", "Browse catalog…", "Models on this cluster…", "Download a model without a recipe…",
          "Register existing model files…", "Refresh model information", "Back"]
FIRST_RUN = ["Pulsar Inference Stack", "Set up this cluster…", "Browse catalog (read-only)…",
             "Help and troubleshooting…", "Exit"]
SSH_PENDING = [FIRST_RUN[0], "Complete SSH setup…", FIRST_RUN[2], "View saved cluster information", *FIRST_RUN[3:]]
HELP = ["Help and troubleshooting", "Run diagnostics", "How serving works", "Glossary", "Status labels",
        "Command reference", "Back"]
HELP_AFTER_SETUP = [HELP[0], "Diagnose startup problems…", *HELP[1:]]
sys.path.insert(0, str(ROOT))
from tests.test_cluster_menu import FORBIDDEN  # noqa: E402
from tests.test_setup_status import schema1, schema2_enrolled  # noqa: E402


def enrolled_two_node():
    return schema2_enrolled(hostnames=["fixture-local", "fixture-remote"])


def never_checked(prefix):
    """A catalog projection entry with no saved check."""
    return {"spec_id": prefix * 64, "model_id": "org/model", "snapshot_revision": "0" * 40,
            "geometry": {"nodes": 1, "tp": 1, "pp": 1}, "local_state": "unknown", "archive_state": "unknown",
            "checked_at": None, "observation_age_seconds": None, "blockers": [], "home": None,
            "archive": None, "prepared_copies": []}


def ready(prefix):
    """An entry whose saved check, two hours old, found every file prepared."""
    return {**never_checked(prefix), "local_state": "ready", "checked_at": "2026-09-05T00:00:00Z",
            "observation_age_seconds": 7200,
            "home": {"node_id": "n0", "path": "/fixture/home", "verified_at": "2026-09-05T00:00:00Z"}}


def utc(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class MenuHarness(unittest.TestCase):
    """The home menu with doubles for ui.sh, pulsar, the catalog and node tools."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        scripts = self.root / "scripts"
        scripts.mkdir()
        (self.root / "releases").mkdir()
        shutil.copyfile(ROOT / "scripts/home.sh", scripts / "home.sh")
        shutil.copyfile(ROOT / "scripts/menu-settings.sh", scripts / "menu-settings.sh")
        shutil.copyfile(ROOT / "scripts/interrupt.sh", scripts / "interrupt.sh")
        os.chmod(scripts / "home.sh", 0o755)
        self.choose_log = self.root / "choose.log"
        self.answers = self.root / "answers"
        self.pulsar_log = self.root / "pulsar.log"
        # A parameterized ui.sh double: each menu takes the next answer, as an
        # option index, its label, "esc" or "ctrl-c"; a menu past the answers is an error.
        (scripts / "ui.sh").write_text(r'''
emit_frame() { cat; }
_ui_terminal_columns() { return 1; }
_ui_terminal_rows() { [ -n "${LINES:-}" ] || return 1; printf '%s\n' "$LINES"; }
require_gum() { :; }
ui_keep_styles() { :; }
choose_index() {
  local n answer option
  # Record the first line of each card. Terminal tests check descriptions and group spacing.
  { for option in "$@"; do printf '%s\n' "${option%%$'\n'*}"; done; printf '\n'; } >> "$CHOOSE_LOG"
  n=$(cat "$ANSWERS.n" 2>/dev/null || echo 0); echo $((n + 1)) > "$ANSWERS.n"
  answer=$(sed -n "$((n + 1))p" "$ANSWERS")
  case "$answer" in
    "") echo "UNEXPECTED MENU" >> "$CHOOSE_LOG"; return 1 ;;
    esc) return 1 ;;
    ctrl-c) return 130 ;;
    enter) printf '%s\n' "${PULSAR_CHOOSE_DEFAULT:-0}" ;;
    [0-9]*) printf '%s\n' "$answer" ;;
    *)
      local index=0
      shift
      for option in "$@"; do
        [ "${option%%$'\n'*}" != "$answer" ] || { printf '%s\n' "$index"; return 0; }
        index=$((index+1))
      done
      echo "UNEXPECTED MENU ANSWER: $answer" >> "$CHOOSE_LOG"; return 1 ;;
  esac
}
# Long output: PAGE_LOG records each spinner title ("" for none).
page_output() { [ -z "${PAGE_LOG:-}" ] || printf '%s\n' "$1" >> "$PAGE_LOG"; shift; "$@"; }
# The real hold: one menu with a single Continue.
wait_continue() {
  local rc=0
  choose_index "${1:-Review the output above}" "Continue" >/dev/null || rc=$?
  [ "$rc" -ne 130 ] || return 130
}
''')
        # Every menu action is a pulsar command or a menu script; the double
        # records it and exits with the next PULSAR_RC status (default 0).
        pulsar = self.root / "pulsar"
        pulsar.write_text('#!/usr/bin/env bash\n'
                          # The catalog is read as the real ./pulsar reads it, after .env is loaded.
                          'case "${1:-} ${2:-}" in "models list"|"models show"|"models results")\n'
                          '  shift; PULSAR_CATALOG_READ=pulsar exec python3 -m model_library.catalog "$@" ;; esac\n'
                          'printf "%s\\n" "$*${PULSAR_CATALOG_BROWSE:+ (browse)}" >> "$PULSAR_LOG"\n'
                          'n=$(wc -l < "$PULSAR_LOG")\n'
                          'rc=$(printf "%s" "${PULSAR_RC:-0}" | cut -d, -f"$n")\n'
                          'case "$*" in "topology setup")\n'
                          '  if [ "${rc:-0}" = 0 ] && [ -n "${SETUP_TOPOLOGY:-}" ]; then\n'
                          '    cp "$SETUP_TOPOLOGY" .cluster-topology.json\n'
                          '  fi ;;\n'
                          '  "topology forget") [ "${rc:-0}" != 0 ] || rm -f .cluster-topology.json ;;\n'
                          '  "models menu") [ -z "${CATALOG_AFTER:-}" ] || cp "$CATALOG_AFTER" "$CATALOG_FILE" ;;\n'
                          # Each inventory and budget run saves its observation.
                          '  "inventory menu") [ -z "${INVENTORY_AFTER:-}" ] \\\n'
                          '    || cp "$INVENTORY_AFTER" "$PULSAR_SERVICE_INVENTORY_FILE" ;;\n'
                          '  "models files") [ -z "${BUDGET_AFTER:-}" ] \\\n'
                          '    || cp "$BUDGET_AFTER" "$PULSAR_STORAGE_BUDGET_FILE" ;; esac\n'
                          'exit "${rc:-0}"\n')
        pulsar.chmod(0o755)
        # The Cluster menu and the topology menu are their own scripts.
        for name, word in (("cluster-menu.sh", "cluster menu"), ("topology.sh", "topology"),
                           ("serve-menu.sh", "serve menu"), ("services-menu.sh", "services menu"),
                           ("models-menu.sh", "models menu"), ("why-not-start.sh", "why menu")):
            script = scripts / name
            script.write_text(f'#!/usr/bin/env bash\necho "{word} $*" >> "$PULSAR_LOG"\n'
                              '[ -z "${CHANGES_AFTER:-}" ] || cp "$CHANGES_AFTER" "$PULSAR_CLUSTER_CHANGES_FILE"\n'
                              # Running services… saves the inventory it takes.
                              + ('[ -z "${INVENTORY_AFTER:-}" ] || cp "$INVENTORY_AFTER" '
                                 '"$PULSAR_SERVICE_INVENTORY_FILE"\n' if name == "services-menu.sh" else '')
                              # Model management saves the storage budget it reads.
                              + ('[ -z "${BUDGET_AFTER:-}" ] || cp "$BUDGET_AFTER" '
                                 '"$PULSAR_STORAGE_BUDGET_FILE"\n' if name == "models-menu.sh" else '')
                              + 'exit "${MENU_RC:-0}"\n')
            script.chmod(0o755)
        for name in ("detect-fabric.sh", "topology-ssh-trust.sh", "cluster-overview.sh"):
            probe = scripts / name
            probe.write_text('#!/usr/bin/env bash\necho "probe: $0" >> "$PULSAR_LOG"\nexit 1\n')
            probe.chmod(0o755)
        # The catalog is a double, so the menu never reads this checkout's
        # releases or saved records: `catalog list --json` prints CATALOG_FILE
        # (an empty catalog by default) or fails with CATALOG_RC. Node tools
        # record a probe.
        binary = self.root / "bin"
        binary.mkdir()
        self.catalog_log = self.root / "catalog.log"
        self.catalog = self.root / "catalog.json"
        self.catalog.write_text(json.dumps({"entries": []}))
        (self.root / "saved").mkdir()
        self.saved_inventory = self.root / "saved/service-inventory.json"
        self.saved_budget = self.root / "saved/storage-budget.json"
        self.saved_changes = self.root / "saved/cluster-changes.json"
        python = binary / "python3"
        python.write_text('#!/usr/bin/env bash\n'
                          'if [ "${1:-}" = -m ] && [ "${2:-}" = model_library.catalog ]; then\n'
                          '  [ "${PULSAR_CATALOG_READ:-}" = pulsar ] || { echo "home read the catalog without '
                          './pulsar models, so without .env" >&2; exit 97; }\n'
                          '  shift 2; printf "%s\\n" "$*" >> "$CATALOG_LOG"\n'
                          '  [ "${CATALOG_RC:-0}" = 0 ] || { echo "error: fixture catalog" >&2; exit "$CATALOG_RC"; }\n'
                          '  exec cat "$CATALOG_FILE"\n'
                          'fi\n'
                          # The status runs for real; its arguments are recorded.
                          'if [ "${1:-}" = -m ] && [ "${2:-}" = scripts.cluster_status ] '
                          '&& [ -n "${OBSERVATIONS_LOG:-}" ]; then\n'
                          '  printf "%s\\n" "${*:3}" >> "$OBSERVATIONS_LOG"\n'
                          f'fi\nexec {sys.executable} "$@"\n')
        python.chmod(0o755)
        for name in ("ssh", "docker", "curl", "nvidia-smi", "hf"):
            (binary / name).write_text('#!/usr/bin/env bash\necho "probe: $0" >> "$PULSAR_LOG"\nexit 1\n')
            (binary / name).chmod(0o755)

    def enroll(self, topology=None):
        (self.root / ".cluster-topology.json").write_text(json.dumps(topology or enrolled_two_node()))

    def run_home(self, answers, **extra):
        self.answers.write_text("".join(f"{answer}\n" for answer in answers))
        env = {
            **os.environ,
            "PYTHONPATH": str(ROOT),
            "PULSAR_FORCE_MENU": "1",
            "PULSAR_SETUP_STATUS_PY": str(ROOT / "scripts/setup_status.py"),
            "CHOOSE_LOG": str(self.choose_log),
            "ANSWERS": str(self.answers),
            "PULSAR_LOG": str(self.pulsar_log),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PATH": f"{self.root / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "CATALOG_LOG": str(self.catalog_log),
            "CATALOG_FILE": str(self.catalog),
            # The saved records; absent until a test writes them.
            "PULSAR_SERVICE_INVENTORY_FILE": str(self.saved_inventory),
            "PULSAR_STORAGE_BUDGET_FILE": str(self.saved_budget),
            "PULSAR_CLUSTER_CHANGES_FILE": str(self.saved_changes),
        }
        for name in ("PULSAR_COLD_ROOT", "CLUSTER_TOPOLOGY_FILE", "VLLM_API_KEY", "API_KEY", "PULSAR_COLOR",
                     "PULSAR_MENU_SESSION", "PULSAR_HOME_FOCUS", "PULSAR_CHOOSE_DEFAULT",
                     "PULSAR_HOME_SETUP_FAILED", "LINES"):
            env.pop(name, None)
        env.update(extra)
        result = subprocess.run(
            ["bash", str(self.root / "scripts/home.sh")],
            env=env, cwd=str(self.root), text=True, capture_output=True, timeout=60,
        )
        self.assertNotIn("UNEXPECTED MENU", self.choose_log.read_text() if self.choose_log.exists() else "")
        return result

    def again(self):
        """Forget the answers and menus of the last run."""
        self.answers.with_suffix(".n").unlink(missing_ok=True)
        self.choose_log.unlink(missing_ok=True)

    def menus(self):
        text = self.choose_log.read_text()
        return [block.splitlines() for block in text.strip().split("\n\n") if block.strip()]

    def commands(self):
        return self.pulsar_log.read_text().splitlines() if self.pulsar_log.exists() else []


class FirstRun(MenuHarness):
    def test_first_run_offers_setup_read_only_browsing_and_help(self):
        result = self.run_home(["Exit"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [FIRST_RUN])
        self.assertEqual(self.commands(), [])
        self.assertIn("Cluster membership is not configured.", result.stdout)
        self.assertIn("Next: Set up this cluster…", " ".join(result.stdout.split()))
        self.assertFalse((self.root / ".env").exists())

    def test_escape_and_interrupt_before_setup_run_nothing(self):
        for key, expected in (("esc", 0), ("ctrl-c", 130)):
            with self.subTest(key=key):
                self.again()
                result = self.run_home([key])
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertEqual(self.menus(), [FIRST_RUN])
                self.assertEqual(self.commands(), [])

    def test_set_up_this_cluster_runs_guided_setup(self):
        result = self.run_home(["Set up this cluster…", "Exit"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), ["topology setup"])
        self.assertNotIn("Setup step did not complete", result.stdout)
        self.assertEqual(len(self.menus()), 2)

    def test_saved_membership_without_identities_offers_only_the_remaining_setup_step(self):
        self.enroll(schema1(2))
        result = self.run_home(["Complete SSH setup…", "Exit"], PULSAR_COLD_ROOT="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [SSH_PENDING, SSH_PENDING])
        text = " ".join(result.stdout.split())
        self.assertIn("Cluster 2 machines SSH setup incomplete", text)
        self.assertIn("Next: Complete SSH setup…", text)
        self.assertNotIn("Topology", text)
        self.assertNotIn("SSH trust", text)
        # Guided setup reuses the saved membership and records the identities.
        self.assertEqual(self.commands(), ["topology setup"])

    def test_saved_information_returns_to_home_without_setup_or_probes(self):
        self.enroll(schema1(2))
        pages = self.root / "pages.log"
        result = self.run_home(["View saved cluster information", "Help and troubleshooting…", "esc", "Exit"],
                               PAGE_LOG=str(pages))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [SSH_PENDING, SSH_PENDING, HELP, SSH_PENDING])
        self.assertEqual(self.commands(), ["topology show"])
        self.assertEqual(pages.read_text(), "\n")
        self.assertEqual(result.stdout.count("Next: Complete SSH setup…"), 3)

    def test_local_membership_alone_opens_serving_without_ssh_setup(self):
        self.enroll(schema1(1))
        saved = self.root / ".cluster-topology.json"
        before = saved.read_bytes()
        result = self.run_home(["Serve a model…", "Exit"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [HOME, HOME])
        self.assertEqual(self.commands(), ["serve menu "])
        self.assertEqual(self.catalog_log.read_text(), "list --json\n" * 2)
        self.assertEqual(saved.read_bytes(), before)

    def test_failed_saved_information_returns_home_and_ctrl_c_exits(self):
        self.enroll(schema1(2))
        result = self.run_home(["View saved cluster information", "enter"], PULSAR_RC="1,130")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(self.menus(), [SSH_PENDING, SSH_PENDING])
        self.assertEqual(self.commands(), ["topology show", "topology show"])
        self.assertNotIn("Setup step did not complete", result.stdout)

    def test_a_saved_information_cursor_does_not_follow_a_reused_row(self):
        # SSH setup finished while the report was open. Its former row now opens Models.
        self.enroll()
        result = self.run_home(["enter", "esc"], PULSAR_HOME_FOCUS="saved_cluster")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [HOME, HOME])
        self.assertEqual(self.commands(), ["serve menu "])

    def test_invalid_membership_offers_forget_instead_of_setup(self):
        (self.root / ".cluster-topology.json").write_text("{broken")
        result = self.run_home(["Forget invalid cluster configuration…", "Exit"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[0], [FIRST_RUN[0], "Forget invalid cluster configuration…", *FIRST_RUN[2:]])
        self.assertEqual(self.commands(), ["topology forget"])
        text = " ".join(result.stdout.split())
        self.assertIn("Saved cluster membership is invalid, and setup cannot replace it.", text)
        self.assertIn("Next: Forget invalid cluster configuration…", text)
        # After forget, home is back at the first run, offering setup.
        self.assertEqual(self.menus()[1], FIRST_RUN)
        self.assertNotIn("./pulsar topology forget", result.stdout)

    def test_a_missing_platform_reference_does_not_offer_to_forget_valid_membership(self):
        self.enroll()
        saved = self.root / ".cluster-topology.json"
        before = saved.read_bytes()
        result = self.run_home(["esc"], PULSAR_PLATFORM_FILE=str(self.root / "missing.json"))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("platform reference file is missing", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(self.choose_log.exists())
        self.assertEqual(self.commands(), [])
        self.assertEqual(saved.read_bytes(), before)

    def test_catalog_details_are_read_only_and_return_to_the_menu(self):
        result = self.run_home(["Browse catalog (read-only)…", "Exit"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), ["models menu --read-only"])
        menus = self.menus()
        self.assertEqual(len(menus), 2)
        self.assertEqual(menus[0], menus[1])

    def test_first_run_catalog_error_can_be_interrupted(self):
        result = self.run_home(["1", "ctrl-c"], PULSAR_RC="2")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(self.menus()[1], ["Catalog error", "Continue"])
        self.assertEqual(len(self.menus()), 2)

    def test_a_failed_setup_step_is_reported_before_the_menu_returns(self):
        result = self.run_home(["0", "Exit"], PULSAR_RC="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), ["topology setup"])
        self.assertIn("✗ Setup step did not complete; details above", result.stdout)
        # Show a compact summary after a failed step so its result stays in view.
        self.assertLess(result.stdout.index("✗ Setup step"), result.stdout.index("No saved cluster membership"))
        self.assertEqual(result.stdout.count("Cluster membership is not configured."), 1)
        self.assertLess(result.stdout.index("Cluster membership is not configured."),
                        result.stdout.index("✗ Setup step"))

    def test_ctrl_c_during_a_setup_step_leaves_the_menu(self):
        result = self.run_home(["0"], PULSAR_RC="130")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertNotIn("Setup step did not complete", result.stdout)

    def test_ctrl_c_during_read_only_inspection_exits(self):
        result = self.run_home(["1"], PULSAR_RC="130")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(len(self.menus()), 1)

    def test_completing_setup_opens_the_intent_home_without_saving_archives(self):
        topology = self.root / "enrolled.json"
        topology.write_text(json.dumps(enrolled_two_node()))
        result = self.run_home(["0", "Exit"], SETUP_TOPOLOGY=str(topology))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), ["topology setup"])
        self.assertEqual([self.menus()[0], self.menus()[1]], [FIRST_RUN, HOME])
        self.assertFalse((self.root / ".env").exists())
        # The changed status is printed again before the new home.
        self.assertEqual(result.stdout.count("Cluster   not confirmed"), 1)
        self.assertEqual(result.stdout.count("Cluster    2 machines"), 1)
        self.assertLess(result.stdout.index("Cluster   not confirmed"), result.stdout.index("Cluster    2 machines"))


class Help(MenuHarness):
    def test_help_and_troubleshooting_runs_diagnostics_and_opens_each_guide(self):
        pages = self.root / "pages.log"
        result = self.run_home(["Help and troubleshooting…", "0", "1", "2", "3", "4", "Back", "Exit"],
                               PAGE_LOG=str(pages))
        self.assertEqual(result.returncode, 0, result.stderr)
        menus = self.menus()
        self.assertEqual(menus[1], HELP)
        self.assertEqual([menu[0] for menu in menus],
                         ["Pulsar Inference Stack"] + ["Help and troubleshooting"] * 6 + ["Pulsar Inference Stack"])
        self.assertEqual(self.commands(), ["doctor", "help workflow", "help terms", "help labels", "help"])
        # Every page goes to the pager; only diagnostics, which probe nodes, show a spinner.
        self.assertEqual(pages.read_text(), "Running diagnostics…\n\n\n\n\n")
        self.assertNotIn("probe:", self.pulsar_log.read_text())

    def test_help_returns_home_on_esc_and_a_failed_page_returns_to_help(self):
        self.enroll()
        result = self.run_home(["Help and troubleshooting…", "Glossary", "esc", "Exit"], PULSAR_RC="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), ["help terms"])
        self.assertEqual([menu[0] for menu in self.menus()],
                         ["Pulsar Inference Stack", "Help and troubleshooting", "Help and troubleshooting",
                          "Pulsar Inference Stack"])
        self.assertEqual(self.menus()[-1], HOME)

    def test_after_setup_help_first_offers_why_a_model_will_not_start(self):
        self.enroll()
        result = self.run_home(["Help and troubleshooting…", "Diagnose startup problems…", "Back", "Exit"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[1], HELP_AFTER_SETUP)
        self.assertEqual(self.commands(), ["why menu "])
        # Before setup there is no model to start, so it is not offered.
        self.again()
        (self.root / ".cluster-topology.json").unlink()
        self.run_home(["Help and troubleshooting…", "Back", "Exit"])
        self.assertEqual(self.menus()[1], HELP)

    def test_ctrl_c_in_help_or_its_page_exits_130(self):
        for answers, rc, menus in ((["Help and troubleshooting…", "ctrl-c"], "0", 2),
                                   (["Help and troubleshooting…", "1"], "130", 2)):
            with self.subTest(answers=answers):
                self.again()
                result = self.run_home(answers, PULSAR_RC=rc)
                self.assertEqual(result.returncode, 130, result.stderr)
                self.assertEqual(len(self.menus()), menus)

    def test_help_after_setup_offers_only_diagnosis_diagnostics_and_the_guides(self):
        self.enroll()
        result = self.run_home(["Help and troubleshooting…", *HELP_AFTER_SETUP[1:], "Exit"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [HOME] + [HELP_AFTER_SETUP] * 7 + [HOME])
        self.assertEqual(self.commands(), ["why menu ", "doctor", "help workflow", "help terms", "help labels", "help"])

    def test_help_and_home_restore_the_choice_when_a_child_returns(self):
        self.enroll()
        result = self.run_home(["Help and troubleshooting…", "Status labels", "enter", "Back", "enter", "Back", "Exit"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), ["help labels", "help labels"])
        self.assertEqual(self.menus(), [HOME, HELP_AFTER_SETUP, HELP_AFTER_SETUP, HELP_AFTER_SETUP, HOME,
                                        HELP_AFTER_SETUP, HOME])

    def test_home_from_browse_catalog_skips_models_without_an_error(self):
        self.enroll()
        result = self.run_home(["Models…", "Browse catalog…", "Exit"], PULSAR_RC="90")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [HOME, MODELS, HOME])
        self.assertEqual(self.commands(), ["models menu (browse)"])
        self.assertNotIn("could not be displayed", result.stdout)

    def test_a_catalog_error_under_models_waits_before_the_menu_returns(self):
        self.enroll()
        result = self.run_home(["Models…", "Browse catalog…", "0", "Back", "Exit"], PULSAR_RC="2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [HOME, MODELS, ["Catalog error", "Continue"], MODELS, HOME])
        self.assertEqual(self.commands(), ["models menu (browse)"])
        self.assertIn("✗ The catalog could not be displayed; review the error above.\n  exit 2\n", result.stdout)


class Home(MenuHarness):
    def setUp(self):
        super().setUp()
        self.enroll()

    def test_home_offers_the_six_intents_and_exit(self):
        result = self.run_home(["Exit"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [HOME])
        # Opening home probes nothing: no command, and the catalog is listed once.
        self.assertEqual(self.commands(), [])
        self.assertEqual(self.catalog_log.read_text(), "list --json\n")
        self.assertEqual(list((self.root / "saved").iterdir()), [])

    def test_each_intent_opens_its_own_flow(self):
        result = self.run_home(["Serve a model…", "Running services…", "Models…", "Models on this cluster…",
                                "Back", "Storage…", "Cluster…", "Exit"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), ["serve menu ", "services menu ", "models menu --local", "models menu --storage",
                                           "cluster menu "])
        self.assertEqual(self.menus(), [HOME, HOME, HOME, MODELS, MODELS, HOME, HOME, HOME])

    def test_services_still_opens_when_renamed_and_the_first_row_is_omitted(self):
        # Vary the menu in the fixture copy only. A fixed index would now open Serve.
        home = self.root / "scripts/home.sh"
        lines = home.read_text().splitlines(keepends=True)
        menu = "".join(line for line in lines if not line.lstrip().startswith("home_choice serve "))
        home.write_text(menu.replace("Running services…", "Inspect services…"))
        result = self.run_home(["Inspect services…", "esc"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [[HOME[0], "Inspect services…", *HOME[3:]]] * 2)
        self.assertEqual(self.commands(), ["services menu "])

    def test_models_and_catalog_use_only_saved_records_from_a_new_session(self):
        session = self.root / "session"
        session.mkdir()
        result = self.run_home(["Models…", "Browse catalog…", "esc", "Exit"], PULSAR_MENU_SESSION=str(session))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [HOME, MODELS, MODELS, HOME])
        self.assertEqual(self.commands(), ["models menu (browse)"])
        self.assertFalse((session / "storage-request").exists())
        self.assertEqual(self.catalog_log.read_text(), "list --json\n" * 2)
        self.assertEqual(list((self.root / "saved").iterdir()), [])

    def test_browsing_after_storage_requests_no_additional_collection(self):
        session = self.root / "session"
        session.mkdir()
        # Only the Storage destination can request a collector.
        manager = self.root / "scripts/models-menu.sh"
        manager.write_text(manager.read_text().replace('exit "${MENU_RC:-0}"',
                           'if [ "$1" = --storage ]; then echo view >> "$PULSAR_MENU_SESSION/storage-request"; fi'))
        result = self.run_home(["Storage…", "Models…", "Browse catalog…", "Back", "Exit"],
                               PULSAR_MENU_SESSION=str(session))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [HOME, HOME, MODELS, MODELS, HOME])
        self.assertEqual((session / "storage-request").read_text(), "view\n")
        self.assertEqual(self.commands(), ["models menu --storage", "models menu (browse)"])

    def test_models_cancel_and_interrupt_never_start_management(self):
        for answers, code in ((["esc", "Exit"], 0), (["Back", "Exit"], 0), (["ctrl-c"], 130)):
            with self.subTest(answers=answers):
                self.again()
                result = self.run_home(["Models…", *answers])
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(self.menus(), [HOME, MODELS] + ([HOME] if not code else []))
                self.assertEqual(self.commands(), [])

    def test_catalog_error_and_interruption_return_to_their_caller(self):
        result = self.run_home(["Models…", "Browse catalog…", "Continue", "Back", "Exit"], PULSAR_RC="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [HOME, MODELS, ["Catalog error", "Continue"], MODELS, HOME])
        self.again()
        result = self.run_home(["Models…", "Browse catalog…"], PULSAR_RC="130")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(self.menus(), [HOME, MODELS])
        self.assertEqual(self.commands(), ["models menu (browse)"] * 2)

    def test_model_tasks_dispatch_without_visiting_the_other_choices(self):
        result = self.run_home(["Models…", "Download a model without a recipe…", "Register existing model files…",
                                "Refresh model information", "Back", "Exit"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [HOME, MODELS, MODELS, MODELS, MODELS, HOME])
        self.assertEqual(self.commands(), ["models menu --download", "models menu --register", "models menu --refresh"])

    def test_model_management_returns_to_models_and_preserves_both_cursors(self):
        result = self.run_home(["Models…", "Models on this cluster…", "enter", "Back", "enter", "esc", "Exit"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [HOME, MODELS, MODELS, MODELS, HOME, MODELS, HOME])
        self.assertEqual(self.commands(), ["models menu --local"] * 2)

    def test_interrupt_from_model_management_exits_both_routes(self):
        for answers in (["Models…", "Models on this cluster…"], ["Storage…"]):
            with self.subTest(answers=answers):
                self.again()
                self.pulsar_log.write_text("")
                result = self.run_home(answers, MENU_RC="130")
                self.assertEqual(result.returncode, 130, result.stderr)
                expected = "models menu --storage" if answers[0] == "Storage…" else "models menu --local"
                self.assertEqual(self.commands(), [expected])

    def test_storage_returns_directly_to_home_unless_interrupted(self):
        for code in (0, 1, 90, 130):
            with self.subTest(storage=code):
                self.again()
                self.pulsar_log.write_text("")
                result = self.run_home(["Storage…", "Exit"], PULSAR_MENU_SESSION=str(self.root), MENU_RC=str(code))
                self.assertEqual(result.returncode, 130 if code == 130 else 0, result.stderr)
                self.assertEqual(self.menus(), [HOME] * (1 if code == 130 else 2))
                self.assertEqual(self.commands(), ["models menu --storage"])

    def test_serve_a_model_returns_home_and_ctrl_c_there_exits(self):
        result = self.run_home(["Serve a model…"], MENU_RC="130")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(self.commands(), ["serve menu "])

    def test_ctrl_c_at_home_or_in_a_menu_exits_with_130(self):
        result = self.run_home(["Cluster…", "ctrl-c"])
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(len(self.menus()), 2)
        self.again()
        result = self.run_home(["Cluster…"], MENU_RC="130")
        self.assertEqual(result.returncode, 130, result.stderr)

    def test_unset_archives_do_not_restrict_home(self):
        result = self.run_home(["Exit"], PULSAR_COLD_ROOT="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [HOME])
        self.assertNotIn("Attention", result.stdout)

    def test_catalog_read_failure_and_interruption_while_loading_the_summary(self):
        result = self.run_home(["Exit"], CATALOG_RC="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [HOME])
        self.assertNotIn("no model has files recorded", result.stdout)
        self.again()
        result = self.run_home([], CATALOG_RC="130")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertFalse(self.choose_log.exists())
        self.assertEqual(self.commands(), [])

    def test_every_visit_shows_the_summary_even_when_no_record_changed(self):
        result = self.run_home(["Help and troubleshooting…", "Back", "Running services…", "Exit"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.menus()), 4)
        self.assertEqual(result.stdout.count("Cluster    2 machines"), 3)
        self.assertEqual(result.stdout.count("Services   "), 3)
        self.assertEqual(result.stdout.count("Storage    "), 3)
        self.assertEqual(self.commands(), ["services menu "])


def saved_inventory(generated_at=None):
    """A saved service inventory: example/model runs on fixture-remote, taken now."""
    from tests.test_inventory_menu import snapshot
    document = snapshot()
    document["generated_at"] = generated_at or utc(datetime.now(timezone.utc))
    document["nodes"]["head"].update(mem_available_gib=15.2, mem_total_gib=121.7)
    document["nodes"]["worker"].update(mem_available_gib=19.4, mem_total_gib=121.7)
    document["services"][0]["ranks"][0]["observed_api_port"] = 8000
    return json.dumps(document)


def saved_budget(saved_at=None):
    """A saved storage budget for both fixture nodes, saved now."""
    G = 1024 ** 3
    nodes = [{"node_id": f"node-{index}", "available": 300 * G, "used": 50 * G, "total": 1000 * G,
              "reserve": 100 * G, "limit": 200 * G, "path": "/fixture/views"} for index in (0, 1)]
    return json.dumps({"schema_version": 1, "kind": "pulsar-saved-storage-budget",
                       "saved_at": saved_at or utc(datetime.now(timezone.utc)), "nodes": nodes})


def saved_changes(topology_id=None, *, observed_at=None, missing=(), check=None, kept=False):
    """A changes noticed record for the fixture membership, observed now."""
    if topology_id is None:
        topology_id = enrolled_two_node()["topology_id"]
    record = {"schema_version": 1, "kind": "pulsar-cluster-changes", "topology_id": topology_id,
              "observed_at": observed_at or utc(datetime.now(timezone.utc)),
              "result": "changed" if missing else "unchanged", "issues": [], "found": [], "changed": [],
              "untrusted": [],
              "missing": [{"hostname": name, "node_id": f"id-{name}", "position": 1, "answered": False}
                          for name in missing]}
    if check is not None:
        record["check"] = {"checked_at": record["observed_at"], "links": "verified", "identities": "verified",
                           "nodes": check}
    if kept:
        from scripts.saved_observations import changes_signature
        record["kept"] = {"kept_at": record["observed_at"], "signature": changes_signature(record),
                          "missing": [f"id-{name}" for name in missing]}
    return json.dumps(record)


def checked(name, answered=True, failures=(), warnings=()):
    return {"hostname": name, "node_id": name, "answered": answered, "failures": list(failures),
            "warnings": list(warnings)}


class StatusBlock(MenuHarness):
    """Home's status: Cluster, Services, Storage and Attention, from saved records only."""

    def setUp(self):
        super().setUp()
        self.enroll()
        # A model whose files are recorded on the cluster, so home suggests no look for files.
        self.catalog.write_text(json.dumps({"entries": [{**never_checked("a"), "model_id": "example/model",
                                                         "home": {"node_id": "node-0", "path": "/fixture/home"}}]}))

    def without_recorded_files(self):
        self.catalog.write_text(json.dumps({"entries": [{**never_checked("a"), "model_id": "example/model"}]}))

    def test_with_no_model_files_recorded_attention_suggests_looking_for_them(self):
        self.without_recorded_files()
        result = self.run_home(["Exit"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Attention no model has files recorded yet; Models… → Register existing model files…",
                      self.block(result))
        # From the catalog's saved records alone: opening home probes nothing.
        self.assertEqual(self.commands(), [])
        # An empty or unreadable catalog says nothing: unknown is not absent.
        self.catalog.write_text(json.dumps({"entries": []}))
        self.again()
        self.assertNotIn("Attention", self.run_home(["Exit"]).stdout)

    def test_the_suggestion_keeps_its_row_after_the_cluster_items(self):
        self.without_recorded_files()
        self.saved_changes.write_text(saved_changes(missing=["fixture-remote", "fixture-third", "fixture-fourth"]))
        # One cluster item, the count of the rest, then the suggestion: still three items.
        lines = [line for line in self.run_home(["Exit"], COLUMNS="80").stdout.splitlines() if line.strip()]
        attention = lines[[line.split()[0] for line in lines].index("Attention"):]
        self.assertIn("did not answer", attention[0])
        self.assertIn("and 2 more → Cluster… → Review detected changes…", attention[1])
        self.assertIn("Register existing model files…",
                      " ".join(" ".join(attention[2:]).split()))

    def test_the_suggestion_fits_80_by_24_and_wraps_at_44(self):
        self.without_recorded_files()
        self.saved_inventory.write_text(saved_inventory())
        self.saved_budget.write_text(saved_budget())
        self.saved_changes.write_text(saved_changes(missing=["fixture-remote"]))
        for width in (80, 60, 44):
            with self.subTest(width=width):
                self.again()
                result = self.run_home(["Exit"], COLUMNS=str(width))
                lines = result.stdout.splitlines()
                self.assertTrue(all(len(line) <= width for line in lines), result.stdout)
                if width == 80:
                    self.assertLessEqual(len(lines) + 5 + len(HOME) - 1, 24, result.stdout)

    def block(self, result):
        """The status block as printed, one string with single spaces."""
        return " ".join(result.stdout.split())

    def test_before_any_observation_each_line_names_the_choice_that_makes_one(self):
        result = self.run_home(["Exit"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[1:4], [
            "Cluster    2 machines · Not checked → Cluster… → Check cluster health",
            "Services   Not checked → Running services…",
            "Storage    Not checked → Storage…"])
        self.assertNotIn("Attention", result.stdout)
        self.assertEqual(self.commands(), [])
        self.assertEqual(list((self.root / "saved").iterdir()), [])

    def test_saved_records_give_each_line_with_its_age_without_a_probe(self):
        self.saved_inventory.write_text(saved_inventory())
        self.saved_budget.write_text(saved_budget())
        self.saved_changes.write_text(saved_changes(check=[checked("fixture-local"), checked("fixture-remote")]))
        result = self.run_home(["Exit"])
        self.assertEqual(result.returncode, 0, result.stderr)
        text = self.block(result)
        self.assertIn("Cluster 2 machines · all answered less than a minute ago", text)
        # The saved inventory holds no API URL: the port, and where to see more.
        self.assertIn("Services example/model running on fixture-remote · port 8000 · seen less than a minute ago; "
                      "Running services… has the details", text)
        self.assertIn("Storage room for 150 GiB on fixture-local, fixture-remote · checked less than a minute ago", text)
        self.assertNotIn("Attention", text)
        self.assertEqual(self.commands(), [])
        self.assertNotIn("probe:", self.pulsar_log.read_text() if self.pulsar_log.exists() else "")
        self.assertEqual(self.catalog_log.read_text(), "list --json\n")

    def test_an_unobserved_api_port_cannot_be_filled_in_from_current_settings(self):
        document = json.loads(saved_inventory())
        document["services"][0]["api_port"] = 9123
        del document["services"][0]["ranks"][0]["observed_api_port"]
        self.saved_inventory.write_text(json.dumps(document))
        result = self.run_home(["Exit"])
        self.assertIn("Services example/model running on fixture-remote", self.block(result))
        self.assertNotIn("9123", result.stdout)
        self.assertEqual(self.commands(), [])

    def test_an_old_inventory_says_its_age_once_and_none_running_says_so(self):
        old = datetime.now(timezone.utc) - timedelta(minutes=30)
        self.saved_inventory.write_text(saved_inventory(utc(old)))
        result = self.run_home(["Exit"])
        self.assertIn("Services example/model running on fixture-remote · port 8000 · seen 30 minutes ago",
                      self.block(result))
        self.assertNotIn("last seen", result.stdout)
        document = json.loads(saved_inventory())
        document["services"] = []
        self.saved_inventory.write_text(json.dumps(document))
        self.again()
        result = self.run_home(["Exit"])
        self.assertIn("Services none running · seen less than a minute ago", self.block(result))

    def test_only_exited_containers_lead_with_none_running(self):
        document = json.loads(saved_inventory(utc(datetime.now(timezone.utc) - timedelta(hours=6))))
        document["services"][0]["state"] = "stale"
        self.saved_inventory.write_text(json.dumps(document))
        result = self.run_home(["Exit"])
        text = self.block(result)
        self.assertIn("Services none running · exited containers of example/model remain on fixture-remote · "
                      "seen 6 hours ago", text)
        self.assertNotIn("last seen", text)
        self.assertNotIn("port 8000", text)
        # A node the inventory did not observe may run a service: no "none running".
        document["nodes"]["head"].update(probe_status="unreachable", probe_reason="ssh timed out")
        self.saved_inventory.write_text(json.dumps(document))
        self.again()
        text = self.block(self.run_home(["Exit"]))
        self.assertIn("Services exited containers of example/model remain on fixture-remote · seen 6 hours ago; "
                      "others unknown, fixture-local not observed", text)
        self.assertNotIn("none running", text)

    def test_a_node_that_did_not_answer_is_under_attention_and_unknown_is_not_absent(self):
        document = json.loads(saved_inventory())
        document["services"] = []
        document["nodes"]["worker"].update(probe_status="unreachable", probe_reason="ssh timed out")
        self.saved_inventory.write_text(json.dumps(document))
        self.saved_changes.write_text(saved_changes(missing=["fixture-remote"]))
        result = self.run_home(["Exit"])
        text = self.block(result)
        self.assertIn("Services unknown; fixture-remote not observed", text)
        self.assertIn("Cluster 2 machines · 1 of 2 answered less than a minute ago", text)
        self.assertIn("Attention fixture-remote did not answer (less than a minute ago); Cluster… → Review detected "
                      "changes…", text)

    def test_a_node_the_last_check_could_not_observe_is_not_counted_as_silent(self):
        # Without the membership check, the check saves no answer: unknown, not "did not answer".
        self.saved_changes.write_text(saved_changes(check=[checked("fixture-local", answered=None),
                                                           checked("fixture-remote", answered=None)]))
        result = self.run_home(["Exit"])
        text = self.block(result)
        self.assertIn("Cluster 2 machines · not observed at the last check less than a minute ago "
                      "→ Cluster… → Check cluster health", text)
        self.assertNotIn("0 of 2", text)
        self.assertNotIn("Attention", text)
        self.saved_changes.write_text(saved_changes(check=[checked("fixture-local"),
                                                           checked("fixture-remote", answered=None)]))
        self.again()
        self.assertIn("Cluster 2 machines · 1 of 2 answered, 1 not observed less than a minute ago",
                      self.block(self.run_home(["Exit"])))

    def test_short_home_distinguishes_no_observations_from_no_answers(self):
        self.saved_inventory.write_text(saved_inventory())
        self.saved_budget.write_text(saved_budget())
        for answer, expected, absent in ((None, "2 not observed", "0/2 answered"),
                                         (False, "0/2 answered", "not observed")):
            with self.subTest(answer=answer):
                self.again()
                self.saved_changes.write_text(saved_changes(check=[checked("fixture-local", answered=answer),
                                                                   checked("fixture-remote", answered=answer)]))
                result = self.run_home(["Exit"], COLUMNS="80", LINES="12")
                self.assertEqual(result.returncode, 0, result.stderr)
                cluster = result.stdout.strip().splitlines()[0]
                for word in (expected, "ago", "Cluster…"):
                    self.assertIn(word, cluster)
                self.assertNotIn(absent, cluster)
                self.assertEqual(self.commands(), [])

    def test_a_kept_node_stays_under_attention(self):
        self.saved_changes.write_text(saved_changes(missing=["fixture-remote"], kept=True))
        result = self.run_home(["Exit"])
        self.assertIn("fixture-remote did not answer (less than a minute ago); kept as only down", self.block(result))

    def test_a_record_of_an_earlier_membership_is_not_shown_as_current(self):
        self.saved_changes.write_text(saved_changes("e" * 64, missing=["fixture-remote"],
                                                    check=[checked("fixture-local")]))
        result = self.run_home(["Exit"])
        text = self.block(result)
        self.assertIn("Cluster 2 machines · not checked since membership was saved "
                      "→ Cluster… → Check cluster health", text)
        self.assertNotIn("Attention", text)
        self.assertNotIn("did not answer", text)

    def test_the_last_checks_blocking_issues_and_an_unreadable_archive_setting_need_attention(self):
        self.saved_changes.write_text(saved_changes(check=[
            checked("fixture-local", warnings=["hf CLI not found"]),
            checked("fixture-remote", failures=["rsync not found; install rsync on this node"])]))
        result = self.run_home(["Exit"])
        text = self.block(result)
        self.assertIn("Attention fixture-remote: rsync not found; install rsync on this node (less than a minute "
                      "ago) → Cluster… → Check cluster health", text)
        # A warning, such as a missing hf CLI, is not an attention item.
        self.assertNotIn("hf CLI", text)
        (self.root / "elsewhere.env").write_text("PULSAR_COLD_ROOT=/var/tmp/archives\n")
        (self.root / ".env").symlink_to(self.root / "elsewhere.env")
        self.again()
        result = self.run_home(["Exit"])
        self.assertIn("Attention the archive location setting could not be read → Storage… → Archives… → "
                      "Archive location…", self.block(result))

    def test_unavailable_machines_and_failed_identities_name_different_destinations(self):
        changes = json.loads(saved_changes(check=[checked("fixture-local"), checked("fixture-remote", answered=False)]))
        changes["check"]["identities"] = "failed"
        self.saved_changes.write_text(json.dumps(changes))
        result = self.run_home(["Exit"], LINES="40")
        self.assertEqual(result.returncode, 0, result.stderr)
        text = self.block(result)
        self.assertIn("fixture-remote did not answer the last check (less than a minute ago) → "
                      "Cluster… → Check cluster health", text)
        self.assertIn("SSH identities did not match (less than a minute ago) → Cluster… → Manage machines…", text)
        self.assertEqual(self.commands(), [])

    def test_collapsed_warnings_keep_their_own_cluster_destinations(self):
        for count in (1, 3):
            with self.subTest(missing=count):
                self.again()
                changes = json.loads(saved_changes(
                    missing=["fixture-remote", "fixture-third", "fixture-fourth"][:count],
                    check=[checked("fixture-local", failures=["missing tool"]),
                           checked("fixture-remote", answered=False)]))
                changes["check"]["identities"] = "failed"
                self.saved_changes.write_text(json.dumps(changes))
                result = self.run_home(["Exit"], COLUMNS="80", LINES="40")
                self.assertEqual(result.returncode, 0, result.stderr)
                text = self.block(result)
                self.assertIn("Cluster… → Review detected changes…", text)
                self.assertIn("missing tool (less than a minute ago) → Cluster… → Check cluster health", text)
                self.assertIn("SSH identities did not match (less than a minute ago) → Cluster… → Manage machines…",
                              text)
                self.assertEqual(self.commands(), [])

    def test_a_compact_mixed_warning_never_sends_every_issue_to_membership_review(self):
        changes = json.loads(saved_changes(
            missing=["fixture-remote"],
            check=[checked("fixture-local", failures=["missing tool"]), checked("fixture-remote", answered=False)]))
        changes["check"]["identities"] = "failed"
        self.saved_changes.write_text(json.dumps(changes))
        for width, height in ((44, 24), (32, 24), (80, 12)):
            with self.subTest(width=width, height=height):
                self.again()
                result = self.run_home(["Exit"], COLUMNS=str(width), LINES=str(height))
                self.assertEqual(result.returncode, 0, result.stderr)
                text = self.block(result)
                self.assertIn("issues → Cluster…", text)
                if height == 12:
                    self.assertNotIn("Review detected changes", text)
                else:
                    for action in ("Review detected changes…", "Check cluster health", "Manage machines…"):
                        self.assertIn(action, text)
                self.assertEqual(self.commands(), [])

    def test_missing_files_point_to_the_checked_spec_without_claiming_the_originals_are_gone(self):
        earlier = utc(datetime.now(timezone.utc) - timedelta(hours=2))
        first = {**never_checked("a"), "local_state": "missing", "checked_at": earlier,
                 "home": {"node_id": "node-0", "path": "/fixture/home"}}
        second = dict(first, spec_id="a" * 12 + "b" * 52, checked_at=utc(datetime.now(timezone.utc)))
        self.catalog.write_text(json.dumps({"entries": [first, second]}))
        text = self.block(self.run_home(["Exit"], LINES="40"))
        self.assertIn("files missing or not prepared for 2 specs. Latest check (less than a minute ago) → "
                      "Models… → Browse catalog… → spec aaaaaaaaaaaab → Verify files…", text)
        self.assertNotIn("Register existing model files", text)
        self.assertEqual(self.commands(), [])
        for fields in ({"local_state": "unknown"}, {"checked_at": None}, {"checked_at": "invalid"},
                       {"checked_at": "2100-01-01T00:00:00Z"}, {"historical": True}):
            with self.subTest(fields=fields):
                self.again()
                self.catalog.write_text(json.dumps({"entries": [{**first, **fields}]}))
                result = self.run_home(["Exit"])
                self.assertIn("2 machines", self.block(result))
                self.assertNotIn("Verify files", self.block(result))
                self.assertEqual(self.commands(), [])

    def test_unavailable_archive_suggests_its_location_until_a_newer_verification(self):
        spec = {**never_checked("d"), "archive_state": "unavailable", "observation_age_seconds": 7200,
                "checked_at": utc(datetime.now(timezone.utc) - timedelta(hours=2))}
        for verified in (False, True):
            with self.subTest(verified=verified):
                self.again()
                if verified:
                    spec.update(archive={"verified_at": utc(datetime.now(timezone.utc))}, archive_age_seconds=0)
                self.catalog.write_text(json.dumps({"entries": [spec]}))
                result = self.run_home(["Exit"], PULSAR_COLD_ROOT=str(self.root / "offline"))
                self.assertEqual(result.returncode, 0, result.stderr)
                text = self.block(result)
                self.assertIn("2 machines", text)
                if verified:
                    self.assertNotIn("archive unavailable", text)
                else:
                    self.assertIn("archive unavailable at last check (2 hours ago) → "
                                  "Storage… → Archives… → Archive location…", text)
                self.assertEqual(self.commands(), [])

    def test_compact_home_keeps_the_file_and_archive_routes_with_the_choices(self):
        first = {**never_checked("a"), "local_state": "missing", "checked_at": utc(datetime.now(timezone.utc)),
                 "home": {"node_id": "node-0", "path": "/fixture/home"}}
        for state, route in (("missing", "Models… → Browse catalog… → Verify files…"),
                             ("archive", "Storage… → Archives… → Archive location…")):
            if state == "archive":
                first.update(local_state="unknown", archive_state="unavailable", observation_age_seconds=0)
            self.catalog.write_text(json.dumps({"entries": [first]}))
            for columns, lines in (("32", "24"), ("80", "12")):
                with self.subTest(state=state, columns=columns):
                    self.again()
                    result = self.run_home(["Exit"], COLUMNS=columns, LINES=lines, PULSAR_COLD_ROOT=str(self.root))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    text = self.block(result)
                    self.assertIn(route, text)
                    self.assertIn("Storage Not checked", text)
                    self.assertTrue(all(len(row) <= int(columns) for row in result.stdout.splitlines()))
                    self.assertEqual(self.commands(), [])

    def test_partial_service_identifies_the_row_to_inspect(self):
        inventory = json.loads(saved_inventory())
        inventory["services"][0]["state"] = "partial"
        self.saved_inventory.write_text(json.dumps(inventory))
        text = self.block(self.run_home(["Exit"]))
        self.assertIn("Services Running services… → example/model partly running on fixture-remote", text)
        self.assertIn("seen less than a minute ago", text)
        self.assertEqual(self.commands(), [])

    def test_attention_shows_two_items_and_counts_the_rest(self):
        self.saved_changes.write_text(saved_changes(missing=["fixture-remote", "fixture-third", "fixture-fourth"]))
        result = self.run_home(["Exit"])
        self.assertIn("and 1 more → Cluster… → Review detected changes…", self.block(result))

    def test_the_block_fits_with_the_home_menu_on_80_by_24(self):
        # The worst case: three nodes with long names, two services, a disk
        # row per node, and more changes than Attention shows.
        topology = schema2_enrolled(3, hostnames=[f"gb10-spark-workstation-{index}" for index in range(3)])
        self.enroll(topology)
        document = json.loads(saved_inventory())
        second = json.loads(json.dumps(document["services"][0]))
        second.update(service_id="b" * 64, conf="b" * 64)
        document["services"].append(second)
        document["nodes"]["head"]["hostname"] = "gb10-spark-workstation-0"
        document["nodes"]["worker"]["hostname"] = "gb10-spark-workstation-1"
        self.saved_inventory.write_text(json.dumps(document))
        G = 1024 ** 3
        self.saved_budget.write_text(json.dumps({**json.loads(saved_budget()), "nodes": [
            {"node_id": f"node-{index}", "available": (300 + 70 * index) * G, "used": 50 * G, "total": 1000 * G,
             "reserve": 100 * G, "limit": 900 * G, "path": "/fixture/views"} for index in range(3)]}))
        self.saved_changes.write_text(saved_changes(topology["topology_id"], missing=["gb10-spark-workstation-2"], check=[
            checked("gb10-spark-workstation-1", failures=["rsync not found; install rsync on this node"]),
            checked("gb10-spark-workstation-0", answered=False)]))
        for recorded in (True, False):
            with self.subTest(files_recorded=recorded):
                # Lost records while services still run: the suggestion takes Attention's third row.
                if not recorded:
                    self.without_recorded_files()
                    self.again()
                result = self.run_home(["Exit"], COLUMNS="80")
                lines = result.stdout.splitlines()
                self.assertTrue(all(len(line) <= 80 for line in lines), result.stdout)
                # A blank line, the block, then the menu: Gum adds 5 rows to the choices.
                self.assertLessEqual(len(lines) + 5 + len(HOME) - 1, 24, result.stdout)
                self.assertEqual([line.split()[0] for line in lines if line and not line.startswith(" ")],
                                 ["Cluster", "Services", "Storage", "Attention"])
                self.assertEqual("Register existing model files…" in " ".join(result.stdout.split()), not recorded)

    def test_narrow_terminals_wrap_every_line_inside_the_width(self):
        self.saved_inventory.write_text(saved_inventory())
        self.saved_budget.write_text(saved_budget())
        self.saved_changes.write_text(saved_changes(missing=["fixture-remote"]))
        for width in (60, 44):
            with self.subTest(width=width):
                self.again()
                result = self.run_home(["Exit"], COLUMNS=str(width))
                self.assertTrue(all(len(line) <= width for line in result.stdout.splitlines()), result.stdout)
                self.assertIn("Running services… has the details", self.block(result))

    def test_the_block_rereads_each_saved_record_on_return(self):
        self.saved_inventory.write_text(saved_inventory())
        result = self.run_home(["Help and troubleshooting…", "Back", "Exit"])
        self.assertEqual(result.stdout.count("Services"), 2)
        later = datetime.now(timezone.utc) + timedelta(seconds=5)
        changes = self.root / "changes.json"
        changes.write_text(saved_changes(missing=["fixture-remote"]))
        for choice, name, content in (
                ("Running services…", "INVENTORY_AFTER", saved_inventory(utc(later))),
                ("Storage…", "BUDGET_AFTER", saved_budget("2030-01-01T00:00:00Z")),
                ("Cluster…", "CHANGES_AFTER", saved_changes(missing=["fixture-remote"]))):
            with self.subTest(choice=choice):
                after = self.root / "after.json"
                after.write_text(content)
                self.again()
                self.saved_changes.unlink(missing_ok=True)
                result = self.run_home([choice, "Exit"], **{name: str(after)})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.count("Services"), 2, result.stdout)

    def test_clock_advances_on_return_without_a_new_record_or_machine_check(self):
        clock = self.root / "bin/date"
        clock.write_text('#!/bin/sh\nif [ -s "$CHOOSE_LOG" ]; then echo 2026-09-05T00:08:00Z; '
                         'else echo 2026-09-05T00:02:00Z; fi\n')
        clock.chmod(0o755)
        self.saved_inventory.write_text(saved_inventory("2026-09-05T00:00:00Z"))
        self.saved_changes.write_text(saved_changes(observed_at="2026-09-05T00:01:00Z"))
        self.saved_budget.write_text(saved_budget("2026-09-05T00:01:30Z"))
        before = {p: p.read_bytes() for p in (self.root / "saved").iterdir()}
        result = self.run_home(["Help and troubleshooting…", "esc", "Exit"])
        self.assertEqual(result.returncode, 0, result.stderr)
        first, second = result.stdout.strip().split("\n\n")
        for text, ages in ((first, ("1 minute ago", "2 minutes ago", "less than a minute ago")),
                           (second, ("7 minutes ago", "8 minutes ago", "6 minutes ago"))):
            for age in ages:
                self.assertIn(age, " ".join(text.split()))
        self.assertEqual(self.commands(), [])
        self.assertEqual(before, {p: p.read_bytes() for p in (self.root / "saved").iterdir()})

    def test_partial_inventory_and_a_storage_deficit_name_the_working_destinations(self):
        inventory = json.loads(saved_inventory())
        inventory["services"] = []
        inventory["nodes"]["worker"].update(probe_status="unreachable", probe_reason="timed out")
        self.saved_inventory.write_text(json.dumps(inventory))
        budget = json.loads(saved_budget())
        budget["nodes"][0]["available"] = 30 * 1024 ** 3
        self.saved_budget.write_text(json.dumps(budget))
        for width in (80, 44, 32):
            with self.subTest(width=width):
                self.again()
                result = self.run_home(["Exit"], COLUMNS=str(width), LINES="24",
                                       PULSAR_MENU_SESSION=str(self.root))
                self.assertEqual(result.returncode, 0, result.stderr)
                text = self.block(result)
                self.assertNotIn("none running", text)
                self.assertIn("unknown", text)
                self.assertIn("Running services…", text)
                self.assertIn("Storage… → Free up space…", text)
                self.assertNotIn("→ m →", text)
                self.assertIn("ago", text)
                self.assertLessEqual(len(result.stdout.splitlines()) + 5 + len(HOME) - 1, 24)
                self.assertTrue(all(len(line) <= width for line in result.stdout.splitlines()))
                self.assertEqual(self.commands(), [])
        self.again()
        direct = self.run_home(["Exit"], PULSAR_MENU_SESSION="")
        self.assertEqual(direct.returncode, 0, direct.stderr)
        self.assertIn("Storage… → Free up space…", self.block(direct))
        self.assertNotIn("→ m →", self.block(direct))
        self.assertEqual(self.commands(), [])

    def test_machine_added_since_the_last_inventory_is_unknown_on_both_layouts(self):
        self.enroll(schema2_enrolled(3, hostnames=["fixture-local", "fixture-remote", "new-machine"]))
        inventory = json.loads(saved_inventory())
        inventory["services"] = []
        self.saved_inventory.write_text(json.dumps(inventory))
        self.saved_budget.write_text(saved_budget())
        for lines in ("24", "12"):
            with self.subTest(lines=lines):
                self.again()
                result = self.run_home(["Exit"], COLUMNS="80", LINES=lines)
                self.assertEqual(result.returncode, 0, result.stderr)
                text = self.block(result)
                self.assertIn("Services unknown", text)
                self.assertNotIn("none running", text)
                self.assertIn("Running services…", text)
                self.assertIn("Storage…", text)
                if lines == "24":
                    self.assertIn("new-machine not observed", text)
                    self.assertIn("new-machine headroom not observed", text)
                else:
                    self.assertIn("room partly unknown", text)
                    self.assertNotIn("150 GiB", text)
                self.assertEqual(self.commands(), [])

    def test_short_summary_keeps_ages_and_distinguishes_partial_and_empty(self):
        document = json.loads(saved_inventory())
        self.saved_changes.write_text(saved_changes(check=[checked("fixture-local"),
                                                           checked("fixture-remote", answered=None)]))
        self.saved_budget.write_text(saved_budget())
        for state, expected in (("running", "1 running"), ("partial", "issues"),
                                ("stale", "none running, containers remain"), (None, "none running")):
            with self.subTest(state=state):
                self.again()
                if state is None:
                    document["services"] = []
                else:
                    document["services"][0]["state"] = state
                self.saved_inventory.write_text(json.dumps(document))
                result = self.run_home(["Exit"], COLUMNS="80", LINES="12")
                self.assertEqual(result.returncode, 0, result.stderr)
                text = self.block(result)
                self.assertIn("1/2 answered, 1 unknown", text)
                self.assertIn(f"Services {expected}", text)
                self.assertIn("least room for copies 150 GiB", text)
                self.assertEqual(text.count("ago"), 3)
                self.assertEqual(len(result.stdout.strip().splitlines()), 3)
                self.assertEqual(self.commands(), [])

    def test_unreadable_records_keep_their_destinations_and_do_not_claim_a_check(self):
        for path in (self.saved_budget, self.saved_inventory, self.saved_changes):
            path.write_text("{broken")
        result = self.run_home(["Exit"])
        self.assertEqual(result.returncode, 0, result.stderr)
        text = self.block(result)
        self.assertEqual(text.count("unreadable"), 3)
        self.assertEqual(text.count("Information unavailable"), 3)
        for choice in ("Cluster…", "Running services…", "Storage…"):
            self.assertIn(choice, text)
        for claim in ("ago", "none running", "not checked yet", "not observed yet"):
            self.assertNotIn(claim, text)
        self.assertEqual(self.commands(), [])

    def test_one_call_reads_the_records_at_one_instant(self):
        log = self.root / "observations.log"
        result = self.run_home(["Exit"], OBSERVATIONS_LOG=str(log))
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [line.split() for line in log.read_text().splitlines()]
        self.assertEqual([call[0] for call in calls], ["home"])
        self.assertIn("--now", calls[0])
        self.assertNotIn("key\t", result.stdout)


class Scripts(unittest.TestCase):
    def test_every_page_home_opens_directly_is_executable(self):
        """The doubles above stand in for these pages, so only this checks the real files can run."""
        import re
        text = (ROOT / "scripts" / "home.sh").read_text()
        sourced = set(re.findall(r'^\s*\.\s+"\$REPO_DIR/scripts/([a-z-]+\.sh)"', text, re.M))
        names = sorted(set(re.findall(r'"\$REPO_DIR/scripts/([a-z-]+\.sh)"', text)) - sourced)
        self.assertIn("models-menu.sh", names)
        self.assertNotIn("interrupt.sh", names)
        for name in names:
            with self.subTest(name=name):
                self.assertTrue(os.access(ROOT / "scripts" / name, os.X_OK), name)


class Vocabulary(MenuHarness):
    """Every Home, Models and Help choice names the task."""

    def labels(self):
        return [label for menu in self.menus() for label in menu[1:]]

    def test_no_choice_uses_a_low_level_term(self):
        runs = (
            (None, ["Help and troubleshooting…", "Back", "Exit"]),
            ("{broken", ["Exit"]),
            (json.dumps(schema1(2)), ["Exit"]),
            (json.dumps(enrolled_two_node()), ["Models…", "Back", "Help and troubleshooting…", "Back", "Exit"]),
        )
        labels = []
        for topology, answers in runs:
            with self.subTest(topology=topology and topology[:8]):
                self.again()
                path = self.root / ".cluster-topology.json"
                path.unlink(missing_ok=True)
                if topology:
                    path.write_text(topology)
                result = self.run_home(answers)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.commands(), [])
                labels += self.labels()
        # The Cluster menu, Review and Settings are checked in tests.test_cluster_menu.
        self.assertIn("Set up this cluster…", labels)
        self.assertIn("Complete SSH setup…", labels)
        self.assertIn("View saved cluster information", labels)
        self.assertIn("Forget invalid cluster configuration…", labels)
        self.assertIn("Serve a model…", labels)
        for label in [*MODELS[1:], *HELP_AFTER_SETUP[1:]]:
            self.assertIn(label, labels)
        self.assertEqual([label for label in labels if FORBIDDEN.search(label)], [])

    def test_the_rule_catches_each_forbidden_term(self):
        for label in ("Remove home", "Pin prepared copies", "Purge", "Prepared copies", "rank 1", "Snapshot",
                      "Enroll SSH trust", "Show 5e5e5e5e5e5e"):
            self.assertRegex(label, FORBIDDEN)
        for label in ("Models…", "Storage…", "Help and troubleshooting…", "Set up this cluster…"):
            self.assertNotRegex(label, FORBIDDEN)


class WithoutGum(unittest.TestCase):
    """Without Gum the home menu names the commands behind its choices; nothing runs."""

    def test_each_home_names_its_commands(self):
        with tempfile.TemporaryDirectory() as temporary:
            topology = Path(temporary) / "topology.json"
            cases = (
                (enrolled_two_node(), "./pulsar inventory menu", "single operations", False),
                (None, "./pulsar topology setup", "set up this cluster (next step)", False),
                (schema1(2), "./pulsar topology setup", "complete SSH setup (next step)", True),
                ("{broken", "./pulsar topology forget", "forget invalid cluster configuration (next step)", False),
            )
            for document, expected, purpose, show_saved in cases:
                with self.subTest(purpose=purpose):
                    topology.unlink(missing_ok=True)
                    if document is not None:
                        topology.write_text(document if isinstance(document, str) else json.dumps(document))
                    env = {key: value for key, value in os.environ.items()
                           if not key.startswith(("PULSAR_", "GUM_"))}
                    env.update(PULSAR_FORCE_MENU="1", TERM="dumb", CLUSTER_TOPOLOGY_FILE=str(topology),
                               PULSAR_COLD_ROOT="")
                    result = subprocess.run(["bash", str(ROOT / "scripts/home.sh")], env=env, text=True,
                                            capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("error: the Pulsar menu needs an interactive terminal with Gum", result.stderr)
                    self.assertIn(expected, result.stderr)
                    self.assertIn(purpose, result.stderr)
                    self.assertEqual("./pulsar topology show" in result.stderr, show_saved)


if __name__ == "__main__":
    unittest.main()
