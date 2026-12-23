"""Serve a model…: the change check, the list, the plan screen and the run,
driven with doubles for ui.sh, ./pulsar and the node tools. No command here
reaches Docker, SSH, a GPU or the Hugging Face Hub."""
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
sys.path.insert(0, str(ROOT))
from scripts import saved_observations as saved  # noqa: E402
from tests.test_catalog_menu import HOME, checked, inventory, row  # noqa: E402
from tests.test_cluster_menu import OLD_LABELS, STANDALONE_FORBIDDEN  # noqa: E402
from tests.test_serve_plan import (HF_OK, IMAGE, OTHER, SPEC, envelope, hf, image_plan, prepare_plan,  # noqa: E402
                                   start_blocked)

TOPOLOGY_ID = "a" * 64
NOW = datetime.now(timezone.utc)


def utc(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def topology():
    return {"schema_version": 2, "topology_id": TOPOLOGY_ID, "validation": {"ssh_identity_enrolled": True},
            "nodes": [{"rank": index, "hostname": f"spark-{index + 1}", "node_id": f"n{index}",
                       "ssh_host": f"spark-{index + 1}"} for index in range(3)]}


def catalog_document(*rows):
    entries = [{"image": {"digest": IMAGE}, "historical": False, "start_supported": True, **row} for row in rows]
    return {"kind": "pulsar-model-catalog", "schema_version": 1, "entries": entries}


def changes(*, minutes=1, missing=(), kept=False):
    record = {"topology_id": TOPOLOGY_ID, "result": "changed" if missing else "unchanged", "issues": [],
              "found": [], "changed": [], "untrusted": [],
              "missing": [{"hostname": f"spark-{int(node[1:]) + 1}", "node_id": node, "position": int(node[1:]),
                           "answered": False} for node in missing]}
    return record, minutes, kept


OTHER_RUNNING = inventory((OTHER, "running", ["head", "w1", "w2"]))
NOTHING_RUNNING = inventory()


# The ui.sh double: choose_index answers from ANSWERS, by label or position,
# and logs each menu to CHOOSE_LOG; confirm logs its question to CONFIRM_LOG
# and answers from the same list (yes or no).
UI_DOUBLE = r'''
emit_frame() { cat; }
_ui_terminal_columns() { return 1; }
_ui_terminal_rows() { [ -n "${ROWS:-}" ] || return 1; printf '%s\n' "$ROWS"; }
require_gum() { :; }
ui_keep_styles() { :; }
spin() { shift; "$@"; }
choose_index() {
  local n answer
  { printf '%s\n' "$@"; printf '%s\n' '-- end of menu --'; } >> "$CHOOSE_LOG"
  printf '%s\t%s\n' "$1" "${PULSAR_CHOOSE_DEFAULT:-}" >> "$DEFAULT_LOG"
  n=$(cat "$ANSWERS.n" 2>/dev/null || echo 0); echo $((n + 1)) > "$ANSWERS.n"
  answer=$(sed -n "$((n + 1))p" "$ANSWERS")
  if [[ $answer = Back && -f $FIXTURES/before-back.json ]]; then
    cp "$FIXTURES/before-back.json" "$CLUSTER_TOPOLOGY_FILE"
  fi
  if [[ $answer = "Check the service now (read-only)" && -f $FIXTURES/before-status.json ]]; then
    cp "$FIXTURES/before-status.json" "$CLUSTER_TOPOLOGY_FILE"
  fi
  case "$answer" in
    "") echo "UNEXPECTED MENU" >> "$CHOOSE_LOG"; return 1 ;;
    esc) return 1 ;;
    ctrl-c) return 130 ;;
    Home) [[ ${_UI_MENU_PATH:-} = *" › "*" › "* ]] && return 90; return 1 ;;
    enter) printf '%s\n' "${PULSAR_CHOOSE_DEFAULT:-0}" ;;
    [0-9]*) printf '%s\n' "$answer" ;;
    *)
      local index=0 option first
      shift
      for option in "$@"; do
        [ "$option" != "$answer" ] || { printf '%s\n' "$index"; return 0; }
        index=$((index+1))
      done
      # A card, a choice of several lines, is chosen by its first line.
      index=0
      for option in "$@"; do
        first=${option%%$'\n'*}
        [ "$option" = "$first" ] || [ "${first#"  "}" != "$answer" ] || { printf '%s\n' "$index"; return 0; }
        index=$((index+1))
      done
      echo "UNEXPECTED MENU ANSWER: $answer" >> "$CHOOSE_LOG"; return 1 ;;
  esac
}
# Log the viewer request when a row limit is given. Bundled Gum tests
# exercise the real layout, short summary and withheld approval.
review_plan() {
  local title="$1" count="$2"
  local -a labels=("${@:3:count}")
  shift $((count + 2))
  while [ "$1" = --browse ]; do shift 2; done
  local screen lines
  screen=$("$@") || return "$?"
  lines=$(printf '%s\n' "$screen" | wc -l)
  if [ -n "${ROWS:-}" ] && ((lines + count + 6 > ROWS)); then
    page_output "" "$@" || return "$?"
  else
    printf '\n%s\n' "$screen"
  fi
  PLAN_CHOICE=$(PULSAR_CHOOSE_DEFAULT=0 choose_index "$title" "${labels[@]}") || return $?
  if [ -f "$FIXTURES/after-review.json" ]; then
    cp "$FIXTURES/after-review.json" "$CLUSTER_TOPOLOGY_FILE"
  fi
}
# The next answer is what the operator typed; esc or nothing typed returns 1.
prompt_input() {
  local n answer
  printf '%s\t%s\n' "$1" "${2:-}" >> "${INPUT_LOG:-/dev/null}"
  if (( $# >= 3 )); then printf '%s\n' "$3" >> "${PREFILL_LOG:-/dev/null}"; fi
  n=$(cat "$ANSWERS.n" 2>/dev/null || echo 0); echo $((n + 1)) > "$ANSWERS.n"
  answer=$(sed -n "$((n + 1))p" "$ANSWERS")
  case "$answer" in
    ""|esc) return 1 ;;
    ctrl-c) return 130 ;;
    *) printf '%s\n' "$answer" ;;
  esac
}
# Like the real one, it runs an executable (through env), never a shell function.
page_output() { [ -z "${PAGE_LOG:-}" ] || echo paged >> "$PAGE_LOG"; shift; env "$@"; }
wait_continue() {
  local rc=0
  choose_index "${1:-Review the output above}" "Continue" >/dev/null || rc=$?
  [ "$rc" -ne 130 ] || return 130
}
confirm() {
  local n answer
  printf '%s\n' "$1" >> "${CONFIRM_LOG:-/dev/null}"
  n=$(cat "$ANSWERS.n" 2>/dev/null || echo 0); echo $((n + 1)) > "$ANSWERS.n"
  answer=$(sed -n "$((n + 1))p" "$ANSWERS")
  case "$answer" in
    yes) return 0 ;;
    no|esc) return 1 ;;
    ctrl-c) return 130 ;;
    *) echo "UNEXPECTED MENU ANSWER to a question: $answer" >> "$CHOOSE_LOG"; return 1 ;;
  esac
}
'''

# ./pulsar: records each command, prints FIXTURES/KEY.N.json (the Nth
# call) or KEY.json, exits with KEY.N.rc or KEY.rc (default 0), and
# after a successful call with KEY.inventory, that becomes the inventory.
PULSAR_DOUBLE = r'''#!/usr/bin/env bash
# The catalog is read as the real ./pulsar reads it, after .env is loaded: models list, show and
# results run model_library.catalog. A read is not an operation, so it is not logged.
case "${1:-} ${2:-}" in
  "models list"|"models show"|"models results") shift; PULSAR_CATALOG_READ=pulsar exec python3 -m model_library.catalog "$@" ;;
esac
printf '%s\n' "$*" >> "$PULSAR_LOG"
case "$*" in
  "inventory --json") key=inventory ;;
  "topology detect --json") key=detect; [ -z "${CHANGES_AFTER:-}" ] || cp "$CHANGES_AFTER" "$PULSAR_CLUSTER_CHANGES_FILE" ;;
  "model files --json") key=files ;;
  "model budget --json") key=budget ;;
  "model purge "*"--plan --json") key=purge-plan ;;
  "model remove "*"--plan --json") key=remove-plan ;;
  "model move "*"--plan --json") key=move-plan ;;
  "model pin "*"--plan --json") key=pin-plan ;;
  "model unpin "*"--plan --json") key=unpin-plan ;;
  "model archive create "*"--plan --json") key=archive-plan ;;
  "model purge "*) key=purge ;;
  "model remove "*) key=remove ;;
  "model move "*) key=move ;;
  "model pin "*) key=pin ;;
  "model unpin "*) key=unpin ;;
  "model archive create "*) key=archive ;;
  "model archive verify "*) key=verify ;;
  "model restore "*"--plan --json") key=restore-plan ;;
  "model acquire "*"--plan --json") key=acquire-plan ;;
  "model prepare "*"--plan --json") key=prepare-plan ;;
  "image stage "*"--plan --json") key=image-plan ;;
  "start "*"--dry-run --json")
    printf '%s\n' "${_PULSAR_CHECK_BLOCKED_PORTS:-0}" >> "$FIXTURES/check-blocked-ports"
    key=start-plan ;;
  "model acquire "*) key=acquire ;;
  "model restore "*) key=restore ;;
  "model prepare "*) key=prepare; printf '%s\n' "${_PULSAR_STORAGE_REVIEW:-}" >"$FIXTURES/prepare.review" ;;
  "image stage "*) key=image ;;
  "stop --all --yes") key=stop-all ;;
  "stop "*) key=stop ;;
  "status "*) echo "${_PULSAR_SERVE_TOPOLOGY:-}" >"$FIXTURES/status.topology"; key=status ;;
  "logs "*) key=logs ;;
  "start "*) key=start ;;
  "topology configure"*) key=configure ;;
  "ssh-trust enroll") key=enroll ;;
  "models check "*) key=check ;;
  *) key=other ;;
esac
# KEY.reads-stdin: the command reads its standard input to the end, as ssh
# without -n does (scripts/check-image.sh on a remote node).
[ ! -e "$FIXTURES/$key.reads-stdin" ] || cat >/dev/null
echo >> "$FIXTURES/$key.count"
n=$(wc -l < "$FIXTURES/$key.count")
file="$FIXTURES/$key.$n.json"; [ -e "$file" ] || file="$FIXTURES/$key.json"
[ ! -e "$file" ] || cat "$file"
rcfile="$FIXTURES/$key.$n.rc"; [ -e "$rcfile" ] || rcfile="$FIXTURES/$key.rc"
rc=0; [ ! -e "$rcfile" ] || rc=$(cat "$rcfile")
if [ "$rc" = 0 ] && [ -e "$FIXTURES/$key.inventory" ]; then cp "$FIXTURES/$key.inventory" "$FIXTURES/inventory.json"; fi
# A successful Start can leave its checked launch plan for the result page.
if [[ $rc = 0 && $key = start && -n ${PULSAR_LAUNCH_PLAN_OUT:-} && -f $FIXTURES/launch.json ]]; then
  cp "$FIXTURES/launch.json" "$PULSAR_LAUNCH_PLAN_OUT"
  if [ -n "${_PULSAR_START_IDS_OUT:-}" ]; then
    if [ -f "$FIXTURES/launch-ids" ]; then
      cat "$FIXTURES/launch-ids" >"$_PULSAR_START_IDS_OUT"
    else
      printf '%064d\n' 1 >"$_PULSAR_START_IDS_OUT"
    fi
  fi
fi
# Start and status write their result where PULSAR_SERVICE_RESULT_FILE says, when they succeed.
if [ "$rc" = 0 ] && [ -n "${PULSAR_SERVICE_RESULT_FILE:-}" ] && [ -e "$FIXTURES/$key.result" ]; then
  cp "$FIXTURES/$key.result" "$PULSAR_SERVICE_RESULT_FILE"
fi
# Start records its blockers where PULSAR_START_BLOCKERS_FILE says, as the real one does.
blockers="$FIXTURES/$key.$n.blockers"; [ -e "$blockers" ] || blockers="$FIXTURES/$key.blockers"
if [ -n "${PULSAR_START_BLOCKERS_FILE:-}" ] && [ -e "$blockers" ]; then cat "$blockers" >> "$PULSAR_START_BLOCKERS_FILE"; fi
if [[ -n ${PULSAR_START_CHECKS_FILE:-} && -e "$FIXTURES/$key.checks" ]]; then
  cat "$FIXTURES/$key.checks" >> "$PULSAR_START_CHECKS_FILE"
fi
if [ "$rc" = 0 ] && [ "$key" = configure ] && [ -n "${SAVED_TOPOLOGY:-}" ]; then
  cp "$SAVED_TOPOLOGY" "$CLUSTER_TOPOLOGY_FILE"
fi
exit "$rc"
'''


def build_root(root: Path, menus=("serve-menu.sh", "cluster-review.sh"), *, gum: bool = False) -> None:
    """A scratch checkout under ROOT: copies of MENUS, doubles for ./pulsar,
    the node tools and the catalog, and ui.sh (the real one when GUM, for
    BundledGum.drive in tests/test_ui_confirm.py, else UI_DOUBLE). Nothing
    run from it reaches Docker, SSH, a GPU or the Hub."""
    scripts = root / "scripts"
    scripts.mkdir()
    (root / "releases").mkdir()
    for name in menus:
        shutil.copyfile(ROOT / "scripts" / name, scripts / name)
        (scripts / name).chmod(0o755)
    # The menus load it; with no lib.sh here it keeps root_environment's locations.
    shutil.copyfile(ROOT / "scripts" / "menu-settings.sh", scripts / "menu-settings.sh")
    shutil.copy(ROOT / "scripts" / "service-check.sh", scripts / "service-check.sh")
    fixtures = root / "fixtures"
    fixtures.mkdir()
    if gum:
        shutil.copyfile(ROOT / "scripts" / "ui.sh", scripts / "ui.sh")
    else:
        (scripts / "ui.sh").write_text(UI_DOUBLE)
    pulsar = root / "pulsar"
    pulsar.write_text(PULSAR_DOUBLE)
    pulsar.chmod(0o755)
    for name, body in (("check-memory.sh", 'if [ -f "$FIXTURES/low-memory-$3" ]; then '
                                          """echo '{"kind":"pulsar-memory-check","mode":"cold-start","result":"fail","head_available_gib":12}'; exit 1; fi; """
                                          """echo '{"kind":"pulsar-memory-check","mode":"cold-start","result":"pass","head_available_gib":100}'"""),
                       ("check-weights.sh", 'printf "%s\\n" "$*" >> "$FIXTURES/weights"; test ! -e "$FIXTURES/missing"'),
                       ("node-prerequisites.sh", 'echo "prerequisites $1" >> "$PULSAR_LOG"; cat "$FIXTURES/hf.json"'),
                       ("with-connect-card.sh", 'exec "$@"'),
                       ("cluster-overview.sh", 'echo "cluster check" >> "$PULSAR_LOG"')):
        script = scripts / name
        if not script.exists():
            script.write_text(f"#!/usr/bin/env bash\n{body}\n")
            script.chmod(0o755)
    (fixtures / "hf.json").write_text(json.dumps(HF_OK))
    # The catalog is a double: list --json prints CATALOG_FILE; show and results print a line.
    binary = root / "bin"
    binary.mkdir()
    python = binary / "python3"
    python.write_text('#!/usr/bin/env bash\n'
                      'if [ "${1:-}" = -m ] && [ "${2:-}" = model_library.catalog ]; then\n'
                      '  [ "${PULSAR_CATALOG_READ:-}" = pulsar ] || { echo "a menu read the catalog without ./pulsar models, so without .env" >&2; exit 97; }\n'
                      '  case "${3:-}" in list) exec cat "$CATALOG_FILE" ;; *) echo "catalog ${*:3}"; exit 0 ;; esac\n'
                      f'fi\nexec {sys.executable} "$@"\n')
    python.chmod(0o755)
    for name in ("ssh", "docker", "curl", "nvidia-smi", "hf"):
        (binary / name).write_text('#!/usr/bin/env bash\necho "probe: $0" >> "$PULSAR_LOG"\nexit 1\n')
        (binary / name).chmod(0o755)
    (root / "topology.json").write_text(json.dumps(topology()))


def root_environment(root: Path) -> dict:
    """The variables a menu run from build_root's ROOT needs: every saved record is the fixture's."""
    return dict(PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1", PULSAR_LOG=str(root / "pulsar.log"),
                FIXTURES=str(root / "fixtures"), CATALOG_FILE=str(root / "catalog.json"),
                PATH=f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}",
                CLUSTER_TOPOLOGY_FILE=str(root / "topology.json"),
                PULSAR_CLUSTER_CHANGES_FILE=str(root / "cluster-changes.json"),
                PULSAR_SERVICE_INVENTORY_FILE=str(root / "service-inventory.json"),
                PULSAR_STORAGE_BUDGET_FILE=str(root / "storage-budget.json"),
                PULSAR_MODEL_LIBRARY_DIR=str(root / "model-library"),
                PULSAR_COLD_ROOT="", TMPDIR=str(root))


class Harness(unittest.TestCase):
    MENUS = ("serve-menu.sh", "cluster-review.sh")
    MENU = "serve-menu.sh"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        build_root(self.root, self.MENUS)
        self.fixtures = self.root / "fixtures"
        self.choose_log = self.root / "choose.log"
        self.confirm_log = self.root / "confirm.log"
        self.default_log = self.root / "default.log"
        self.answers = self.root / "answers"
        self.log = self.root / "pulsar.log"
        self.catalog = self.root / "catalog.json"
        self.topology = self.root / "topology.json"
        self.changes = self.root / "cluster-changes.json"
        self.save_changes(*changes())
        self.inventory(OTHER_RUNNING)

    def fail_plan_read(self):
        """Let the planner print valid output, then report a failed read."""
        wrapper = self.root / "bin/python3"
        first, body = wrapper.read_text().split("\n", 1)
        wrapper.write_text(first + "\n" + r'''
if [[ $1 = -m && ( $2 = scripts.serve_plan || $2 = scripts.models_page || $2 = scripts.start_reasons ||
                    $2 = scripts.services_page || $2 = scripts.download_page || $2 = scripts.terminal_format ) ]]; then
    if [[ ( $FAIL_READ = recovery && $3 = outcome && " $* " = *" --choices "* ) ||
          ( $FAIL_READ = service-shown && $3 = command && " $* " = *" --shown "* ) ||
          ( $FAIL_READ = service-name && $3 = command && " $* " = *" --action model "* ) ||
          ( $FAIL_READ = selected-model && $3 = local && " $* " = *" --selected "* ) ||
          ( $FAIL_READ = archive-recheck && $3 = local && " $* " = *" --selected "* &&
            -f $FIXTURES/files.count && $(wc -l <"$FIXTURES/files.count") -gt 1 ) ||
          ( $FAIL_READ = registered-files && $3 = registration && " $* " = *" --plan "* ) ||
          ( $FAIL_READ = save-flags && $3 = entry && $4 = --save-flags ) ||
          ( $3 = "$FAIL_READ" && " $* " != *" --preview "* ) ]]; then
        if [[ $FAIL_AFTER_PREPARE != 1 || -e $FIXTURES/prepare.count ]]; then
            if [[ $FAIL_OUTPUT = partial ]]; then "$TEST_PYTHON" "$@"; fi
            if [[ $FAIL_OUTPUT = no-hosts ]]; then "$TEST_PYTHON" "$@" | cut -f1,2; fi
            printf '%s %s\n' "$2" "$3" >> "$FIXTURES/failed-read"
            exit "${FAIL_READ_RC:-2}"
        fi
    fi
fi
''' + body)
        return {"TEST_PYTHON": sys.executable}

    def reviewed_stops(self, **results):
        from tests.test_catalog import stop_runner
        ui = self.root / "scripts/ui.sh"
        ui.write_text((ROOT / "scripts/ui.sh").read_text() + UI_DOUBLE)
        return stop_runner(self.root, **results)

    def save_changes(self, record, minutes, kept):
        saved.save_changes(record, self.changes, clock=lambda: utc(NOW - timedelta(minutes=minutes)))
        if kept:
            saved.keep_changes(self.changes)

    def entries(self, *rows):
        self.catalog.write_text(json.dumps(catalog_document(*rows)))

    def fixture(self, key, document=None, rc=None, nth=None):
        if key == "prepare-plan" and isinstance(document, dict) and document.get("ok"):
            result = document["result"]
            if result.get("kind") == "pulsar-preparation-plan":
                topology_id = json.loads(self.topology.read_text())["topology_id"]
                document = envelope({"spec_id": SPEC, "topology_id": topology_id, **result})
        name = f"{key}.{nth}" if nth else key
        if document is not None:
            (self.fixtures / f"{name}.json").write_text(json.dumps(document))
        if rc is not None:
            (self.fixtures / f"{name}.rc").write_text(str(rc))

    def inventory(self, document):
        self.fixture("inventory", document)

    def run_menu(self, answers, *arguments, **extra):
        self.answers.write_text("".join(f"{answer}\n" for answer in answers))
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("PULSAR_", "CLUSTER_", "GUM_")) and key not in ("VLLM_API_KEY", "API_KEY")}
        env.update(root_environment(self.root))
        env.update(CHOOSE_LOG=str(self.choose_log), CONFIRM_LOG=str(self.confirm_log),
                   DEFAULT_LOG=str(self.default_log), ANSWERS=str(self.answers))
        env.update(extra)
        first = len(self.menus())
        result = subprocess.run(["bash", str(self.root / "scripts" / self.MENU), *arguments], env=env,
                                cwd=str(self.root), text=True, capture_output=True, timeout=120)
        self.assertNotIn("UNEXPECTED MENU", self.choose_log.read_text() if self.choose_log.exists() else "",
                         result.stdout + result.stderr)
        if extra.get("PULSAR_MENU_PARENT"):
            for menu in self.menus()[first:]:
                for line in menu:
                    # A fixture can supply a literal hostname such as this-node.
                    # Its test checks the complete name and ID separately.
                    for value in getattr(self, "machine_labels", ()):
                        line = line.replace(value, "MACHINE")
                    self.assertNotRegex(line, OLD_LABELS, menu)
        return result

    def menus(self):
        # A card is a multi-line choice and may end with a blank line, so menus end with a marker.
        text = self.choose_log.read_text() if self.choose_log.exists() else ""
        return [[line for line in block.splitlines() if line.strip()]
                for block in text.split("-- end of menu --\n") if block.strip()]

    def commands(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def ran(self):
        """The commands that change something: no preview, no inventory."""
        return [line for line in self.commands() if "--json" not in line and not line.startswith("prerequisites")]

    def assert_plain_choices(self):
        """No choice outside Advanced names a low-level noun or a spec ID (design rule 1)."""
        for menu in self.menus():
            for label in menu[1:]:
                self.assertIsNone(STANDALONE_FORBIDDEN.search(label), label)

    def assert_no_unapproved_authority(self):
        for line in self.commands():
            self.assertNotIn("--replace", line)
            self.assertNotIn("--pull-image", line)
            if "--pull" in line:
                self.assertTrue(line.startswith("image stage "), line)
            # --json keeps the exact-ID contract, and image takes no shortened ID.
            if "--json" in line or line.startswith("image "):
                for word in line.split():
                    if len(word) >= 12 and all(char in "0123456789abcdef" for char in word):
                        self.assertEqual(len(word), 64, line)


class Entry(Harness):
    def setUp(self):
        super().setUp()
        self.entries(checked(home=HOME, local_state="ready"))

    def test_a_recent_unchanged_check_goes_straight_to_the_list_without_discovery(self):
        result = self.run_menu(["Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), ["inventory --json"])
        self.assertEqual(self.menus()[0][0], "Serve a model")
        self.assertIn("ready to start", " ".join(self.menus()[0]))
        self.assert_plain_choices()

    def test_membership_saved_where_dotenv_says_is_the_one_the_plan_reads(self):
        # Every ./pulsar command takes CLUSTER_TOPOLOGY_FILE from lib.sh, which reads this checkout's
        # .env; the double stands in for it. The process value names no file.
        (self.root / "topology.json").rename(self.root / "dotenv-topology.json")
        (self.root / "scripts" / "lib.sh").write_text(f"CLUSTER_TOPOLOGY_FILE={self.root / 'dotenv-topology.json'}\n")
        result = self.run_menu(["Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), ["inventory --json"])
        self.assertEqual(self.menus()[0][0], "Serve a model")
        self.assertIn("ready to start", " ".join(self.menus()[0]))

    def test_an_old_check_runs_one_discovery_first(self):
        self.save_changes(*changes(minutes=20))
        record = self.root / "after.json"
        saved.save_changes(changes()[0], record)
        result = self.run_menu(["Back"], CHANGES_AFTER=str(record))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), ["topology detect --json", "inventory --json"])

    def test_a_discovery_that_saves_nothing_is_not_read_as_unchanged(self):
        self.save_changes(*changes(minutes=20))
        self.fixture("detect", rc=1)
        result = self.run_menu(["Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [["Serve a model", "Serve on the cluster as saved", "Back"]])
        self.assertEqual(self.default_log.read_text().splitlines(), ["Serve a model\t1"])
        self.assertIn("✗ The cluster check did not finish", result.stdout)
        self.assertEqual(self.ran(), [])

    def test_a_kept_node_is_not_asked_about_again(self):
        self.save_changes(*changes(missing=["n2"], kept=True))
        result = self.run_menu(["Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[0][0], "Serve a model")

    def test_a_change_opens_review_with_serve_as_saved_and_a_plan_on_a_silent_node_does_not_run(self):
        self.save_changes(*changes(missing=["n2"]))
        self.inventory(NOTHING_RUNNING)
        result = self.run_menu(["Serve on the cluster as saved", "0", "Cancel", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        review = self.menus()[0]
        self.assertEqual(review, ["Review detected changes", "Keep spark-3; it is only down",
                                  "Save the cluster without spark-3", "Serve on the cluster as saved", "Back"])
        plan = self.menus()[2]
        self.assertNotIn("Go ahead", plan)
        self.assertIn("spark-3 did not answer the last cluster check", " ".join(result.stdout.split()))
        self.assert_plain_choices()

    def test_enter_in_change_review_leaves_saved_answers_unchanged(self):
        self.save_changes(*changes(missing=["n2"]))
        self.inventory(NOTHING_RUNNING)
        before = self.changes.read_bytes()
        result = self.run_menu(["enter"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.changes.read_bytes(), before)
        self.assertEqual(self.commands(), ["inventory --json"])
        self.assertEqual(len(self.menus()), 1)

    def test_home_from_a_cluster_check_leaves_the_serving_route(self):
        self.save_changes(*changes(missing=["n2"]))
        (self.root / "service-inventory.json").write_text(json.dumps({**OTHER_RUNNING, "generated_at": utc(NOW)}))
        check = self.root / "scripts/cluster-overview.sh"
        check.write_text(check.read_text() + "exit 90\n")
        before = self.changes.read_bytes()
        for args in ((), ("--ready",), ("--switch-from", OTHER)):
            with self.subTest(args=args):
                self.answers = self.root / (args[0] if args else "serve")
                start = len(self.commands())
                result = self.run_menu(["Check cluster health"], *args,
                                       PULSAR_MENU_PARENT="Home › Help and troubleshooting › Diagnose startup problems")
                self.assertEqual(result.returncode, 90, result.stderr)
                self.assertEqual(self.commands()[start:], ["inventory --json", "cluster check"])
                self.assertEqual(self.changes.read_bytes(), before)

    def test_an_inherited_cursor_cannot_approve_a_stop_to_save_membership(self):
        self.save_changes(*changes(missing=["n2"]))
        (self.root / "service-inventory.json").write_text(json.dumps({**OTHER_RUNNING, "generated_at": utc(NOW)}))
        result = self.run_menu(["Stop the running service, save the change, then continue", "enter"],
                               PULSAR_CHOOSE_DEFAULT="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[1], ["Stop, save, then continue", "Cancel", "Go ahead"])
        self.assertEqual(self.ran(), [])

    def test_stop_and_save_cannot_continue_after_the_separate_stop_is_declined(self):
        self.save_changes(*changes(missing=["n2"]))
        (self.root / "service-inventory.json").write_text(json.dumps({**OTHER_RUNNING, "generated_at": utc(NOW)}))
        before = self.changes.read_bytes()
        log = self.reviewed_stops()
        result = self.run_menu(["Stop the running service, save the change, then continue",
                                "Stop services and save membership", "no", "Continue"], PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.changes.read_bytes(), before)
        self.assertEqual(self.ran(), [])
        preview = json.loads(log.read_text())
        self.assertEqual(preview[:2], ["preview", "--reference"])
        self.assertEqual(preview[3:5], ["--discovery", saved.review_key(saved.load_changes(self.changes))])
        self.assertEqual(preview[-2:], ["membership", OTHER])
        self.assertIn("cluster was not saved", result.stdout)

    def test_a_discovery_change_during_membership_review_cannot_request_a_stop(self):
        self.save_changes(*changes(missing=["n2"]))
        (self.root / "service-inventory.json").write_text(json.dumps({**OTHER_RUNNING, "generated_at": utc(NOW)}))
        log = self.reviewed_stops()
        updated = self.root / "answered.json"
        saved.save_changes(changes()[0], updated)
        ui = self.root / "scripts/ui.sh"
        ui.write_text(ui.read_text().replace("choose_index() {", '''choose_index() {
  if [ "$1" = "Review detected changes" ]; then cp "$NEW_CHANGES" "$PULSAR_CLUSTER_CHANGES_FILE"; fi
'''))
        result = self.run_menu(["Stop the running service, save the change, then continue", "Continue"],
                               PULSAR_MENU_PARENT="Home", NEW_CHANGES=str(updated))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Nothing was stopped or saved", " ".join(result.stdout.split()))
        self.assertEqual(self.changes.read_bytes(), updated.read_bytes())
        self.assertFalse(log.exists())
        self.assertEqual(self.ran(), [])

    def test_a_scope_change_blocks_both_membership_and_enrollment(self):
        self.save_changes(*changes(missing=["n2"]))
        (self.root / "service-inventory.json").write_text(json.dumps({**OTHER_RUNNING, "generated_at": utc(NOW)}))
        before = self.changes.read_bytes()
        log = self.reviewed_stops(apply=(3,))
        result = self.run_menu(["Stop the running service, save the change, then continue",
                                "Stop services and save membership", "yes", "Continue"], PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.changes.read_bytes(), before)
        self.assertEqual(self.ran(), [])
        preview, applied = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(preview[-2:], ["membership", OTHER])
        self.assertEqual(applied[2:], preview[1:])

    def test_failed_read_cannot_pass_a_partial_stop_list_or_membership_option_to_review(self):
        self.save_changes(*changes(missing=["n2"]))
        (self.root / "service-inventory.json").write_text(json.dumps({**OTHER_RUNNING, "generated_at": utc(NOW)}))
        log = self.reviewed_stops()
        env = self.fail_plan_read()
        for stage in ("running", "save-flags"):
            for rc in (2, 130):
                with self.subTest(stage=stage, rc=rc):
                    self.answers = self.root / f"{stage}-{rc}"
                    result = self.run_menu(["Stop the running service, save the change, then continue", "Continue"],
                                           PULSAR_MENU_PARENT="Home", FAIL_READ=stage, FAIL_READ_RC=str(rc),
                                           FAIL_OUTPUT="partial", **env)
                    self.assertEqual(result.returncode, 130 if rc == 130 else 0, result.stdout + result.stderr)
                    self.assertFalse(log.exists())
                    self.assertEqual(self.ran(), [])
                    if rc == 2:
                        self.assertIn("Nothing was stopped or saved", " ".join(result.stdout.split()))

    def test_a_membership_stop_needs_complete_services_and_an_explicit_save_option(self):
        self.save_changes(*changes(missing=["n2"]))
        (self.root / "service-inventory.json").write_text(json.dumps({**OTHER_RUNNING, "generated_at": utc(NOW)}))
        log = self.reviewed_stops()
        env = self.fail_plan_read()
        for stage, output in (("running", "no-hosts"), ("save-flags", "empty")):
            with self.subTest(stage=stage):
                self.answers = self.root / stage
                result = self.run_menu(["Stop the running service, save the change, then continue", "Continue"],
                                       PULSAR_MENU_PARENT="Home", FAIL_READ=stage, FAIL_READ_RC="0",
                                       FAIL_OUTPUT=output, **env)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(self.menus()[-1], ["Not saved", "Continue"])
                self.assertFalse(log.exists())
                self.assertEqual(self.ran(), [])

    def test_a_declined_save_cannot_enroll_a_concurrent_writers_machines(self):
        self.save_changes(*changes(missing=["n2"]))
        (self.root / "service-inventory.json").write_text(json.dumps({**OTHER_RUNNING, "generated_at": utc(NOW)}))
        other = topology()
        other.update(topology_id="b" * 64, nodes=other["nodes"][:2])
        new = self.root / "saved-elsewhere.json"
        new.write_text(json.dumps(other))
        launcher = self.root / "pulsar"
        launcher.write_text(launcher.read_text().replace('exit "$rc"', '''
if [[ $key = configure && ${_PULSAR_SETUP_CONFIGURE:-} = 1 ]]; then exit 125; fi
exit "$rc"'''))
        log = self.reviewed_stops()
        result = self.run_menu(["Stop the running service, save the change, then continue", "1", "yes", "Continue"],
                               SAVED_TOPOLOGY=str(new), PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Save cancelled", result.stdout)
        self.assertEqual(self.topology.read_bytes(), new.read_bytes())
        self.assertEqual(self.ran(), ["topology configure --remove-missing"])
        self.assertEqual(log.read_text().count('"apply"'), 1)

    def test_a_running_service_offers_stop_save_then_continue(self):
        self.save_changes(*changes(missing=["n2"]))
        (self.root / "service-inventory.json").write_text(json.dumps({**OTHER_RUNNING, "generated_at": utc(NOW)}))
        self.entries(checked(home=HOME, local_state="ready"),
                     checked(spec_id=OTHER, model_id="org/other", home=HOME, local_state="ready"))
        new = self.root / "saved-topology.json"
        two = topology()
        two["topology_id"] = "b" * 64
        two["nodes"] = two["nodes"][:2]
        new.write_text(json.dumps(two))
        self.fixture("stop", rc=0)
        (self.fixtures / "stop.inventory").write_text(json.dumps(NOTHING_RUNNING))
        result = self.run_menu(["Stop the running service, save the change, then continue", "Go ahead", "Back"],
                               SAVED_TOPOLOGY=str(new))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Stop the running service, save the change, then continue", self.menus()[0])
        self.assertEqual(self.menus()[1], ["Stop, save, then continue", "Cancel", "Go ahead"])
        self.assertEqual(self.ran(), [f"stop {OTHER}", "topology configure --remove-missing", "ssh-trust enroll"])
        text = " ".join(result.stdout.split())
        self.assertIn("Nothing serves from step 1 until that Start.", text)
        self.assertEqual(self.menus()[2][0], "Serve a model")


    def test_getting_a_model_ready_never_offers_to_stop_a_running_service_to_save_a_change(self):
        # Get a model ready starts nothing, so a Stop to save the change would leave the cluster idle.
        self.save_changes(*changes(missing=["n2"]))
        (self.root / "service-inventory.json").write_text(json.dumps({**OTHER_RUNNING, "generated_at": utc(NOW)}))
        self.entries(checked(home=HOME, local_state="ready"),
                     checked(spec_id=OTHER, model_id="org/other", home=HOME, local_state="ready"))
        result = self.run_menu(["Get it ready on the cluster as saved", "Back"], "--ready")
        self.assertEqual(result.returncode, 0, result.stderr)
        review = self.menus()[0]
        self.assertEqual(review[0], "Review detected changes")
        self.assertIn("Get it ready on the cluster as saved", review)
        self.assertNotIn("Serve on the cluster as saved", review)
        self.assertFalse([label for label in review if label.startswith("Stop ")], review)
        self.assertEqual(self.menus()[1][0], "Get a model ready")
        self.assertEqual(self.ran(), [])
        self.assert_plain_choices()


class Switch(Harness):
    """A ready model with another service in the way: Stop, then Start."""

    def setUp(self):
        super().setUp()
        self.entries(checked(home=HOME, local_state="ready"),
                     checked(spec_id=OTHER, model_id="org/other", home=HOME, local_state="ready"))
        self.fixture("prepare-plan", envelope(prepare_plan(("n0", "reuse"), ("n1", "reuse"), ("n2", "reuse"))))
        self.fixture("image-plan", envelope(image_plan((0, "ok"), (1, "ok"), (2, "ok"))))
        self.fixture("start-plan", start_blocked("port_in_use"), rc=1)
        (self.fixtures / "stop.inventory").write_text(json.dumps(NOTHING_RUNNING))

    def test_selected_recipe_reaches_only_its_plan_and_defaults_to_cancel(self):
        result = self.run_menu(["enter"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models › org/model")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [["Serve model", "Cancel", "Switch model", "Recipe details…",
                                         "Diagnose startup problems…"]])
        self.assertIn(f"Selected spec {SPEC[:12]}", " ".join(result.stdout.split()))
        self.assertIn("Original files spark-1", " ".join(result.stdout.split()))
        self.assertIn("Review the listed stops separately.", result.stdout)
        self.assertIn(f"start {SPEC} --dry-run --json", self.commands())
        self.assertEqual(self.ran(), [])

    def test_guided_results_stay_with_the_selected_spec_when_the_service_changes(self):
        machines = ["head", "w1", "w2"]
        modified = inventory((SPEC, "running", machines, False))
        modified["services"][0].update(selected_spec_id=SPEC, spec_id=OTHER)
        self.entries(checked(home=HOME, local_state="ready"),
                     checked(spec_id=OTHER, home=HOME, local_state="ready"))
        for mode in ((), ("--ready",)):
            for state, capture, rc in (("modified", modified, 0), ("unknown", modified, 1),
                                       ("original", inventory((SPEC, "running", machines)), 0)):
                with self.subTest(mode=mode, state=state):
                    self.answers = self.root / f"answers-{len(mode)}-{state}"
                    self.fixture("inventory", capture, rc=rc)
                    start = len(self.commands())
                    result = self.run_menu(["Recipe details…", "Published results", "Back", "Cancel"],
                                           *mode, "--selected-spec", SPEC, COLUMNS="44",
                                           PULSAR_MENU_PARENT="Home › Running services › org/model › org/model")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    text = " ".join(result.stdout.split())
                    self.assertIn(f"For a modified recipe, use them for reference only. catalog results {SPEC}", text)
                    self.assertNotIn(f"catalog results {OTHER}", text)
                    self.assertEqual("The observed service used a modified recipe." in text, state == "modified")
                    # Building the plan retries a failed entry check. Details must add no checks.
                    expected = ["inventory --json"] * (2 if rc else 1)
                    expected.extend([f"model prepare {SPEC} --plan --json", f"image stage {SPEC} --plan --json"])
                    if not mode:
                        expected.append(f"start {SPEC} --dry-run --json")
                    self.assertEqual(self.commands()[start:], expected)
                    self.assertEqual(self.ran(), [])

    def test_plan_diagnosis_reopens_captured_checks_and_returns_to_cancel(self):
        shutil.copy2(ROOT / "scripts/why-not-start.sh", self.root / "scripts")
        result = self.run_menu(["Diagnose startup problems…", "Review serving plan…", "enter"],
                               "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Previous result", result.stdout)
        self.assertIn("Review serving plan…", " ".join(result.stdout.split()))
        self.assertNotIn("Serve a model…", result.stdout)
        self.assertIn("Machines spark-1 → spark-2 → spark-3", " ".join(result.stdout.split()))
        self.assertEqual(self.menus()[0], self.menus()[2])
        self.assertEqual(self.menus()[1], ["Diagnose startup problems", "Detailed inventory…",
                                           "Review serving plan…", "Check again", "Back"])
        self.assertEqual(self.commands().count("inventory --json"), 1)
        self.assertEqual(self.commands().count(f"start {SPEC} --dry-run --json"), 1)
        self.assertEqual(self.ran(), [])

    def test_plan_diagnosis_reports_a_changed_order_before_reading_the_result(self):
        shutil.copy2(ROOT / "scripts/why-not-start.sh", self.root / "scripts")
        changed = topology()
        changed["nodes"].reverse()
        for rank, node in enumerate(changed["nodes"]):
            node["rank"] = rank
        self.fixture("after-review", changed)
        result = self.run_menu(["Diagnose startup problems…", "Continue"], "--selected-spec", SPEC,
                               PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("the selected plan changed", result.stderr)
        self.assertEqual(self.menus()[1], ["Review recipe and machines", "Continue"])
        self.assertNotIn("Previous result", result.stdout)
        self.assertEqual(self.commands().count(f"start {SPEC} --dry-run --json"), 1)
        self.assertEqual(self.ran(), [])

    def test_restart_diagnosis_rejects_a_change_during_the_first_check(self):
        shutil.copy2(ROOT / "scripts/why-not-start.sh", self.root / "scripts")
        changed = topology()
        changed["nodes"].reverse()
        for rank, node in enumerate(changed["nodes"]):
            node["rank"] = rank
        self.fixture("changed", changed)
        # The catalog is read for Restart, diagnosis and finally the first dry run.
        script = self.root / "pulsar"
        script.write_text(script.read_text().replace('case "${1:-} ${2:-}" in', '''
if [[ $1 = models && $2 = list ]]; then
  echo call >> "$TMPDIR/list.count"
  if [ "$(wc -l < "$TMPDIR/list.count")" = 3 ]; then
    cp "$FIXTURES/changed.json" "$CLUSTER_TOPOLOGY_FILE"
  fi
fi
case "${1:-} ${2:-}" in'''))
        result = self.run_menu(["Diagnose startup problems…", "enter", "enter"], "--restart", OTHER,
                               PULSAR_MENU_PARENT="Home › Running services")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[1], ["Review selection", "Continue"])
        self.assertIn("The recipe or machines could not be confirmed", " ".join(result.stdout.split()))
        self.assertNotIn(f"start {OTHER} --dry-run --json", self.commands())
        self.assertEqual(self.ran(), [])

    def test_plan_rechecks_once_if_the_diagnosis_did_not_change(self):
        shutil.copy2(ROOT / "scripts/why-not-start.sh", self.root / "scripts")
        result = self.run_menu(["Diagnose startup problems…", "Check again", "Back", "enter"],
                               "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands().count(f"start {SPEC} --dry-run --json"), 2)
        self.assertEqual(self.commands().count("inventory --json"), 1)
        self.assertEqual(self.menus()[-1], self.menus()[0])
        self.assertEqual(self.ran(), [])

    def test_changed_blockers_in_diagnosis_require_a_fresh_review(self):
        shutil.copy2(ROOT / "scripts/why-not-start.sh", self.root / "scripts")
        self.fixture("start-plan", start_blocked("fabric_incomplete"), rc=1)
        self.fixture("start-plan", start_blocked("port_in_use"), rc=1, nth=1)
        result = self.run_menu(["Diagnose startup problems…", "Check again", "Back", "enter"],
                               "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertEqual(self.commands().count(f"start {SPEC} --dry-run --json"), 3)
        self.assertEqual(self.commands().count("inventory --json"), 2)
        self.assertEqual(self.menus()[-1][:2], ["Serve model", "Cancel"])
        self.assertIn("Switch model", self.menus()[0])
        self.assertNotIn("Switch model", self.menus()[-1])
        self.assertEqual(self.ran(), [])

    def test_a_failed_plan_read_never_executes_an_image_step_or_a_following_stop(self):
        log = self.reviewed_stops()
        self.fixture("image-plan", envelope(image_plan((0, "ok"), (1, "missing"), (2, "ok"))))
        env = self.fail_plan_read()
        for read in ("steps", "check-step", "command"):
            with self.subTest(read=read):
                self.answers = self.root / read
                result = self.run_menu(["1", "enter"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models",
                                       FAIL_READ=read, FAIL_OUTPUT="partial", **env)
                self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
                self.assertIn("could not be read" if read != "check-step" else "plan check did not finish",
                              " ".join(result.stdout.split()))
                self.assertEqual(self.ran(), [])
                self.assertFalse(log.exists())

    def test_failed_recipe_or_plan_choices_never_reach_start(self):
        self.inventory(NOTHING_RUNNING)
        self.fixture("start-plan", envelope({"checks": []}), rc=0)
        env = self.fail_plan_read()
        for stage in ("list", "choices"):
            for code in (2, 130):
                with self.subTest(stage=stage, code=code):
                    self.answers = self.root / f"{stage}-{code}"
                    args = () if stage == "list" else ("--selected-spec", SPEC)
                    answers = ["enter", "Start model"] if stage == "list" else ["Start model"]
                    result = self.run_menu(answers, *args, PULSAR_MENU_PARENT="Home", FAIL_READ=stage,
                                           FAIL_READ_RC=str(code), FAIL_OUTPUT="partial", **env)
                    self.assertEqual(result.returncode, 130 if code == 130 else 0, result.stdout + result.stderr)
                    self.assertEqual(self.menus(), [])
                    self.assertEqual(self.ran(), [])

    def test_start_requires_one_observation_of_each_selected_machine_in_the_saved_cluster(self):
        self.fixture("start-plan", envelope({"checks": []}), rc=0)
        for change in ("dropped", "duplicate", "unconfirmed", "position", "unset", "cluster"):
            with self.subTest(change=change):
                doc = inventory()
                machine = doc["nodes"]["w1"]
                if change == "dropped":
                    del doc["nodes"]["w1"]
                elif change == "duplicate":
                    doc["nodes"]["duplicate"] = machine.copy()
                elif change == "unconfirmed":
                    machine["confirmed"] = False
                elif change == "position":
                    machine["topology_index"] = 2
                elif change == "unset":
                    machine["probe_status"] = "unset"
                else:
                    doc["topology_id"] = "b" * 64
                self.inventory(doc)
                self.answers = self.root / f"inventory-{change}"
                review = self.run_menu(["Cancel"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home")
                self.assertEqual(review.returncode, 0, review.stdout + review.stderr)
                self.assertNotIn("Start model", self.menus()[-1])
                self.assertIn("Running services could not be checked", " ".join(review.stdout.split()))
                self.assertEqual(self.ran(), [])

    def test_failed_inventory_cannot_offer_start_or_claim_files_are_ready(self):
        self.fixture("start-plan", envelope({"checks": []}), rc=0)
        for code, result in ((2, NOTHING_RUNNING), (0, {})):
            with self.subTest(code=code):
                self.fixture("inventory", result, rc=code)
                self.answers = self.root / f"inventory-{code}"
                review = self.run_menu(["Cancel"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home")
                self.assertEqual(review.returncode, 0, review.stdout + review.stderr)
                self.assertNotIn("Start model", self.menus()[-1])
                self.assertIn("Running services could not be checked", " ".join(review.stdout.split()))
                self.assertNotIn("files are ready", " ".join(review.stdout.split()))
                self.assertEqual(self.ran(), [])

    def test_a_start_preview_with_both_result_and_error_cannot_offer_start(self):
        self.inventory(NOTHING_RUNNING)
        for ok in (True, False):
            with self.subTest(ok=ok):
                self.answers = self.root / f"contradiction-{ok}"
                self.fixture("start-plan", {**start_blocked("memory_insufficient"), "ok": ok, "result": {"checks": []}},
                             rc=int(not ok))
                review = self.run_menu(["Cancel"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home")
                self.assertEqual(review.returncode, 0, review.stderr)
                self.assertIn("Start preview did not finish successfully", " ".join(review.stdout.split()))
                self.assertNotIn("Start model", self.menus()[-1])
                self.assertEqual(self.ran(), [])

    def test_failed_preview_cannot_offer_start_or_claim_readiness_despite_printing_success(self):
        self.inventory(NOTHING_RUNNING)
        self.fixture("start-plan", envelope({"checks": []}), rc=0)
        for key in ("prepare-plan", "image-plan", "start-plan"):
            for ready in (False, True):
                if ready and key == "start-plan":
                    continue
                with self.subTest(key=key, ready=ready):
                    self.answers = self.root / f"failure-{key}-{ready}"
                    self.fixture(key, rc=2)
                    args = ["--ready"] if ready else []
                    review = self.run_menu(["Cancel"], "--selected-spec", SPEC, *args, PULSAR_MENU_PARENT="Home")
                    self.assertEqual(review.returncode, 0, review.stderr)
                    self.assertEqual(review.stdout.count("Blocked:"), 1, review.stdout)
                    self.assertNotIn("files are ready", review.stdout)
                    self.assertNotIn("Start model", self.menus()[-1])
                    self.assertNotIn("Prepare without starting", self.menus()[-1][1:])
                    self.assertEqual(self.ran(), [])
                    self.fixture(key, rc=0)

    def test_failed_preview_list_never_runs_previews_or_offers_start(self):
        self.inventory(NOTHING_RUNNING)
        env = self.fail_plan_read()
        for code in (2, 130):
            with self.subTest(code=code):
                self.answers = self.root / f"previews-{code}"
                self.choose_log = self.root / f"previews-{code}.log"
                result = self.run_menu(["Continue"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home",
                                       FAIL_READ="previews", FAIL_READ_RC=str(code), FAIL_OUTPUT="partial", **env)
                self.assertEqual(result.returncode, 130 if code == 130 else 0, result.stdout + result.stderr)
                if code == 2:
                    self.assertIn("Preview commands unavailable", result.stderr)
                self.assertEqual(self.menus(), [] if code == 130 else [["Plan not made", "Continue"]])
                self.assertEqual(set(self.commands()), {"inventory --json"})
                self.assertEqual(self.ran(), [])

    def test_interrupted_plan_details_cannot_open_change_plan(self):
        self.fixture("image-plan", envelope(image_plan((0, "ok"), (1, "missing"), (2, "ok"))))
        result = self.run_menu(["Change plan…"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home",
                               FAIL_READ="facts", FAIL_READ_RC="130", FAIL_OUTPUT="partial", **self.fail_plan_read())
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.assertEqual([menu[0] for menu in self.menus()], ["Serve model"])
        self.assertEqual(self.ran(), [])

    def test_a_diagnosed_machine_no_longer_eligible_cannot_be_replaced_by_the_default(self):
        self.entries(checked(geometry={"nodes": 1, "tp": 1, "pp": 1}, home=HOME, local_state="ready"))
        self.inventory(NOTHING_RUNNING)
        (self.fixtures / "low-memory-n1").touch()
        result = self.run_menu(["enter"], "--selected-spec", SPEC, "--node", "n1", PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("diagnosed placement is no longer available", result.stderr)
        self.assertEqual(self.menus(), [["Machine selection", "Continue"]])
        self.assertEqual(self.commands(), ["inventory --json"])

    def test_a_recipe_removed_during_membership_review_cannot_reach_the_plan(self):
        self.save_changes(*changes(missing=["n2"]))
        self.fixture("updated", {"entries": [checked(spec_id=OTHER, model_id="org/other")]})
        (self.root / "scripts/cluster-review.sh").write_text(
            '#!/usr/bin/env bash\ncat "$FIXTURES/updated.json" > "$CATALOG_FILE"\nexit 20\n')
        result = self.run_menu(["enter"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertEqual(self.menus(), [["Recipe unavailable", "Continue"]])
        self.assertEqual(self.commands(), ["inventory --json"])

    def test_selected_preparation_omits_start_and_stop_even_when_another_service_is_running(self):
        result = self.run_menu(["enter"], "--ready", "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus(), [["Prepare without starting", "Cancel", "Recipe details…"]])
        self.assertTrue(any(line.startswith(f"model prepare {SPEC} ") for line in self.commands()))
        self.assertFalse(any(line.startswith(("start ", "stop ")) for line in self.commands()))
        self.assertEqual(self.ran(), [])

    def test_removed_guarded_and_short_selections_cannot_fall_through_to_another_recipe(self):
        self.entries(checked(start_supported=False, start_unsupported_reason="guard_unsupported"),
                     checked(spec_id=OTHER, model_id="org/other", home=HOME, local_state="ready"))
        for selected, rc in (("c" * 64, 1), (SPEC, 1), (OTHER[:12], 2)):
            with self.subTest(selected=selected):
                self.answers.with_suffix(".n").unlink(missing_ok=True)
                result = self.run_menu(["enter"], "--selected-spec", selected, PULSAR_MENU_PARENT="Home › Models")
                self.assertEqual(result.returncode, rc, result.stderr)
                self.assertEqual(self.commands(), [])

    def test_start_from_home_with_no_service_returns_on_back_without_another_command(self):
        ui = self.root / "scripts/ui.sh"
        ui.write_text((ROOT / "scripts/ui.sh").read_text() + ui.read_text())
        self.inventory(NOTHING_RUNNING)
        self.fixture("start-plan", envelope({"checks": []}), rc=0)
        self.fixture("launch", {"selected_spec_id": SPEC, "plan_id": "d" * 64})
        result = self.run_menu(["enter", "Start model", "enter"], PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        listing, review, started = self.menus()
        self.assertEqual(listing[0], "Serve a model")
        self.assertEqual(review[:3], ["Serve a model", "Cancel", "Start model"])
        self.assertEqual(started, ["Started", "How to connect", "View logs", "Open running service…", "Back"])
        self.assertIn("Started\t3", self.default_log.read_text().splitlines())
        self.assertEqual(self.ran(), [f"start {SPEC}"])
        self.assert_no_unapproved_authority()

    def test_started_returns_to_its_choices_without_repeating_the_launch(self):
        self.reviewed_stops()
        self.fixture("launch", {"selected_spec_id": SPEC, "plan_id": "d" * 64})
        called = self.root / "called"
        script = self.root / "scripts/services-menu.sh"
        script.write_text('#!/bin/bash\nprintf "%s\\n" "$PULSAR_MENU_PARENT" "$*" >> called\n')
        script.chmod(0o755)
        result = self.run_menu(["Switch model", "yes", "How to connect", "View logs", "Open running service…", "enter"],
                               "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertEqual(self.menus()[-4:], [["Started", "How to connect", "View logs", "Open running service…", "Back"]] * 4)
        self.assertEqual(self.default_log.read_text().splitlines()[-1], "Started\t3")
        self.assertEqual(called.read_text().splitlines(),
                         [line for action in ("request", "logs", "open")
                          for line in ("Home › Models › Serve model › Started", f"--started {SPEC} {'d' * 64} {action} {1:064d}")])
        self.assertEqual(self.ran(), [f"start {SPEC}"])

    def test_start_with_a_different_recipe_in_the_launch_record_offers_only_back(self):
        self.reviewed_stops()
        self.fixture("launch", {"selected_spec_id": OTHER, "plan_id": "d" * 64})
        result = self.run_menu(["Switch model", "yes", "Back"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home")
        self.assertIn("Launch record unavailable", result.stdout)
        self.assertEqual(self.menus()[-1], ["Started", "Back"])
        self.assertEqual(self.ran(), [f"start {SPEC}"])

    def test_a_launch_without_container_ids_cannot_offer_shortcuts(self):
        self.reviewed_stops()
        self.fixture("launch", {"selected_spec_id": SPEC, "plan_id": "d" * 64})
        (self.fixtures / "launch-ids").write_text("")
        result = self.run_menu(["Switch model", "yes", "Back"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home")
        self.assertIn("Launch record unavailable", result.stdout)
        self.assertEqual(self.menus()[-1], ["Started", "Back"])
        self.assertEqual(self.ran(), [f"start {SPEC}"])

    def test_interrupted_container_id_read_leaves_start_without_another_prompt(self):
        self.reviewed_stops()
        self.fixture("launch", {"selected_spec_id": SPEC, "plan_id": "d" * 64})
        reader = self.root / "bin/paste"
        reader.write_text("#!/bin/bash\nexit 130\n")
        reader.chmod(0o755)
        result = self.run_menu(["Switch model", "yes"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.assertNotIn("Launch record unavailable", result.stdout)
        self.assertNotIn("Started", [menu[0] for menu in self.menus()])
        self.assertEqual(self.ran(), [f"start {SPEC}"])

    def test_start_without_a_launch_record_offers_only_back(self):
        self.reviewed_stops()
        result = self.run_menu(["Switch model", "yes", "Back"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home")
        self.assertIn("Launch record unavailable", result.stdout)
        self.assertEqual(self.menus()[-1], ["Started", "Back"])
        self.assertEqual(self.ran(), [f"start {SPEC}"])

    def test_a_selected_run_tells_the_catalog_to_discard_prior_captures(self):
        self.reviewed_stops()
        result = self.run_menu(["Switch model", "yes", "Back"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertEqual(self.ran(), [f"start {SPEC}"])

    def test_compose_cannot_attach_a_new_cluster_to_an_earlier_inventory(self):
        from unittest import mock
        from scripts import serve_plan

        result = self.root / "plan.json"
        args = ["compose", "--from-home", "--spec-id", SPEC, "--repo-root", str(self.root),
                "--inventory", str(self.fixtures / "inventory.json"), "--out", str(result)]
        for key in ("prepare", "image", "start"):
            args.extend(["--preview", f"{key}={self.fixtures / (key + '-plan.json')}"])

        def change_network(*_):
            self.topology.write_text(json.dumps(dict(topology(), topology_id="b" * 64)))
            return {}

        env = {"CLUSTER_TOPOLOGY_FILE": str(self.topology), "PULSAR_CLUSTER_CHANGES_FILE": str(self.changes)}
        for current in (OTHER, SPEC):
            with self.subTest(current=current), mock.patch.dict(os.environ, env), self.catalog.open() as entries, \
                    mock.patch("sys.stdin", entries), \
                    mock.patch.object(serve_plan, "snapshot_sizes", side_effect=change_network):
                self.topology.write_text(json.dumps(topology()))
                self.inventory(inventory((current, "running", ["head", "w1", "w2"])))
                self.assertEqual(serve_plan.main(args), 0)
                plan = json.loads(result.read_text())
                self.assertIn("The saved machines could not be verified.", " ".join(serve_plan.render(plan).split()))
                self.assertNotIn("already running", serve_plan.render(plan))
                self.assertNotIn("go", dict(serve_plan.choices(plan)))

    def test_a_failed_or_empty_membership_check_cannot_reach_stop_or_start(self):
        log = self.reviewed_stops()
        env = self.fail_plan_read()
        for code, output in ((0, "empty"), (2, "partial"), (130, "partial")):
            with self.subTest(code=code):
                self.answers = self.root / f"membership-{code}"
                self.choose_log = self.root / f"choices-{code}"
                result = self.run_menu(["Switch model", "Back"], "--selected-spec", SPEC,
                                       PULSAR_MENU_PARENT="Home › Models", FAIL_READ="checked-membership",
                                       FAIL_OUTPUT=output, FAIL_READ_RC=str(code), **env)
                self.assertEqual(result.returncode, 130 if code == 130 else 4, result.stdout + result.stderr)
                if code == 130:
                    self.assertEqual(len(self.menus()), 1)
                self.assertFalse(self.confirm_log.exists())
                self.assertFalse(log.exists())
                self.assertEqual(self.ran(), [])

    def test_changed_default_order_invalidates_the_decision_before_stop(self):
        log = self.reviewed_stops()
        changed = topology()
        changed["nodes"].reverse()
        for rank, node in enumerate(changed["nodes"]):
            node["rank"] = rank
        self.fixture("after-review", changed)
        result = self.run_menu(["Switch model", "Back"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("Review a new plan", " ".join(result.stdout.split()))
        self.assertFalse(log.exists())
        self.assertEqual(self.ran(), [])

    def test_a_cluster_change_after_the_stop_blocks_start(self):
        log = self.reviewed_stops()
        stop = self.root / "scripts/stop-reviewed.sh"
        stop.write_text(stop.read_text().replace('if sys.argv[1] == "preview":', """import os
assert os.environ["_PULSAR_SERVE_TOPOLOGY"] == "a" * 64
if sys.argv[1] == "apply":
    path = Path(os.environ["CLUSTER_TOPOLOGY_FILE"])
    path.write_text(json.dumps(dict(json.loads(path.read_text()), topology_id="b" * 64)))
else:"""))
        result = self.run_menu(["Switch model", "yes", "Back"], "--selected-spec", SPEC,
                               PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("Review a new plan", " ".join(result.stdout.split()))
        self.assertEqual([json.loads(line)[0] for line in log.read_text().splitlines()], ["preview", "apply"])
        self.assertEqual(self.ran(), [])

    def test_the_plan_does_not_authorize_a_stop_or_start_after_a_declined_stop(self):
        log = self.reviewed_stops()
        result = self.run_menu(["enter", "Switch model", "esc", "Back"], PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [])
        self.assertEqual(json.loads(log.read_text())[-2:], ["blocker", OTHER])
        self.assertIn("Stop cancelled.", result.stdout)
        self.assertNotIn("Still serving", result.stdout)

    def test_new_blocker_after_confirmation_preserves_the_current_service(self):
        log = self.reviewed_stops()
        self.fixture("start-plan", start_blocked("port_in_use", "image_missing"), rc=1, nth=2)
        result = self.run_menu(["Switch model", "yes", "Back"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("Stop and Start did not run", result.stdout)
        self.assertEqual(self.commands().count(f"start {SPEC} --dry-run --json"), 2)
        self.assertEqual(json.loads(log.read_text())[0], "preview")
        self.assertEqual(self.ran(), [])

    def test_an_additional_busy_port_after_confirmation_cancels_the_switch(self):
        from scripts.start_blockers import blocker
        log = self.reviewed_stops()
        document = start_blocked()
        for number, port in enumerate((8000, 29500), 1):
            document["error"]["details"].append(
                blocker("port_in_use", node="spark-1", node_id="n0", detail=f"port {port}"))
            self.fixture("start-plan", document, rc=1, nth=number)
        result = self.run_menu(["Switch model", "yes", "Back"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("port conflict changed", result.stderr)
        self.assertEqual(self.commands().count(f"start {SPEC} --dry-run --json"), 2)
        self.assertEqual(json.loads(log.read_text())[0], "preview")
        self.assertEqual(self.ran(), [])

    def test_partial_before_stop_request_does_not_authorize_any_stop(self):
        log = self.reviewed_stops()
        result = self.run_menu(["Switch model", "yes", "Back"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home",
                               FAIL_READ="before-stop", FAIL_OUTPUT="partial", **self.fail_plan_read())
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertEqual(self.commands().count(f"start {SPEC} --dry-run --json"), 1)
        self.assertEqual(json.loads(log.read_text())[0], "preview")
        self.assertEqual(self.ran(), [])

    def test_interrupted_post_stop_port_check_never_issues_start(self):
        log = self.reviewed_stops()
        self.fixture("start-plan", start_blocked("service_exists"), rc=1)
        result = self.run_menu(["Restart service", "yes"], "--restart", OTHER, PULSAR_MENU_PARENT="Home",
                               FAIL_READ="restart-ports", FAIL_READ_RC="130", **self.fail_plan_read())
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.assertEqual([json.loads(line)[0] for line in log.read_text().splitlines()], ["preview", "apply"])
        self.assertEqual((self.fixtures / "failed-read").read_text().splitlines(), ["scripts.serve_plan restart-ports"])
        self.assertEqual(self.ran(), [])

    def test_restart_checks_the_files_even_when_the_running_service_blocks_the_dry_run(self):
        log = self.reviewed_stops()
        self.fixture("start-plan", start_blocked("service_exists"), rc=1)
        (self.fixtures / "missing").touch()
        result = self.run_menu(["Restart service", "yes", "Back"], "--restart", OTHER, PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.fixtures / "weights").read_text().strip(), OTHER)
        self.assertEqual(json.loads(log.read_text())[0], "preview")
        self.assertIn("Stop and Start did not run", result.stdout)
        self.assertEqual(self.ran(), [])

    def test_interrupted_preparation_check_after_yes_does_not_dispatch_stop(self):
        log = self.reviewed_stops()
        self.fixture("start-plan", rc=130, nth=2)
        result = self.run_menu(["Switch model", "yes"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.assertEqual(json.loads(log.read_text())[0], "preview")
        self.assertEqual(self.ran(), [])

    def test_existing_target_cannot_hide_unchecked_ports_before_a_switch(self):
        log = self.reviewed_stops()
        self.inventory(inventory((SPEC, "stale", ["head", "w1", "w2"]), (OTHER, "running", ["head", "w1", "w2"])))
        self.fixture("start-plan", start_blocked("service_exists", "port_in_use"), rc=1, nth=1)
        self.fixture("start-plan", start_blocked("service_exists", checks=[{"id": "port", "outcome": "not_run"}]),
                     rc=1, nth=2)
        result = self.run_menu(["enter", "Switch model", "yes", "Back"], "--switch-from", OTHER,
                               PULSAR_MENU_PARENT="Home › Running services › org/other")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("could not confirm the ports", result.stderr)
        self.assertEqual((self.fixtures / "check-blocked-ports").read_text().splitlines(), ["1", "1"])
        self.assertEqual(json.loads(log.read_text())[0], "preview")
        self.assertEqual(self.ran(), [])

    def test_switch_applies_the_group_once_and_only_then_starts(self):
        log = self.reviewed_stops()
        self.inventory(inventory((SPEC, "stale", ["head", "w1", "w2"]), (OTHER, "running", ["head", "w1", "w2"])))
        self.fixture("start-plan", start_blocked("service_exists", "port_in_use",
                                                 checks=[{"id": "port", "outcome": "fail"}]), rc=1)
        result = self.run_menu(["enter", "Switch model", "yes", "Back"], "--switch-from", OTHER,
                               PULSAR_MENU_PARENT="Home › Running services › org/other")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        preview, applied = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(preview[:2], ["preview", "--reference"])
        self.assertEqual(preview[-3:], ["switch", SPEC, OTHER])
        self.assertEqual(applied, ["apply", "0" * 64, *preview[1:]])
        self.assertEqual(self.ran(), [f"start {SPEC}"])
        shown = " ".join(result.stdout.rsplit("Same as:", 1)[-1].split())
        self.assertIn(f"./pulsar start {SPEC[:12]}", shown)
        self.assertNotIn("./pulsar stop", shown)

    def test_changed_identity_requires_a_new_plan_and_does_not_offer_restoration(self):
        log = self.reviewed_stops(apply=(3,))
        result = self.run_menu(["Restart service", "yes", "enter"], "--restart", OTHER, PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 0, result.stderr)
        preview, applied = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(preview[-2:], ["restart", OTHER])
        self.assertEqual(applied[2:], preview[1:])
        self.assertEqual(self.ran(), [])
        self.assertEqual(self.menus()[-1][1:], ["Plan again from the state as it is now", "Back"])
        self.assertIn("Start did not run.", result.stdout)
        self.assertNotIn("Still serving", result.stdout)

    def test_a_busy_lifecycle_lock_cannot_report_a_partial_stop_or_continue_to_start(self):
        log = self.reviewed_stops(apply=(75,))
        result = self.run_menu(["Restart service", "yes", "enter"], "--restart", OTHER, PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([json.loads(line)[0] for line in log.read_text().splitlines()], ["preview", "apply"])
        self.assertEqual(self.ran(), [])
        self.assertEqual(self.menus()[-1][1:], ["Plan again from the state as it is now", "Back"])
        self.assertIn("Nothing was stopped.", result.stdout)
        self.assertIn("Stop and Start did not run.", result.stdout)
        self.assertNotIn("Stop did not finish.", result.stdout)

    def test_a_partial_stop_cannot_continue_or_offer_an_automatic_retry(self):
        log = self.reviewed_stops(apply=(1,))
        result = self.run_menu(["enter", "Switch model", "yes", "Back"], PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(log.read_text().splitlines()), 2)
        self.assertEqual(self.ran(), [])
        self.assertEqual(self.menus()[-1][1:], ["Back"])
        self.assertIn("Check Running services", result.stdout)

    def test_interrupting_stop_review_leaves_the_enclosing_plan(self):
        log = self.reviewed_stops()
        result = self.run_menu(["enter", "Switch model", "ctrl-c"], PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(self.ran(), [])
        self.assertEqual(json.loads(log.read_text())[-2:], ["blocker", OTHER])
        self.assertEqual(len(self.menus()), 2)
        self.assertIn("Stop cancelled. No service was stopped. Start did not run.", result.stdout)
        self.assertNotIn("Stop did not finish", result.stdout)

    def test_an_interrupted_stop_preview_reports_no_removal_and_leaves_the_menu(self):
        log = self.reviewed_stops(preview=130)
        result = self.run_menu(["enter", "Switch model"], PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(json.loads(log.read_text())[0], "preview")
        self.assertIn("No service was stopped. Start did not run.", result.stdout)
        self.assertNotIn("Stop did not finish", result.stdout)
        self.assertEqual(self.ran(), [])

    def test_home_after_a_partial_switch_leaves_without_another_stop_or_start(self):
        log = self.reviewed_stops(apply=(1,))
        result = self.run_menu(["enter", "Switch model", "yes", "Home"], "--switch-from", OTHER,
                               PULSAR_MENU_PARENT="Home › Running services › org/other")
        self.assertEqual(result.returncode, 90, result.stdout + result.stderr)
        self.assertEqual([json.loads(line)[0] for line in log.read_text().splitlines()], ["preview", "apply"])
        self.assertEqual(self.ran(), [])
        self.assertIn("Check Running services", result.stdout)

    def test_home_after_interrupted_image_staging_does_not_retry_or_start(self):
        log = self.reviewed_stops()
        self.fixture("image-plan", envelope(image_plan((0, "ok"), (1, "missing"), (2, "ok"))))
        self.fixture("image", rc=130)
        result = self.run_menu(["Switch model", "yes", "Home"], "--selected-spec", SPEC,
                               PULSAR_MENU_PARENT="Home › Models › Browse catalog › org/model")
        self.assertEqual(result.returncode, 90, result.stdout + result.stderr)
        self.assertFalse(log.exists())
        self.assertEqual(self.ran(), [f"image stage {SPEC} --yes"])

    def test_status_after_an_interrupted_switch_uses_the_reviewed_cluster_and_spec(self):
        self.reviewed_stops()
        self.fixture("start", rc=130)
        self.recovery_inventory(2)
        result = self.run_menu(["Switch model", "yes", "Check the service now (read-only)"],
                               "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertEqual(self.ran(), [f"start {SPEC}", f"status {SPEC}"])
        self.assertEqual((self.fixtures / "status.topology").read_text().strip(), TOPOLOGY_ID)

    def test_status_after_an_interrupted_switch_refuses_a_new_cluster(self):
        self.reviewed_stops()
        self.fixture("start", rc=130)
        self.recovery_inventory(2)
        self.fixture("before-status", dict(topology(), topology_id="e" * 64))
        result = self.run_menu(["Switch model", "yes", "Check the service now (read-only)", "Continue"],
                               "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("Review a new plan", result.stderr)
        self.assertEqual(self.ran(), [f"start {SPEC}"])

    def test_an_interrupted_stop_after_dispatch_requires_inspection(self):
        log = self.reviewed_stops(apply=(130,))
        result = self.run_menu(["enter", "Switch model", "yes"], PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual([json.loads(line)[0] for line in log.read_text().splitlines()], ["preview", "apply"])
        self.assertIn("Stop did not finish. Check Running services before retrying. Start did not run.", result.stdout)
        self.assertNotIn("No service was stopped", result.stdout)
        self.assertEqual(self.ran(), [])

    def test_the_plan_starts_on_cancel_and_go_ahead_stops_then_starts(self):
        result = self.run_menu(["0", "Go ahead", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = self.menus()[1]
        self.assertEqual(plan, ["Serve a model", "Cancel", "Go ahead", "Details"])
        self.assertIn("Serve a model\t0", self.default_log.read_text().splitlines())
        # One inventory serves the list, the plan and Stop's own check.
        self.assertEqual(self.commands(), ["inventory --json", f"model prepare {SPEC} --plan --json",
                                           f"image stage {SPEC} --plan --json",
                                           f"start {SPEC} --dry-run --json",
                                           f"stop {OTHER}", f"start {SPEC}"])
        text = " ".join(result.stdout.split())
        self.assertIn("1. Stop org/other on spark-1, spark-2 and spark-3.", text)
        self.assertIn("org/other keeps serving until step 1. If step 2 fails, nothing is serving", text)
        self.assertIn("✓ Serving: org/model started on spark-1, spark-2 and spark-3.", text)
        self.assertIn("Same as: ./pulsar stop cdcdcdcdcdcd ./pulsar start abababababab", text)
        self.assert_plain_choices()
        self.assert_no_unapproved_authority()

    def test_ordinary_one_node_serve_can_offer_an_explicit_stop_on_a_full_machine(self):
        self.assert_full_node_plan()

    def test_one_node_switch_can_plan_a_stop_on_a_full_machine(self):
        self.assert_full_node_plan("--switch-from", OTHER)

    def assert_full_node_plan(self, *options):
        self.entries(checked(geometry={"nodes": 1, "tp": 1, "pp": 1}, home={**HOME, "node_id": "n0"},
                             local_state="ready"),
                     checked(spec_id=OTHER, model_id="org/other", home=HOME, local_state="ready"))
        for node in ("n0", "n1", "n2"):
            (self.fixtures / f"low-memory-{node}").touch()
        self.fixture("prepare-plan", envelope(prepare_plan(("n0", "reuse"))))
        self.fixture("image-plan", envelope(image_plan((0, "ok"))))
        self.fixture("start-plan", start_blocked("memory_insufficient"), rc=1)
        result = self.run_menu(["0", "0", "Go ahead", "Back"], *options)
        self.assertEqual(result.returncode, 0, result.stderr)
        # Serve and Switch ask the same machine question: every machine is full, so each is a Stop first.
        self.assertIn("stop required", " ".join(self.menus()[1]))
        self.assertEqual(self.ran(), [f"stop {OTHER}", f"start {SPEC} --node spark-1"])

    def machine_menus(self):
        return [" ".join(menu) for menu in self.menus() if menu[0].startswith("Which machine should serve")]

    def test_switch_and_its_change_never_offer_a_full_machine_no_stop_can_free(self):
        # spark-3 lacks the memory and runs nothing the plan could stop. Switch's own Stop
        # elsewhere must not stand in for it: neither machine question offers it.
        self.entries(checked(geometry={"nodes": 1, "tp": 1, "pp": 1}, home={**HOME, "node_id": "n0"},
                             local_state="ready"),
                     checked(spec_id=OTHER, model_id="org/other", home=HOME, local_state="ready"))
        self.inventory(inventory((OTHER, "running", ["head", "w1"])))
        (self.fixtures / "low-memory-n2").touch()
        self.fixture("prepare-plan", envelope(prepare_plan(("n0", "reuse"))))
        self.fixture("image-plan", envelope(image_plan((0, "ok"))))
        self.fixture("start-plan", envelope({"checks": []}))
        result = self.run_menu(["0", "0", "Change…", "Serve it on another machine…", "Back", "Cancel", "Back"],
                               "--switch-from", OTHER)
        self.assertEqual(result.returncode, 0, result.stderr)
        machines = self.machine_menus()
        self.assertEqual(len(machines), 2, self.menus())
        for menu in machines:
            self.assertIn("spark-1 · 100 GiB available · Docker OK · occupied", menu)
            self.assertIn("spark-2 · 100 GiB available", menu)
            self.assertNotIn("spark-3", menu)
        self.assertEqual(self.ran(), [])

    def test_switch_does_not_waive_a_memory_refusal_with_a_stop_on_another_machine(self):
        # org/other runs on spark-3 only. Stopping it frees nothing on spark-1, so Start's
        # memory refusal there must stay in the plan.
        self.entries(checked(geometry={"nodes": 1, "tp": 1, "pp": 1}, home={**HOME, "node_id": "n0"},
                             local_state="ready"),
                     checked(spec_id=OTHER, model_id="org/other", home=HOME, local_state="ready"))
        self.inventory(inventory((OTHER, "running", ["w2"])))
        self.fixture("prepare-plan", envelope(prepare_plan(("n0", "reuse"))))
        self.fixture("image-plan", envelope(image_plan((0, "ok"))))
        self.fixture("start-plan", start_blocked("memory_insufficient"), rc=1)
        result = self.run_menu(["0", "0", "Cancel", "Back"], "--switch-from", OTHER)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("memory_insufficient found", " ".join(result.stdout.split()))
        self.assertNotIn("Go ahead", sum(self.menus(), []))
        self.assertEqual(self.ran(), [])

    def test_switch_does_not_waive_a_port_refusal_with_a_stop_on_another_machine(self):
        # org/other runs on spark-3 only. Stopping it frees no port on spark-1, so Start's
        # port refusal there must stay in the plan.
        self.entries(checked(geometry={"nodes": 1, "tp": 1, "pp": 1}, home={**HOME, "node_id": "n0"},
                             local_state="ready"),
                     checked(spec_id=OTHER, model_id="org/other", home=HOME, local_state="ready"))
        self.inventory(inventory((OTHER, "running", ["w2"])))
        self.fixture("prepare-plan", envelope(prepare_plan(("n0", "reuse"))))
        self.fixture("image-plan", envelope(image_plan((0, "ok"))))
        self.fixture("start-plan", start_blocked("port_in_use"), rc=1)
        result = self.run_menu(["0", "0", "Cancel", "Back"], "--switch-from", OTHER)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("port_in_use found", " ".join(result.stdout.split()))
        self.assertNotIn("Go ahead", sum(self.menus(), []))
        self.assertEqual(self.ran(), [])

    def test_switch_replaces_the_service_in_place_while_another_machine_passes(self):
        # spark-1 is full only because of org/other, which Switch stops anyway: it stays on
        # offer beside the idle machines, and the new model replaces the old one there.
        self.entries(checked(geometry={"nodes": 1, "tp": 1, "pp": 1}, home={**HOME, "node_id": "n0"},
                             local_state="ready"),
                     checked(spec_id=OTHER, model_id="org/other", home=HOME, local_state="ready"))
        self.inventory(inventory((OTHER, "running", ["head"])))
        (self.fixtures / "low-memory-n0").touch()
        self.fixture("prepare-plan", envelope(prepare_plan(("n0", "reuse"))))
        self.fixture("image-plan", envelope(image_plan((0, "ok"))))
        self.fixture("start-plan", start_blocked("memory_insufficient"), rc=1)
        result = self.run_menu(["0", "0", "Go ahead", "Back"], "--switch-from", OTHER)
        self.assertEqual(result.returncode, 0, result.stderr)
        machines = self.machine_menus()
        self.assertEqual(len(machines), 1, self.menus())
        self.assertIn("spark-1 · 12 GiB available · Docker OK · occupied · stop required", machines[0])
        self.assertIn("spark-2 · 100 GiB available · Docker OK · idle · recommended", machines[0])
        self.assertIn("spark-3 · 100 GiB available", machines[0])
        self.assertIn("Which machine should serve org/model?\t1", self.default_log.read_text().splitlines())
        self.assertIn("Stop org/other on spark-1; you are switching from it.", " ".join(result.stdout.split()))
        self.assertEqual(self.ran(), [f"stop {OTHER}", f"start {SPEC} --node spark-1"])

    def test_cancel_changes_nothing(self):
        result = self.run_menu(["0", "Cancel", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [])

    def test_a_failed_start_after_the_stop_says_nothing_serves_and_offers_the_old_service(self):
        self.fixture("start", rc=1, nth=1)
        result = self.run_menu(["0", "Go ahead", "Start org/other again", "Continue"])
        self.assertEqual(result.returncode, 0, result.stderr)
        text = " ".join(result.stdout.split())
        self.assertIn("✗ Step 2 did not finish: Start the service and wait until it answers.", text)
        self.assertIn("Nothing is serving now: org/other was stopped before Start.", text)
        # The failed Start ran too, so it is named with the Stop.
        self.assertIn("Same as: ./pulsar stop cdcdcdcdcdcd ./pulsar start abababababab", text)
        self.assertEqual(self.menus()[2], ["Serve a model", "Start org/other again", "Back"])
        self.assertEqual(self.ran(), [f"stop {OTHER}", f"start {SPEC}", f"start {OTHER}"])
        # One "again", after the model it starts.
        self.assertIn("→ Starting org/other again.", text)
        self.assertNotIn("again again", text)

    def test_change_offers_a_pull_where_a_copy_from_this_machine_is_possible_too(self):
        self.fixture("image-plan", envelope(image_plan((0, "ok"), (1, "missing"), (2, "ok"))))
        # The plan is made three times (Change…, then Back); the image step's own preview at its turn
        # asks with --pull, as the changed plan says.
        self.fixture("image-plan", envelope(image_plan((0, "ok"), (1, "missing"), (2, "ok"),
                                                       mode="pull-exact-digest")), nth=4)
        result = self.run_menu(["0", "Change…", "Pull the serving image from its registry instead", "Change…",
                                "Back", "Go ahead", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[1], ["Serve a model", "Cancel", "Go ahead", "Get it ready, but do not start",
                                           "Change…", "Details"])
        self.assertEqual(self.menus()[2], ["Change the plan", "Pull the serving image from its registry instead",
                                           "Back"])
        # Once changed, the way back is offered.
        self.assertEqual(self.menus()[4], ["Change the plan", "Copy the serving image from this machine instead",
                                           "Back"])
        text = " ".join(result.stdout.split())
        self.assertIn("1. Copy the serving image from this machine to spark-2 (exact digest).", text)
        self.assertIn("1. Pull the serving image on spark-2 (exact digest, from its registry).", text)
        self.assertEqual(self.ran(), [f"image stage {SPEC} --pull --yes", f"stop {OTHER}", f"start {SPEC}"])
        self.assert_plain_choices()
        self.assert_no_unapproved_authority()

    def test_declining_the_image_after_plan_approval_prevents_the_stop_and_start(self):
        log = self.reviewed_stops()
        self.fixture("image-plan", envelope(image_plan((0, "ok"), (1, "missing"), (2, "ok"))))
        result = self.run_menu(["Switch model", "no", "Back"], "--selected-spec", SPEC,
                               PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("Copy from this machine to spark-2?", self.confirm_log.read_text())
        self.assertIn(IMAGE, self.confirm_log.read_text())
        self.assertIn("image staging cancelled", result.stdout)
        self.assertFalse(log.exists())
        self.assertEqual(self.ran(), [])

    def test_failed_image_review_discards_partial_output_and_preserves_interruption(self):
        log = self.reviewed_stops()
        self.fixture("image-plan", envelope(image_plan((0, "ok"), (1, "missing"), (2, "ok"))))
        env = self.fail_plan_read()
        for code in (2, 130):
            with self.subTest(code=code):
                self.answers = self.root / f"image-review-{code}"
                self.choose_log = self.root / f"choices-{code}"
                result = self.run_menu(["Switch model", "Back"], "--selected-spec", SPEC,
                                       PULSAR_MENU_PARENT="Home › Models", FAIL_READ="stage-review",
                                       FAIL_OUTPUT="partial", FAIL_READ_RC=str(code), **env)
                self.assertEqual(result.returncode, 130 if code == 130 else 4, result.stdout + result.stderr)
                if code == 130:
                    self.assertEqual(len(self.menus()), 1)
                self.assertFalse(self.confirm_log.exists())
                self.assertFalse(log.exists())
                self.assertEqual(self.ran(), [])

    def test_interrupting_image_confirmation_leaves_the_plan_without_a_transfer(self):
        log = self.reviewed_stops()
        self.fixture("image-plan", envelope(image_plan((0, "ok"), (1, "missing"), (2, "ok"))))
        result = self.run_menu(["Switch model", "ctrl-c"], "--selected-spec", SPEC,
                               PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.assertFalse(log.exists())
        self.assertEqual(self.ran(), [])

    def test_interrupted_image_staging_leaves_back_selected_and_does_not_stop_or_start(self):
        log = self.reviewed_stops()
        self.fixture("image-plan", envelope(image_plan((0, "ok"), (1, "missing"), (2, "ok"))))
        self.fixture("image", rc=130)
        result = self.run_menu(["Switch model", "yes", "enter"], "--selected-spec", SPEC,
                               PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn("outcome is not confirmed", " ".join(result.stdout.split()))
        self.assertEqual(self.menus()[-1][1:], ["Check serving image", "Back"])
        self.assertEqual(self.default_log.read_text().splitlines()[-1], "Serve model\t1")
        self.assertFalse(log.exists())
        self.assertEqual(self.ran(), [f"image stage {SPEC} --yes"])

    def test_back_after_interruption_does_not_probe_a_changed_cluster(self):
        log = self.reviewed_stops()
        self.fixture("image-plan", envelope(image_plan((0, "ok"), (1, "missing"), (2, "ok"))))
        self.fixture("image", rc=130)
        self.fixture("before-back", dict(topology(), topology_id="e" * 64))
        result = self.run_menu(["enter", "Switch model", "yes", "Back", "Continue"], PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Review a new plan", result.stderr)
        self.assertEqual(self.menus()[-1][0], "Cluster changed")
        self.assertEqual(self.commands().count("inventory --json"), 1)
        self.assertEqual(self.ran(), [f"image stage {SPEC} --yes"])
        self.assertFalse(log.exists())

    def test_esc_after_interrupted_staging_without_a_machine_question_returns_to_recipes(self):
        log = self.reviewed_stops()
        self.fixture("image-plan", envelope(image_plan((0, "ok"), (1, "missing"), (2, "ok"))))
        self.fixture("image", rc=130)
        result = self.run_menu(["enter", "Switch model", "yes", "esc", "Back"], PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.menus()[-2][1:], ["Check serving image", "Back"])
        self.assertEqual(self.menus()[-1], self.menus()[0])
        self.assertFalse(log.exists())
        self.assertEqual(self.ran(), [f"image stage {SPEC} --yes"])

    def test_image_step_cannot_change_recipe_digest_source_rank_order_or_status(self):
        log = self.reviewed_stops()
        before = image_plan((0, "ok"), (1, "missing"), (2, "ok"))
        self.fixture("image-plan", envelope(before))
        for index, after in enumerate((dict(before, model=OTHER), dict(before, image=IMAGE[:-1] + "e"),
                                       dict(before, mode="pull-exact-digest"),
                                       image_plan((2, "ok"), (1, "missing"), (0, "ok")),
                                       image_plan((0, "docker-error"), (1, "ok"), (2, "ok")))):
            with self.subTest(after=after):
                self.answers = self.root / f"image-answers-{index}"
                self.fixture("image-plan", envelope(after), nth=2 * (index + 1))
                result = self.run_menu(["Switch model", "Back"], "--selected-spec", SPEC,
                                       PULSAR_MENU_PARENT="Home › Models")
                self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
                self.assertIn("Step 1 did not run", result.stdout)
                self.assertFalse(self.confirm_log.exists())
                self.assertFalse(log.exists())
                self.assertEqual(self.ran(), [])

    def test_an_unknown_rank_cannot_look_like_a_ready_image(self):
        self.fixture("image-plan", envelope(image_plan((0, "ok"), (1, "docker-error"), (2, "ok"))))
        result = self.run_menu(["enter"], "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("could not be verified", " ".join(result.stdout.split()))
        self.assertNotIn("Switch model", self.menus()[0])
        self.assertEqual(self.ran(), [])

    def test_lost_copy_source_requires_a_deliberate_change_to_pull(self):
        present = envelope(image_plan((0, "ok"), (1, "missing"), (2, "ok")))
        missing = envelope(image_plan((0, "missing"), (1, "missing"), (2, "ok")))
        self.fixture("image-plan", present)
        self.fixture("image-plan", missing, nth=3)
        self.fixture("image-plan", missing, nth=4)
        pull = "Pull the serving image from its registry instead"
        copy = "Copy the serving image from this machine instead"
        result = self.run_menu(["Change plan…", pull, "Change plan…", copy, "Change plan…", pull, "Cancel"],
                               "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("selected image copy is unavailable", " ".join(result.stdout.split()))
        blocked, change, reviewed = self.menus()[-3:]
        self.assertNotIn("Switch model", blocked)
        self.assertNotIn("Prepare without starting", blocked)
        self.assertIn("Change plan…", blocked)
        self.assertIn(pull, change)
        self.assertNotIn(copy, change)
        self.assertIn("Switch model", reviewed)
        self.assertNotIn("Change plan…", reviewed)
        self.assertFalse(self.confirm_log.exists())
        self.assertEqual(self.ran(), [])

    def test_no_copy_is_offered_where_this_machines_image_was_not_observed(self):
        self.fixture("image-plan", envelope(image_plan((0, "missing"), (1, "ok"), (2, "ok"))))
        result = self.run_menu(["0", "Cancel", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("Change…", self.menus()[1])

    def blockers(self, *codes, nth=1):
        (self.fixtures / f"start.{nth}.blockers").write_text("".join(
            json.dumps({"blocker": code, "stage": "check", "message": f"{code} found",
                        "detail": "spark-2 has 9 GiB free; 12 GiB recommended" if code == "memory_warning" else None})
            + "\n" for code in codes))

    def recovery_inventory(self, nth, *, missing=False):
        doc = dict(inventory(unobserved=["w2"] if missing else []), topology_id=TOPOLOGY_ID)
        for index, node in enumerate(doc["nodes"].values()):
            node.update(topology_index=index, containers=[])
        self.fixture("inventory", doc, nth=nth)

    def test_home_refreshes_both_services_and_never_guesses_that_the_previous_one_can_restart(self):
        self.reviewed_stops()
        self.fixture("start", rc=1)
        self.recovery_inventory(2)
        result = self.run_menu(["Switch model", "yes", "enter"], "--selected-spec", SPEC,
                               PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertEqual(self.commands().count("inventory --json"), 2)
        self.assertIn("Requested · org/model", result.stdout)
        self.assertIn("Previous · org/other", result.stdout)
        self.assertNotIn("Nothing is serving", result.stdout)
        self.assertEqual(self.menus()[-1][1:], ["Diagnose startup problems…", "Back"])
        self.assertEqual(self.ran(), [f"start {SPEC}"])

    def test_diagnosis_after_failed_start_uses_its_recorded_checks_without_retrying(self):
        shutil.copy2(ROOT / "scripts/why-not-start.sh", self.root / "scripts")
        self.reviewed_stops()
        self.fixture("start", rc=1)
        self.blockers("memory_warning")
        (self.fixtures / "start.checks").write_text(
            json.dumps({"expected": ["recipe", "memory", "plan"]}) + "\n" +
            json.dumps({"id": "recipe", "outcome": "pass"}) + "\n" +
            json.dumps({"id": "memory", "outcome": "fail", "message": "below headroom"}) + "\n")
        self.recovery_inventory(2)
        result = self.run_menu(["Switch model", "yes", "Diagnose startup problems…", "enter"],
                               "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stderr)
        text = " ".join(result.stdout.split())
        self.assertIn("Recorded during the last Start attempt.", text)
        self.assertIn("✗ free memory: below headroom", text)
        self.assertIn("launch plan: not run", text)
        self.assertIn("Machines spark-1 → spark-2 → spark-3", text)
        self.assertEqual(self.menus()[-1], ["Diagnose startup problems", "Running services…", "Check again", "Back"])
        # Preview and pre-stop check both precede the attempt. Diagnosis adds no command.
        dry_run = f"start {SPEC} --dry-run --json"
        self.assertEqual(self.commands()[-4:], [dry_run, dry_run, f"start {SPEC}", "inventory --json"])
        self.assertEqual(self.commands().count("inventory --json"), 2)
        self.assertEqual(self.ran(), [f"start {SPEC}"])

    def test_failed_start_diagnosis_never_uses_the_earlier_dry_run_when_records_are_missing(self):
        shutil.copy2(ROOT / "scripts/why-not-start.sh", self.root / "scripts")
        self.reviewed_stops()
        self.fixture("start", rc=1)
        self.recovery_inventory(2, missing=True)
        result = self.run_menu(["Switch model", "yes", "Diagnose startup problems…", "enter"],
                               "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertIn("recorded no specific blocker", " ".join(result.stdout.split()))
        self.assertEqual(self.menus()[-1], ["Diagnose startup problems", "Repeat startup checks with full diagnostics",
                                            "Run diagnostics", "Check again", "Back"])
        # Preview and pre-stop check both precede the attempt. Diagnosis adds no command.
        dry_run = f"start {SPEC} --dry-run --json"
        self.assertEqual(self.commands()[-4:], [dry_run, dry_run, f"start {SPEC}", "inventory --json"])
        self.assertEqual(self.ran(), [f"start {SPEC}"])

    def test_home_incomplete_inventory_after_a_switch_withholds_all_retries(self):
        self.reviewed_stops()
        self.fixture("start", rc=1)
        self.blockers("memory_warning")
        self.recovery_inventory(2, missing=True)
        result = self.run_menu(["Switch model", "yes", "enter"], "--selected-spec", SPEC,
                               PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count("current state unknown"), 2)
        self.assertNotIn("Nothing is serving", result.stdout)
        self.assertEqual(self.menus()[-1][1:], ["Diagnose startup problems…", "Back"])
        self.assertEqual(self.ran(), [f"start {SPEC}"])

    def test_a_failed_inventory_cannot_offer_recovery_even_if_it_printed_a_complete_document(self):
        self.reviewed_stops()
        self.fixture("start", rc=1)
        self.blockers("memory_warning")
        self.recovery_inventory(2)
        self.fixture("inventory", rc=1, nth=2)
        result = self.run_menu(["Switch model", "yes", "enter"], "--selected-spec", SPEC,
                               PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertEqual(result.stdout.count("current state unknown"), 2)
        self.assertEqual(self.menus()[-1][1:], ["Diagnose startup problems…", "Back"])
        self.assertEqual(self.ran(), [f"start {SPEC}"])

    def test_one_explicit_memory_retry_requires_another_complete_check(self):
        self.reviewed_stops()
        self.fixture("start", rc=1, nth=1)
        self.blockers("memory_warning")
        self.recovery_inventory(2)
        self.recovery_inventory(3)
        label = "Start org/model with less free memory than recommended"
        self.fixture("launch", {"selected_spec_id": SPEC, "plan_id": "d" * 64})
        result = self.run_menu(["Switch model", "yes", label, "Back"], "--selected-spec", SPEC,
                               PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertEqual(self.commands().count("inventory --json"), 3)
        self.assertEqual(self.ran(), [f"start {SPEC}", f"start {SPEC} --accept-memory-warn"])
        self.assertEqual(self.menus()[-1], ["Started", "How to connect", "View logs", "Open running service…", "Back"])

    def test_incomplete_inventory_while_the_override_is_visible_refuses_the_retry(self):
        self.inventory(NOTHING_RUNNING)
        self.fixture("start-plan", envelope({"checks": []}), rc=0)
        self.fixture("start", rc=1, nth=1)
        self.blockers("memory_warning")
        self.recovery_inventory(2)
        self.recovery_inventory(3, missing=True)
        label = "Start org/model with less free memory than recommended"
        result = self.run_menu(["Start model", label, "Continue"], "--selected-spec", SPEC,
                               PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertEqual(self.commands().count("inventory --json"), 3)
        self.assertIn("Review the service again", self.menus()[-1])
        self.assertEqual(self.ran(), [f"start {SPEC}"])

    def test_a_start_refused_only_for_a_memory_warning_offers_starting_anyway_by_name(self):
        self.fixture("start", rc=1, nth=1)
        self.blockers("memory_warning")
        result = self.run_menu(["0", "Go ahead", "Start org/model with less free memory than recommended",
                                "Continue"])
        self.assertEqual(result.returncode, 0, result.stderr)
        text = " ".join(result.stdout.split())
        self.assertIn("Start refused only because free memory is below the recommended headroom: spark-2 has "
                      "9 GiB free; 12 GiB recommended.", text)
        self.assertEqual(self.menus()[2], ["Serve a model", "Start org/other again",
                                           "Start org/model with less free memory than recommended", "Back"])
        # The acknowledgement runs only after that choice, never as part of the approved plan.
        self.assertEqual(self.ran(), [f"stop {OTHER}", f"start {SPEC}", f"start {SPEC} --accept-memory-warn"])
        self.assertIn("Same as: ./pulsar start abababababab --accept-memory-warn", text)
        self.assert_plain_choices()

    def test_recovery_choices_from_a_failed_reader_cannot_run_a_second_start(self):
        self.fixture("start", rc=1, nth=1)
        self.blockers("memory_warning")
        result = self.run_menu(["0", "Go ahead", "Start org/other again", "Continue"],
                               FAIL_READ="recovery", FAIL_OUTPUT="partial", **self.fail_plan_read())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Recovery choices unavailable", result.stderr)
        self.assertEqual(self.ran(), [f"stop {OTHER}", f"start {SPEC}"])

    def test_esc_from_recovery_does_not_restart_or_override(self):
        self.fixture("start", rc=1, nth=1)
        self.blockers("memory_warning")
        result = self.run_menu(["0", "Go ahead", "esc"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [f"stop {OTHER}", f"start {SPEC}"])
        self.assertEqual(self.default_log.read_text().splitlines()[-1], "Serve a model\t2")

    def test_interrupted_recovery_exits_without_a_retry(self):
        self.fixture("start", rc=1, nth=1)
        self.blockers("memory_warning")
        result = self.run_menu(["0", "Go ahead", "ctrl-c"])
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(self.ran(), [f"stop {OTHER}", f"start {SPEC}"])

    def test_enter_does_not_restart_a_previous_service_after_an_ordinary_failure(self):
        self.fixture("start", rc=1, nth=1)
        result = self.run_menu(["0", "Go ahead", "enter"], PULSAR_CHOOSE_DEFAULT="0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[-1], ["Serve a model", "Start org/other again", "Back"])
        self.assertEqual(self.ran(), [f"stop {OTHER}", f"start {SPEC}"])

    def test_starting_anyway_is_offered_for_no_other_blocker(self):
        for codes, rc in ((("memory_warning", "port_in_use"), 1), (("memory_insufficient",), 1),
                          (("memory_warning",), 130), (("memory_warning",), 3)):
            with self.subTest(codes=codes, rc=rc):
                for path in {*self.fixtures.glob("*.count"), *self.fixtures.glob("start.*")}:
                    path.unlink()
                for path in (self.log, self.choose_log, self.answers.with_suffix(".n")):
                    path.unlink(missing_ok=True)
                self.inventory(OTHER_RUNNING)
                self.fixture("start", rc=rc, nth=1)
                self.blockers(*codes)
                result = self.run_menu(["0", "Go ahead", "Back"])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("less free memory", " ".join(" ".join(menu) for menu in self.menus()))
                self.assertFalse(any("--accept-memory-warn" in line for line in self.commands()))

    def test_a_service_that_appears_before_its_stop_stops_the_run(self):
        # This recipe's exited containers and org/other are in the way; after the
        # first Stop the next one takes a new inventory, which sees a third service.
        third = "ef" * 32
        self.inventory(inventory((SPEC, "stale", ["head", "w1", "w2"]), (OTHER, "running", ["head", "w1", "w2"])))
        self.fixture("inventory", inventory((OTHER, "running", ["head", "w1", "w2"]), (third, "running", ["w2"])),
                     nth=2)
        (self.fixtures / "stop.inventory").unlink()
        self.fixture("start-plan", start_blocked("service_exists", "port_in_use"), rc=1)
        result = self.run_menu(["0", "Go ahead", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [f"stop {SPEC}"])
        self.assertEqual(self.commands().count("inventory --json"), 2)
        text = " ".join(result.stdout.split())
        self.assertIn("✗ Step 2 did not run: served name not recorded now runs on a serving machine too, and the plan "
                      "did not say to stop it.", text)
        self.assertIn("Still serving: org/other.", text)


class PreviewsThatReadStdin(Harness):
    """A preview that reads its standard input (ssh to a remote node does) must not take the
    list of previews still to run: Prepare's, the image's and Start's previews all run, in order."""

    def setUp(self):
        super().setUp()
        self.entries(checked(home=HOME, local_state="missing"),
                     checked(spec_id=OTHER, model_id="org/other", home=HOME, local_state="ready"))
        self.fixture("prepare-plan", envelope(prepare_plan(("n0", "home-view"), ("n1", "copy"), ("n2", "copy"))))
        self.fixture("image-plan", envelope(image_plan((0, "ok"), (1, "ok"), (2, "ok"))))
        self.fixture("start-plan", start_blocked("model_files_not_ready"), rc=1)

    def test_every_preview_runs_when_one_reads_stdin(self):
        for key in ("prepare-plan", "image-plan"):
            with self.subTest(reads=key):
                for path in self.fixtures.glob("*.count"):
                    path.unlink()
                for path in self.fixtures.glob("*.reads-stdin"):
                    path.unlink()
                self.log.unlink(missing_ok=True)
                self.answers.with_suffix(".n").unlink(missing_ok=True)
                (self.fixtures / f"{key}.reads-stdin").touch()
                result = self.run_menu(["0", "Cancel", "Back"])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.commands(), ["inventory --json", f"model prepare {SPEC} --plan --json",
                                                   f"image stage {SPEC} --plan --json",
                                                   f"start {SPEC} --dry-run --json"])
                # Start refused only because Prepare has not run: the plan's own step covers it.
                self.assertNotIn("Start's checks were not run yet", result.stdout)
                self.assertNotIn("Blocked", result.stdout)


class NeedsEverything(Harness):
    """No home, no archive: download, copy, image, Stop, Start."""

    def setUp(self):
        super().setUp()
        self.entries(row(snapshot_manifest_id="e" * 64),
                     checked(spec_id=OTHER, model_id="org/other", home=HOME, local_state="ready"))
        self.fixture("files", {"schema_version": 1, "ok": True, "result": {
            "schema_version": 1, "kind": "pulsar-model-file-inventory", "observed_at": utc(NOW), "nodes": [],
            "snapshots": [], "issues": []}})
        self.fixture("image-plan", envelope(image_plan((0, "missing"), (1, "ok"), (2, "missing"))))
        # Its own check at its turn asks with --pull, as the plan says.
        self.fixture("image-plan", envelope(image_plan((0, "missing"), (1, "ok"), (2, "missing"),
                                                       mode="pull-exact-digest")), nth=2)
        self.fixture("start-plan", start_blocked("model_files_not_ready", "image_missing", "port_in_use"), rc=1)
        source = {"schema_version": 1, "kind": "pulsar-download-source", "model_id": "org/model",
                  "snapshot_revision": row()["snapshot_revision"],
                  "files": [{"path": "weights", "size": 8, "sha256": "e" * 64}]}
        self.fixture("acquire-plan", envelope({"kind": "pulsar-acquisition-plan", "selected_node": "n0",
                                               "model_id": "org/model", "snapshot_revision": row()["snapshot_revision"],
                                               "action": "download", "source": source}))
        self.fixture("prepare-plan", envelope(prepare_plan(("n0", "home-view"), ("n1", "copy"), ("n2", "copy"))))
        (self.fixtures / "stop.inventory").write_text(json.dumps(NOTHING_RUNNING))

    def test_failed_discovery_does_not_claim_reusable_files_or_verified_prerequisites(self):
        from tests.test_catalog_menu import scan, scan_location

        self.fixture("files", scan(scan_location("n1")), rc=2)
        probe = self.root / "scripts/node-prerequisites.sh"
        probe.write_text(probe.read_text() + "\nexit 2\n")
        result = self.run_menu(["Cancel"], "--ready", "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home")
        self.assertEqual(result.returncode, 0, result.stderr)
        text = " ".join(result.stdout.split())
        self.assertNotIn("Check and record", text)
        self.assertIn("could not check for reusable originals", text)
        self.assertIn("Download the model files from Hugging Face", text)
        self.assertIn("hf on spark-1 was not checked", text)
        self.assertEqual(self.ran(), [])

    def test_each_step_checks_first_then_runs_in_order(self):
        result = self.run_menu(["0", "Go ahead", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[1], ["Serve a model", "Cancel", "Go ahead", "Get it ready, but do not start",
                                           "Change…", "Details"])
        # hf is checked on the download node before the plan is shown; no download preview runs up front.
        self.assertEqual(self.commands()[:5], ["inventory --json", "model files --json", "prerequisites n0",
                                               f"image stage {SPEC} --plan --json",
                                               f"start {SPEC} --dry-run --json"])
        self.assertEqual(self.commands()[5:], [
            f"model acquire {SPEC} --node spark-1 --plan --json",
            f"model acquire {SPEC} --node spark-1 --yes",
            f"model prepare {SPEC} --plan --json", f"model prepare {SPEC} --yes",
            f"image stage {SPEC} --pull --plan --json", f"image stage {SPEC} --pull --yes",
            f"stop {OTHER}", f"start {SPEC}"])
        text = " ".join(result.stdout.split())
        self.assertIn("3. Pull the serving image on spark-1 and spark-3 (exact digest, from its registry).", text)
        self.assertIn("Steps 1, 2 and 5 are estimates until they run", text)
        self.assert_plain_choices()
        self.assert_no_unapproved_authority()

    def test_a_plan_that_does_not_fit_the_rows_opens_in_the_pager(self):
        pages = self.root / "pages.log"
        for rows, paged in (("60", False), ("24", True)):
            with self.subTest(rows=rows):
                pages.unlink(missing_ok=True)
                self.log.unlink(missing_ok=True)
                for count in self.fixtures.glob("*.count"):
                    count.unlink()
                self.answers.with_suffix(".n").unlink(missing_ok=True)
                self.choose_log.unlink(missing_ok=True)
                result = self.run_menu(["0", "Cancel", "Back"], ROWS=rows, PAGE_LOG=str(pages))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(pages.exists(), paged)
                # Either way the plan is shown once, before its choices.
                self.assertEqual(result.stdout.count("Pulsar will:"), 1)

    def test_every_choice_in_change_details_and_the_outcomes_uses_plain_words(self):
        result = self.run_menu(["0", "Change…", "Back", "Details", "Recipe details", "Published results", "Back",
                                "Go ahead", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[2], ["Change the plan", "Original file location…", "Back"])
        self.assertEqual(self.menus()[4], ["Details", "Recipe details", "Published results",
                                           "Compare with another recipe", "Back"])
        self.assert_plain_choices()
        self.fixture("acquire", rc=130)
        self.answers.with_suffix(".n").unlink()
        self.choose_log.unlink()
        self.run_menu(["0", "Go ahead", "Back"])
        self.assert_plain_choices()

    def test_back_from_details_shows_the_same_plan_without_running_its_previews_again(self):
        result = self.run_menu(["0", "Details", "Back", "Cancel", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        # One inventory and one round of previews; Details changes nothing.
        self.assertEqual(self.commands(), ["inventory --json", "model files --json", "prerequisites n0",
                                           f"image stage {SPEC} --plan --json", f"start {SPEC} --dry-run --json"])
        # The plan is shown again above its choices, as it was.
        self.assertEqual(result.stdout.count("Pulsar will:"), 2)
        self.assertEqual(self.menus()[1], self.menus()[3])
        # Change… still plans again.
        self.log.unlink()
        self.answers.with_suffix(".n").unlink()
        self.run_menu(["0", "Change…", "Back", "Cancel", "Back"])
        self.assertEqual(self.commands().count(f"start {SPEC} --dry-run --json"), 2)

    def test_details_compares_with_another_recipe_from_the_lists_cards(self):
        result = self.run_menu(["0", "Details", "Compare with another recipe", "0", "Back", "Cancel", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        compare = self.menus()[3]
        # The other recipe only, as the list shows it: no spec ID in a choice.
        self.assertEqual(compare[0], "Compare with another recipe")
        self.assertIn("org/other", compare[1])
        self.assertNotIn("org/model", " ".join(compare))
        self.assertEqual(compare[-1], "Back")
        self.assertIn(f"spec compare --before {self.root}/releases/{SPEC}.json --after "
                      f"{self.root}/releases/{OTHER}.json", self.commands())
        self.assertEqual(self.ran(), [f"spec compare --before {self.root}/releases/{SPEC}.json --after "
                                      f"{self.root}/releases/{OTHER}.json"])
        self.assert_plain_choices()

    def interrupted_preparation(self, *args):
        result = self.run_menu(["Prepare without starting"], "--selected-spec", SPEC, *args,
                               PULSAR_MENU_PARENT="Home", FAIL_READ="prepare-only",
                               FAIL_READ_RC="130", FAIL_OUTPUT="partial", **self.fail_plan_read())
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.assertEqual(self.ran(), [])

    def test_interrupted_preparation_from_serve_runs_no_steps(self):
        self.interrupted_preparation()

    def test_interrupted_direct_preparation_runs_no_steps(self):
        self.interrupted_preparation("--ready")

    def test_get_a_model_ready_ahead_of_time_plans_without_start_from_the_start(self):
        result = self.run_menu(["0", "Go ahead", "Back"], "--ready")
        # It exits 4 when its plan ran, so Models and disk space… looks at the files again.
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertEqual(self.menus()[0][0], "Get a model ready")
        self.assertEqual(self.menus()[1], ["Get a model ready", "Cancel", "Go ahead", "Change…", "Details"])
        self.assertIn("Get a model ready\t0", self.default_log.read_text().splitlines())
        # Start's dry run never runs, and nothing is stopped or started.
        self.assertFalse(any(line.startswith("start ") for line in self.commands()))
        self.assertEqual(self.ran(), [f"model acquire {SPEC} --node spark-1 --yes",
                                      f"model prepare {SPEC} --yes", f"image stage {SPEC} --pull --yes"])
        text = " ".join(result.stdout.split())
        self.assertIn("Get org/model ready on spark-1, spark-2 and spark-3", text)
        self.assertNotIn("Stop org/other", text)
        self.assertIn("✓ Ready: org/model has its files and image on", text)
        self.assert_plain_choices()
        self.assert_no_unapproved_authority()

    def test_get_a_model_ready_that_is_cancelled_exits_0(self):
        result = self.run_menu(["0", "Cancel", "Back"], "--ready")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [])

    def test_home_declines_an_unreviewed_takeover_even_when_it_would_copy_less(self):
        self.entries(checked(home=HOME, local_state="missing", snapshot_manifest_id="e" * 64))
        proposed = prepare_plan(("n0", "home-view"), ("n1", "copy"), ("n2", "copy"))
        self.fixture("prepare-plan", envelope(proposed))
        proposed["actions"][1].update(action="rebind", previous={"rank": 0, "topology_id": "f" * 64})
        self.fixture("prepare-plan", envelope(proposed), nth=2)
        self.fixture("image-plan", envelope(image_plan((0, "ok"), (1, "ok"), (2, "ok"))))
        result = self.run_menu(["Prepare without starting", "Back"], "--selected-spec", SPEC, "--ready",
                               PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("file plan changed after review", " ".join(result.stdout.split()))
        self.assertEqual(self.ran(), [])

    def test_projected_download_cannot_choose_another_commit(self):
        path = self.fixtures / "acquire-plan.json"
        proposal = json.loads(path.read_text())
        proposal["result"]["source"]["snapshot_revision"] = "a" * 40
        self.fixture("acquire-plan", proposal)
        result = self.run_menu(["Prepare without starting", "Back"], "--ready", "--selected-spec", SPEC,
                               PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("required files or their use changed", " ".join(result.stdout.split()))
        self.assertEqual(self.ran(), [])

    def test_interrupted_recipe_check_after_preparation_exits_without_another_prompt(self):
        log = self.reviewed_stops()
        result = self.run_menu(["Prepare without starting", "yes", "Serve model…"],
                               "--ready", "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models",
                               FAIL_READ="selected", FAIL_AFTER_PREPARE="1", FAIL_READ_RC="130",
                               **self.fail_plan_read())
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        # The command double records KEY.count for each call, including model prepare.
        self.assertTrue(any(line.startswith("model prepare ") for line in self.ran()))
        self.assertTrue((self.fixtures / "prepare.count").exists())
        self.assertEqual((self.fixtures / "failed-read").read_text().splitlines(), ["scripts.serve_plan selected"])
        self.assertEqual(len(self.menus()), 2)
        self.assertEqual(self.commands().count("inventory --json"), 1)
        self.assertFalse(log.exists())
        self.assertFalse(any(line.startswith(("start ", "stop ")) for line in self.ran()))

    def test_prepare_can_open_a_fresh_plan_for_the_selected_recipe_without_starting_it(self):
        log = self.reviewed_stops()
        result = self.run_menu(["Prepare without starting", "yes", "Serve model…", "Cancel"],
                               "--ready", "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertEqual(self.menus()[-2][1:], ["Serve model…", "Inspect files", "Back"])
        self.assertEqual(self.menus()[-1][:2], ["Serve model", "Cancel"])
        self.assertEqual(self.commands().count(f"start {SPEC} --dry-run --json"), 1)
        self.assertFalse(log.exists())
        self.assertFalse(any(line.startswith(("start ", "stop ")) for line in self.ran()))

    def test_prepared_files_show_the_exact_manifest_from_a_new_scan(self):
        from tests.test_models_page import entry, files, home
        log = self.reviewed_stops()
        matching = entry("e" * 64, "org/model", [home("n0")])
        matching["model_commit"] = row()["snapshot_revision"]
        other = entry("a" * 64, "org/unrelated", [home("n2")])
        self.fixture("files", envelope(files([matching, other])), nth=2)
        result = self.run_menu(["Prepare without starting", "yes", "Inspect files", "Continue"],
                               "--ready", "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("org/model @ " + matching["model_commit"][:12], result.stdout)
        self.assertNotIn("org/unrelated", result.stdout)
        self.assertEqual(self.commands().count("model files --json"), 2)
        self.assertFalse(log.exists())
        self.assertFalse(any(line.startswith(("start ", "stop ")) for line in self.commands()))

    def test_invalid_file_inventory_after_preparation_withholds_the_partial_report(self):
        from tests.test_models_page import entry, files, home
        log = self.reviewed_stops()
        matching = entry("e" * 64, "org/model", [home("n0")])
        matching["model_commit"] = row()["snapshot_revision"]
        document = files([matching])
        del document["snapshots"][0]["locations"]
        self.fixture("files", envelope(document), nth=2)
        result = self.run_menu(["Prepare without starting", "yes", "Inspect files", "Continue"],
                               "--ready", "--selected-spec", SPEC, PULSAR_MENU_PARENT="Home › Models")
        self.assertEqual(result.returncode, 4, result.stdout + result.stderr)
        self.assertIn("could not confirm the prepared files", result.stderr)
        self.assertNotIn("org/model @ ", result.stdout)
        self.assertNotIn("Traceback", result.stdout + result.stderr)
        self.assertFalse(log.exists())
        self.assertFalse(any(line.startswith(("start ", "stop ")) for line in self.commands()))

    def test_preparation_from_home_never_requests_stop_approval(self):
        log = self.reviewed_stops()
        result = self.run_menu(["enter", "Prepare without starting", "yes", "Back"], PULSAR_MENU_PARENT="Home")
        confirmation = self.confirm_log.read_text()
        self.assertIn(IMAGE, confirmation)
        self.assertIn("Pull from the registry to spark-1, spark-3?", confirmation)
        self.assertEqual(self.menus()[-1][1:], ["Serve model…", "Inspect files", "Back"])
        self.assertEqual(self.default_log.read_text().splitlines()[-1], "Serve a model\t2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(log.exists())
        self.assertEqual(self.ran(), [f"model acquire {SPEC} --node spark-1 --yes",
                                      f"model prepare {SPEC} --yes", f"image stage {SPEC} --pull --yes"])

    def test_get_it_ready_drops_the_stop_and_the_start(self):
        result = self.run_menu(["0", "Get it ready, but do not start", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [f"model acquire {SPEC} --node spark-1 --yes",
                                      f"model prepare {SPEC} --yes", f"image stage {SPEC} --pull --yes"])
        self.assertIn("✓ Ready: org/model has its files and image on", " ".join(result.stdout.split()))

    def test_a_step_whose_own_preview_differs_stops_the_run_before_it_changes_anything(self):
        self.fixture("prepare-plan", envelope(prepare_plan(("n0", "copy"), ("n1", "copy"), ("n2", "copy"))))
        result = self.run_menu(["0", "Go ahead", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [f"model acquire {SPEC} --node spark-1 --yes"])
        text = " ".join(result.stdout.split())
        self.assertIn("✗ Step 2 did not run: it would also copy the files to spark-1. Pulsar stopped before it, "
                      "so it can ask again.", text)
        self.assertIn("Still serving: org/other.", text)
        self.assertEqual(self.menus()[2], ["Serve a model", "Plan again from the state as it is now", "Back"])
        self.assert_plain_choices()

    def test_planning_again_reads_the_saved_records_again(self):
        # The download ran, then step 2 stopped the run. The saved records now give the files a home,
        # so the new plan must not download them a second time.
        self.fixture("prepare-plan", envelope(prepare_plan(("n0", "copy"), ("n1", "copy"), ("n2", "copy"))))
        after = self.root / "catalog-after.json"
        after.write_text(json.dumps({"entries": [
            checked(home=HOME, local_state="missing"),
            checked(spec_id=OTHER, model_id="org/other", home=HOME, local_state="ready")]}))
        # The catalog double answers from the later records once the download has run.
        shim = self.root / "bin" / "python3"
        shim.write_text('#!/usr/bin/env bash\n'
                        'if [ "${1:-}" = -m ] && [ "${2:-}" = model_library.catalog ] && [ "${3:-}" = list ]; then\n'
                        '  [ "${PULSAR_CATALOG_READ:-}" = pulsar ] || { echo "a menu read the catalog without ./pulsar models, so without .env" >&2; exit 97; }\n'
                        f'  if grep -q "^model acquire .* --yes$" "$PULSAR_LOG" 2>/dev/null; then exec cat "{after}"; fi\n'
                        '  exec cat "$CATALOG_FILE"\n'
                        f'fi\nexec {sys.executable} "$@"\n')
        result = self.run_menu(["0", "Go ahead", "Plan again from the state as it is now", "Cancel", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [f"model acquire {SPEC} --node spark-1 --yes"])
        # hf is checked on the node of a download. The first plan has a download and the second has none.
        self.assertEqual(self.commands().count("prerequisites n0"), 1, self.commands())
        # The second plan asks Prepare for its own plan, which a plan can do only for files with a home.
        self.assertEqual(self.commands().count(f"model prepare {SPEC} --plan --json"), 2, self.commands())
        self.assert_plain_choices()

    def test_an_interrupted_step_is_inspected_before_any_retry(self):
        self.fixture("acquire", rc=130)
        result = self.run_menu(["0", "Go ahead", "Check its files now (read-only)", "Continue"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), [f"model acquire {SPEC} --node spark-1 --yes", f"models check {SPEC}"])
        self.assertIn("Its outcome is not confirmed; inspect before retrying.", " ".join(result.stdout.split()))

    def test_without_a_usable_hf_cli_the_download_node_blocks_and_change_offers_another(self):
        (self.fixtures / "hf.json").write_text(json.dumps(hf(state="missing", login="unknown")))
        result = self.run_menu(["0", "Change…", "Original file location…", "spark-2", "Cancel", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[1], ["Serve a model", "Cancel", "Change…", "Details"])
        self.assertIn("Downloads to spark-1 need the hf CLI", " ".join(result.stdout.split()))
        self.assertEqual(self.menus()[3], ["Which machine should keep the files?", "spark-1 (now)", "spark-2", "spark-3",
                                           "Back"])
        self.assertIn("prerequisites n1", self.commands())
        self.assertEqual(self.ran(), [])
        self.assert_plain_choices()


class Sources(Harness):
    def test_an_archive_restores_without_asking_the_hub(self):
        archive = self.root / "archive"
        archive.mkdir()
        self.entries(checked(archive_state="verified"))
        self.inventory(NOTHING_RUNNING)
        self.fixture("files", envelope({"schema_version": 1, "kind": "pulsar-model-file-inventory",
                                        "observed_at": utc(NOW), "nodes": [], "snapshots": [], "issues": []}))
        self.fixture("restore-plan", envelope({"kind": "pulsar-restore-plan", "selected_node": "n0",
                                               "destination_space": {"available": 10 ** 13}}))
        result = self.run_menu(["0", "Cancel", "Back"], PULSAR_COLD_ROOT=str(archive))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"model restore {SPEC} --node spark-1 --plan --json", self.commands())
        self.assertFalse(any(line.startswith(("prerequisites", "model acquire")) for line in self.commands()))
        self.assertIn("1. Restore the model files from the archive to spark-1", " ".join(result.stdout.split()))

    def test_starting_anyway_is_offered_after_a_refused_start_with_nothing_stopped_too(self):
        # The refusal determines eligibility, regardless of earlier steps.
        self.entries(checked(home=HOME, local_state="ready"))
        self.inventory(NOTHING_RUNNING)
        self.fixture("prepare-plan", envelope(prepare_plan(("n0", "reuse"), ("n1", "reuse"), ("n2", "reuse"))))
        self.fixture("image-plan", envelope(image_plan((0, "ok"), (1, "ok"), (2, "ok"))))
        self.fixture("start-plan", envelope({"checks": []}))
        self.fixture("start", rc=1, nth=1)
        (self.fixtures / "start.1.blockers").write_text(json.dumps(
            {"blocker": "memory_warning", "stage": "check", "message": "memory_warning found", "detail": None}) + "\n")
        result = self.run_menu(["0", "Go ahead", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[2], ["Serve a model", "Start org/model with less free memory than recommended",
                                           "Back"])
        self.assertIn("Start refused only because free memory is below the recommended headroom. Starting anyway",
                      " ".join(result.stdout.split()))
        self.assertEqual(self.ran(), [f"start {SPEC}"])

    def test_a_timed_out_memory_check_keeps_the_next_machine_available(self):
        self.entries(checked(geometry={"nodes": 1, "tp": 1, "pp": 1}, home=HOME, local_state="ready"))
        probe = self.root / "scripts/check-memory.sh"
        lines = probe.read_text().splitlines(keepends=True)
        lines.insert(1, 'if [ "$3" = n0 ]; then sleep 30; fi\n')
        probe.write_text("".join(lines))
        result = self.run_menu(["0", "Back", "Back"])
        self.assertIn("Could not check", self.choose_log.read_text())
        self.assertIn("GiB available", self.choose_log.read_text())
        self.assertEqual(result.returncode, 0)

    def test_get_a_model_ready_also_offers_a_machine_without_the_memory_to_start(self):
        # Getting a model ready starts nothing, so a full machine can still receive the files.
        # A machine that could start comes first, even where the files already are.
        self.entries(checked(geometry={"nodes": 1, "tp": 1, "pp": 1}, home=HOME, local_state="ready"))
        self.inventory(NOTHING_RUNNING)
        (self.fixtures / "low-memory-n0").touch()
        result = self.run_menu(["0", "Back", "Back"], "--ready")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.menus()[0][0], "Get a model ready")
        machines = " ".join(self.menus()[1])
        self.assertIn("spark-1 · 12 GiB available · Docker OK · idle · files only; not enough free memory to "
                      "start now", machines)
        self.assertIn("spark-2 · 100 GiB available · Docker OK · idle · recommended", machines)
        self.assertIn("spark-3 · 100 GiB available", machines)
        self.assertNotIn("stop required", machines)
        self.assertEqual(self.ran(), [])

    def assert_ready_on_full_machines(self, *running):
        self.entries(checked(geometry={"nodes": 1, "tp": 1, "pp": 1}, home={**HOME, "node_id": "n0"},
                             local_state="ready"),
                     checked(spec_id=OTHER, model_id="org/other", home=HOME, local_state="ready"))
        self.inventory(inventory(*running) if running else NOTHING_RUNNING)
        for node in ("n0", "n1", "n2"):
            (self.fixtures / f"low-memory-{node}").touch()
        self.fixture("prepare-plan", envelope(prepare_plan(("n1", "copy"))))
        self.fixture("image-plan", envelope(image_plan((0, "ok"))))
        result = self.run_menu(["0", "1", "Go ahead", "Back"], "--ready")
        machines = " ".join(self.menus()[1])
        self.assertNotIn("stop required", machines)
        for host in ("spark-1", "spark-2", "spark-3"):
            self.assertIn(f"{host} · 12 GiB available · Docker OK", machines)
        self.assertEqual(machines.count("files only; not enough free memory to start now"), 3, machines)
        # The files go to the chosen full machine; nothing is stopped or started.
        self.assertEqual(self.ran(), [f"model prepare {SPEC} --node spark-2 --yes"])
        self.assertNotIn("Stop org/other", " ".join(result.stdout.split()))
        return result

    def test_get_a_model_ready_prepares_files_when_every_machine_is_full(self):
        result = self.assert_ready_on_full_machines()
        self.assertEqual(result.returncode, 4, result.stderr)
        self.assertNotIn("No confirmed machine passed", result.stderr)

    def test_get_a_model_ready_never_says_stop_required_beside_a_stoppable_service(self):
        # org/other holds spark-1's memory and Serve could stop it, but this plan stops nothing.
        result = self.assert_ready_on_full_machines((OTHER, "running", ["head"]))
        self.assertEqual(result.returncode, 4, result.stderr)

    def test_an_unreadable_inventory_is_named_and_no_machine_is_said_to_fail(self):
        self.entries(checked(geometry={"nodes": 1, "tp": 1, "pp": 1}, home=HOME, local_state="ready"))
        (self.fixtures / "inventory.json").unlink()
        self.fixture("inventory", rc=1)
        (self.root / "scripts/check-memory.sh").write_text(
            '#!/usr/bin/env bash\necho "memory-check $3" >> "$PULSAR_LOG"\nexit 3\n')
        result = self.run_menu(["0", "Continue", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Running services could not be checked: the service inventory exited 1 without a readable "
                      "result", result.stderr)
        self.assertNotIn("No confirmed machine passed", result.stderr)
        self.assertIn(["Machine selection", "Continue"], self.menus())
        # No memory check runs without an inventory to say which machines answer.
        self.assertEqual(self.ran(), [])

    def test_machines_whose_checks_could_not_run_are_named_not_said_to_fail(self):
        self.entries(checked(geometry={"nodes": 1, "tp": 1, "pp": 1}, home=HOME, local_state="ready"))
        self.inventory(NOTHING_RUNNING)
        (self.root / "scripts/check-memory.sh").write_text("#!/bin/sh\nexit 3\n")
        result = self.run_menu(["0", "Continue", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("No eligible machine was established. Could not check: spark-1, spark-2, spark-3.",
                      result.stderr)
        self.assertNotIn("No confirmed machine passed", result.stderr)
        self.assertEqual(self.ran(), [])

    def test_interrupt_during_machine_eligibility_exits_the_menu(self):
        self.entries(checked(geometry={"nodes": 1, "tp": 1, "pp": 1}, home=HOME, local_state="ready"))
        probe = self.root / "scripts/check-memory.sh"
        probe.write_text("#!/bin/sh\nexit 130\n")
        result = self.run_menu(["0", "Back"])
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(self.ran(), [])

    def test_stopped_ranks_cannot_release_cold_start_memory(self):
        self.entries(checked(geometry={"nodes": 1, "tp": 1, "pp": 1}, home=HOME, local_state="ready"))
        capture = inventory((OTHER, "stopped", ["head", "w1", "w2"]))
        for rank in capture["services"][0]["ranks"]:
            rank["running"] = False
        self.inventory(capture)
        for node in ("n0", "n1", "n2"):
            (self.fixtures / f"low-memory-{node}").touch()
        result = self.run_menu(["0", "Continue", "Back"])
        self.assertIn("No confirmed machine passed", result.stderr)
        self.assertEqual(self.ran(), [])

    def test_eligible_idle_machine_is_recommended_and_other_service_is_never_stopped(self):
        self.entries(checked(geometry={"nodes": 1, "tp": 1, "pp": 1}, home={**HOME, "node_id": "n2"},
                             local_state="ready"))
        self.inventory(inventory((OTHER, "running", ["head", "w1"])))
        self.fixture("prepare-plan", envelope(prepare_plan(("n2", "reuse"))))
        self.fixture("image-plan", envelope(image_plan((2, "ok"))))
        self.fixture("start-plan", envelope({"checks": []}))
        (self.root / "fixtures" / "low-memory-n1").touch()
        result = self.run_menu(["0", "1", "Go ahead", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        menu = " ".join(self.menus()[1])
        self.assertNotIn("spark-2", menu)
        self.assertIn("spark-3", menu)
        self.assertIn("idle", menu)
        self.assertIn("occupied", menu)
        self.assertIn("Which machine should serve org/model?\t1", self.default_log.read_text().splitlines())
        self.assertEqual(self.ran(), [f"start {SPEC} --node spark-3"])

    def test_a_one_node_recipe_asks_its_machine_starting_where_its_files_are(self):
        self.entries(checked(geometry={"nodes": 1, "tp": 1, "pp": 1}, home={**HOME, "node_id": "n1"},
                             local_state="ready"))
        self.inventory(NOTHING_RUNNING)
        self.fixture("prepare-plan", envelope(prepare_plan(("n1", "reuse"))))
        self.fixture("image-plan", envelope(image_plan((1, "ok"))))
        self.fixture("start-plan", envelope({"checks": []}))
        result = self.run_menu(["0", "1", "Go ahead", "Back"])
        self.assertEqual(result.returncode, 0, result.stderr)
        menu = " ".join(self.menus()[1])
        for host in ("spark-1", "spark-2", "spark-3"):
            self.assertIn(f"{host} · 100 GiB available", menu)
        self.assertIn("Docker OK · idle", menu)
        self.assertIn("Which machine should serve org/model?\t1", self.default_log.read_text().splitlines())
        self.assertIn(f"start {SPEC} --node spark-2 --dry-run --json", self.commands())
        self.assertEqual(self.ran(), [f"start {SPEC} --node spark-2"])
        self.assert_plain_choices()


if __name__ == "__main__":
    unittest.main()
