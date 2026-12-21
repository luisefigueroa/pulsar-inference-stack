"""Start reports every independent blocker once, with a node and one next step."""
import contextlib
import io
import json
import os
from pathlib import Path
import pty
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]
import integration_contract
from tests.support.launcher_session import launcher_session
from scripts import public_cli, start_blockers, start_checks

SPEC = "ab" * 32
SERVICE_ID = "5e" * 32


def lib_function(name, path="scripts/lib.sh"):
    """A real shell function (from lib.sh by default), so the doubles keep its wiring."""
    text = (ROOT / path).read_text()
    return re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", text, re.S | re.M).group(0)


# Parameterized doubles for everything up.sh reaches. No Docker, SSH, topology
# or model files are touched; FIXTURE_* variables select each outcome.
LIB = r'''
REPO_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
die() { echo "error: $*" >&2; exit 1; }
usage_die() { die "$1"; }
log() { echo "$*"; }
warn() { echo "warning: $*" >&2; }
error_line() { echo "error: $*" >&2; }
acquire_model_library_lifecycle_lock() {
  # "hang": start is still waiting for the lock when it is interrupted.
  [ "${FIXTURE_LOCK:-}" != hang ] || { bash -c ': >"$FIXTURE_DIR/lock-waiting"; exec sleep 30'; }
}
acquire_model_library_hot_lock() { :; }
release_model_library_locks() { touch "$FIXTURE_DIR/locks-released"; }
load_conf() { NODES="${FIXTURE_NODES:-1}"; CONF_SOURCE=spec; CONF_NAME="$1"; MODEL=example/model; IMAGE=example/image@sha256:abc; PORT=8000; SERVED_NAME=example; TOPOLOGY_CLASS="${FIXTURE_TOPOLOGY_CLASS:-mesh}"; MIN_RAILS_PER_PAIR=2; }
require_spec_launch_admission() { :; }
spec_overlay_node_selector() { echo "$1"; }
resolve_single_node_placement() {
  # A selector needs a confirmed topology, whose only node is spark-1.
  if [ -n "$1" ] && { [ "${FIXTURE_TOPOLOGY:-1}" = 0 ] || [ "$1" != spark-1 ]; }; then return 1; fi
  SINGLE_NODE_INDEX=0; SINGLE_NODE_ID=node-0; SINGLE_NODE_HOSTNAME=spark-1; SINGLE_NODE_KEY=head; SINGLE_NODE_CONTROL_IP=127.0.0.1; SINGLE_NODE_REMOTE=0
}
select_memory_estimate() { :; }
single_node_display() { echo fixture-host; }
single_node_api_base_url() { echo http://127.0.0.1:8000; }
resolve_spec_decode() { SPEC_DECODE_ENABLED=0; }
human_node_name() { echo "fixture-host-$1"; }
CLUSTER_NODE_IDS=(node-0 node-1 node-2)
CLUSTER_NODE_SSH_HOSTS=(local alias-1 alias-2)
require_cluster_nodes() { CLUSTER_TOPOLOGY_COUNT="${FIXTURE_TOPOLOGY:-$NODES}"; CLUSTER_TOPOLOGY_ID=cccccccccccc; [ "$CLUSTER_TOPOLOGY_COUNT" -ge "$1" ]; }
require_profile_topology() { CLUSTER_TOPOLOGY_REFUSAL="${FIXTURE_REFUSAL:-}"; [ -z "${FIXTURE_FABRIC:-}" ] || { echo "topology: $FIXTURE_FABRIC" >&2; return 1; }; }
container_name_for() { echo fixture-container; }
container_ownership_inspect_local() { return "${FIXTURE_EXISTING:-3}"; }
container_ownership_inspect_remote() { return "${FIXTURE_EXISTING:-3}"; }
# As scripts/lib.sh: 0 free, 1 in use, 2 not checked.
port_free() { [ "$1" != "${FIXTURE_UNCHECKED_PORT:-}" ] || return 2; [ "$1" != "${FIXTURE_BUSY_PORT:-}" ]; }
resolve_library_hot_for_profile() { :; }
# Every plan has an ID; a multi-node Start hands it to the launcher.
write_launch_plan_file() { printf '{"schema_version": 5, "plan_id": "%s", "service_id": "%s"%s}\n' "${FIXTURE_PLAN_ID:-7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a7a}" "$FIXTURE_SERVICE_ID" "${FIXTURE_PLAN_FIELDS:-}" >"$1"; }
api_auth_curl_args() { :; }
container_state_exact() { echo "${FIXTURE_CONTAINER:-running}"; }
# FIXTURE_CONTROLLER_IMAGE=1: this machine's Docker holds the pinned image.
controller_holds_pinned_image() { [ "${FIXTURE_CONTROLLER_IMAGE:-0}" = 1 ]; }
'''
# Run the owning selector while keeping topology/transport boundaries synthetic.
_source_lib = (ROOT/'scripts/lib.sh').read_text()
LIB += _source_lib[_source_lib.index('resolve_serving_placement() {'):
                   _source_lib.index('resolve_single_node_placement() {')]
# The real health-wait progress helpers, so up.sh's loading phase keeps its wiring.
LOAD_PROGRESS = _source_lib[_source_lib.index('_message_tag() {'):_source_lib.index('\nlog()')] + "\n" + \
    _source_lib[_source_lib.index('# START_HEALTH_WAIT_SECONDS'):_source_lib.index('die()  {')]
LIB += LOAD_PROGRESS
# The real status-word helpers, so up.sh's check rows keep their wiring.
LIB += _source_lib[_source_lib.index('# Status words in check rows take'):_source_lib.index('print_hanging() {')]
IMAGE = r'''#!/usr/bin/env bash
: >"$FIXTURE_DIR/image-checked"
if [ "$FIXTURE_IMAGE" = hang ]; then exec sleep 30; fi
state="$FIXTURE_IMAGE"; [ ! -e "$FIXTURE_DIR/synced" ] || state=ok
# "crash": the check itself failed and printed no report.
if [ "$state" = crash ]; then echo "error: cannot read the selected spec" >&2; exit 3; fi
if [ "$state" = ok ]; then rank_state=ok; elif [ "$state" = rank-unreachable ]; then rank_state=unreachable; else rank_state=missing; fi
ranks='{"rank":0,"topology_index":0,"state":"'"$rank_state"'"}'
# "mixed": one rank unreachable and another known to lack the image.
if [ "$state" = mixed ]; then state=rank-unreachable; ranks='{"rank":0,"topology_index":0,"state":"unreachable"},{"rank":1,"topology_index":1,"state":"missing"}'; fi
case " $* " in *" --json "*) printf '{"state":"%s","ranks":[%s]}\n' "$state" "$ranks" ;; *) echo "IMAGE $state" ;; esac
[ "$state" = ok ]
'''
WEIGHTS = r'''#!/usr/bin/env bash
: >"$FIXTURE_DIR/weights-checked"
if [ "$FIXTURE_WEIGHTS_RC" = hang ]; then exec sleep 30; fi
[ "$FIXTURE_WEIGHTS_RC" != 3 ] || echo "error: cannot resolve the prepared copies" >&2
exit "$FIXTURE_WEIGHTS_RC"
'''
MEMORY = r'''#!/usr/bin/env bash
touch "$FIXTURE_DIR/memory-checked"
case " $* " in *" --json "*) echo '{"reason":"fixture-host: available 10 GiB << footprint 80 GiB (cannot fit); "}'; exit 0 ;; esac
[ "$FIXTURE_MEMORY_RC" != 3 ] || echo "error: cannot read available memory on spark-2" >&2
exit "$FIXTURE_MEMORY_RC"
'''
LAUNCHER = ('#!/usr/bin/env bash\n'
            'env | grep "^START_BLOCKER_MEMORY_ESTIMATE" | sort >>"$FIXTURE_DIR/launch-env" || true\n'
            'echo "${0##*/} $*" >>"$FIXTURE_DIR/launched"\n'
            '[ "${FIXTURE_LAUNCH:-}" != hang ] || exec sleep 30\n')
CURL = r'''#!/usr/bin/env bash
url="${*: -1}"
case "$url" in
  */health)
    if [ "${FIXTURE_HEALTH:-ok}" = kill-probe ]; then
      pgid=$(ps -o pgid= -p "$$"); kill -KILL -- "-${pgid// /}"
    fi
    : >"$FIXTURE_DIR/health-polled"
    [ "${FIXTURE_INTERRUPT_MARKER:-}" != health-polled ] || exec sleep 30
    [ "${FIXTURE_HEALTH:-ok}" = ok ] ;;
  */v1/completions)
    : >"$FIXTURE_DIR/smoke-sent"
    out=""
    while [ $# -gt 0 ]; do [ "$1" != -o ] || out="$2"; shift; done
    case "${FIXTURE_SMOKE:-200}" in
      hang) exec sleep 30 ;;
      timeout) echo "curl: (28) Operation timed out after 120001 milliseconds with 0 bytes received" >&2; exit 28 ;;
      200) printf '{"choices":[{"text":" 4"}]}' >"$out"; printf 200 ;;
      *) printf '{"error":"engine failure"}' >"$out"; printf '%s' "$FIXTURE_SMOKE" ;;
    esac ;;
  *) exit 2 ;;
esac
'''
DOCKER = ('#!/usr/bin/env bash\necho "$*" >>"$FIXTURE_DIR/docker-calls"\n'
          '[ "$1" != logs ] || echo "${FIXTURE_LOG:-fixture engine log line}"\n')


# Blockers that no ./pulsar command resolves; their note says why. Adding a
# code here needs the same justification.
NO_COMMAND = {"guard_unsupported": "docs/GUARDED_SERVING.md", "historical_spec": "docs/OPERATIONS.md",
              "service_stopped": None}
ALL_START_FLAGS = "--dry-run --pull-image --accept-memory-warn --replace --verbose --skip-preflight"


class Catalog(unittest.TestCase):
    help_text = {}

    def assert_runnable(self, command):
        """One command that parses as written, using only flags its help lists."""
        self.assertTrue(command.startswith("./pulsar "), command)
        self.assertEqual(subprocess.run(["bash", "-n", "-c", command]).returncode, 0, command)
        words = shlex.split(command)[1:]
        path = []
        for word in words:
            if word.startswith("-") or word.startswith(SPEC[:12]):
                break
            path.append(word)
        flags = [word for word in words if word.startswith("--")]
        if not flags:
            return
        key = tuple(path)
        if key not in self.help_text:
            self.help_text[key] = subprocess.run([str(ROOT / "pulsar"), *path, "--help"], cwd=ROOT, text=True,
                                                 capture_output=True, timeout=60).stdout
        for flag in flags:
            self.assertIn(flag, self.help_text[key], f"{command}: {flag}")

    def test_every_fix_is_one_runnable_command_or_null(self):
        for code in start_blockers.BLOCKERS:
            record = start_blockers.blocker(code, spec=SPEC, placement="--node spark-2", start_flags=ALL_START_FLAGS)
            with self.subTest(code=code):
                self.assertEqual(record["blocker"], code)
                if code in NO_COMMAND:
                    self.assertIsNone(record["fix"])
                    self.assertTrue(record["note"])
                    if NO_COMMAND[code]:
                        self.assertIn(NO_COMMAND[code], record["note"])
                        self.assertTrue((ROOT / NO_COMMAND[code]).is_file())
                else:
                    self.assert_runnable(record["fix"])

    def test_guard_blocker_requires_explicit_foreground_ownership(self):
        record = start_blockers.blocker("guard_unsupported", spec=SPEC, placement="--node spark-2",
                                        detail="added by --override-file")
        self.assertIsNone(record["node"])
        self.assertEqual(start_blockers.human(record),
                         "BLOCKED guard_unsupported: this spec requires serving-guard enforcement "
                         "(recipe.container.guard), which ordinary start cannot enforce (added by --override-file). "
                         "Note: Use an explicitly scoped pulsar guarded run; see docs/GUARDED_SERVING.md.")

    def test_record_names_node_rank_and_fills_spec_and_placement(self):
        record = start_blockers.blocker("model_files_not_ready", spec=SPEC, placement="--node spark-2")
        self.assertEqual(record["fix"], "./pulsar model prepare abababababab --node spark-2 --yes")
        record = start_blockers.blocker("node_unreachable", node="spark-2", node_id="node-1", rank=1)
        self.assertEqual((record["node"], record["node_id"], record["rank"]), ("spark-2", "node-1", 1))
        self.assertEqual(start_blockers.human(record), "BLOCKED node_unreachable: spark-2 (rank 1): the node is "
                                                       "unreachable over SSH. Next: ./pulsar topology check")

    def test_fixes_keep_the_effective_recipe(self):
        record = start_blockers.blocker("image_missing", spec=SPEC, placement="--node spark-1",
                                        spec_file="/tmp/candidate spec.json", override_file="/tmp/override.json",
                                        memory_estimate_file="/tmp/estimate.json")
        self.assertEqual(record["fix"], "./pulsar start " + SPEC + " --spec-file '/tmp/candidate spec.json' "
                         "--override-file /tmp/override.json --memory-estimate-file /tmp/estimate.json "
                         "--node spark-1 --pull-image")
        prepare = start_blockers.blocker("model_files_not_ready", spec=SPEC, override_file="/tmp/o.json")
        self.assertNotIn("--override-file", prepare["fix"])

    def test_suggestions_repeat_the_operator_flags(self):
        def fix(code, flags):
            return start_blockers.blocker(code, spec=SPEC, placement="--node spark-1", start_flags=flags)["fix"]
        # A dry run stays a dry run; unknown and non-start flags are not carried.
        self.assertEqual(fix("image_missing", "--dry-run --yes"),
                         "./pulsar start abababababab --node spark-1 --dry-run --pull-image")
        # Each fix adds only its own flag and keeps permissions already granted.
        self.assertEqual(fix("memory_warning", "--pull-image --accept-memory-warn"),
                         "./pulsar start abababababab --node spark-1 --pull-image --accept-memory-warn")
        self.assertEqual(fix("image_missing", "--accept-memory-warn"),
                         "./pulsar start abababababab --node spark-1 --accept-memory-warn --pull-image")
        self.assertEqual(fix("port_in_use", "--dry-run"), "./pulsar inventory")

    def test_a_missing_home_suggests_the_download(self):
        def files_fix(row, placement="--node spark-1", home_node="spark-1"):
            with tempfile.TemporaryDirectory() as state, patch("model_library.catalog.entries", return_value=[row]):
                record = start_blockers.blocker("model_files_not_ready", spec=SPEC, placement=placement,
                                                home_node=home_node, state_root=state)
            return record["fix"], record["note"]
        self.assertEqual(files_fix({"home": {"node_id": "node-0"}, "archive": None}),
                         ("./pulsar model prepare abababababab --node spark-1 --yes", None))
        # A multi-node spec keeps its home on rank 0.
        self.assertEqual(files_fix({"home": None, "archive": None}, placement="", home_node="spark-3"),
                         ("./pulsar model acquire abababababab --node spark-3 --yes", None))
        fix, note = files_fix({"snapshots": {"target": {"home": {"node_id": "node-0"}, "archive": None},
                                             "draft": {"home": None, "archive": {"verified": True}}}})
        self.assertEqual(fix, "./pulsar model acquire abababababab --snapshot draft --node spark-1 --yes")
        self.assertEqual(note, "A verified archive exists; restoring it also works: "
                               "./pulsar model restore abababababab --snapshot draft --node spark-1 --yes")
        self.assert_runnable(fix)
        self.assert_runnable(note.split("works: ", 1)[1])
        with patch("model_library.catalog.entries", side_effect=OSError("unreadable")):
            record = start_blockers.blocker("model_files_not_ready", spec=SPEC, placement="--node spark-1")
        self.assertEqual(record["fix"], "./pulsar model prepare abababababab --node spark-1 --yes")

    def test_refusals_after_a_replacement_say_nothing_is_running(self):
        memory = start_blockers.blocker("memory_insufficient", spec=SPEC, after_replace=True)
        self.assertEqual(memory["note"], "Stop GPU services it lists that are no longer needed, or choose a "
                                         "smaller spec. " + start_blockers.AFTER_REPLACE_NOTE)
        warning = start_blockers.blocker("memory_warning", spec=SPEC, after_replace=True)
        self.assertEqual(warning["note"], start_blockers.AFTER_REPLACE_NOTE)
        # A launch-stage record describes the new service, which is still running,
        # unless the container never started.
        timeout = start_blockers.blocker("health_timeout", spec=SPEC, after_replace=True)
        self.assertEqual(timeout["note"], "It is still running; its last logs are shown above, and "
                                          "./pulsar logs abababababab shows more.")
        failed = start_blockers.blocker("container_start_failed", spec=SPEC, after_replace=True)
        self.assertEqual(failed["note"], "Docker's error is shown above. " + start_blockers.AFTER_REPLACE_NOTE)
        self.assertIn(f'AFTER_REPLACE_NOTE="{start_blockers.AFTER_REPLACE_NOTE}"',
                      (ROOT / "scripts/lib.sh").read_text())

    # TUI-41: where a failed launch leaves a container, the note names the
    # logs command; the fix stays the command that resolves the blocker.
    def test_launch_failures_that_leave_a_container_point_to_its_logs(self):
        for code in ("smoke_test_failed", "health_timeout", "container_exited"):
            with self.subTest(code=code):
                record = start_blockers.blocker(code, spec=SPEC, placement="--node spark-1")
                self.assertIn("its last logs are shown above, and ./pulsar logs abababababab shows more.",
                              record["note"].replace("Its", "its"))
                self.assertEqual(record["fix"], "./pulsar stop abababababab --node spark-1")
                self.assert_runnable(record["note"].split(", and ", 1)[1].removesuffix(" shows more."))
        # A candidate spec file has no catalog prefix, so the complete ID is named.
        record = start_blockers.blocker("health_timeout", spec=SPEC, spec_file="/fixture/spec.json")
        self.assertIn(f"./pulsar logs {SPEC} shows more.", record["note"])
        # A caller's own note (containers removed, state unknown) names no logs.
        record = start_blockers.blocker("container_exited", spec=SPEC, no_command=True,
                                        note="The cluster's containers were removed; the logs are shown above.")
        self.assertNotIn("./pulsar logs", record["note"])

    def test_unconfirmed_cleanup_suggests_stop(self):
        record = start_blockers.blocker("health_timeout", spec=SPEC, service_id=SERVICE_ID, no_command=True,
                                        note="The cluster's containers were removed; the logs are shown above.",
                                        unconfirmed="spark-2 (rank 1)", after_replace=True)
        self.assertEqual(record["fix"], "./pulsar stop abababababab")
        self.assertEqual(record["note"], "Removing its containers could not be confirmed on spark-2 (rank 1); "
                                         "stop removes what remains.")
        self.assertEqual(record["cleanup"], "unconfirmed")
        # Only a launch's own observation sets cleanup; other records leave it null.
        self.assertIsNone(start_blockers.blocker("health_timeout", spec=SPEC)["cleanup"])
        self.assertEqual(start_blockers.blocker("container_exited", spec=SPEC, removed=True)["cleanup"], "removed")

    def test_launcher_suggestions_keep_the_operator_estimate(self):
        # The launchers reset their own estimate arguments; start exports the operator's.
        script = (f"REPO_DIR={shlex.quote(str(ROOT))} NAME={SPEC} MEMORY_ESTIMATE_FILE='' MEMORY_ESTIMATE_ID=''\n"
                  + lib_function("start_blocker") + "start_blocker memory_warning\n")
        env = {**os.environ, "START_BLOCKER_MEMORY_ESTIMATE_FILE": "/tmp/estimate.json",
               "START_BLOCKER_MEMORY_ESTIMATE_ID": "e" * 64}
        env.pop("PULSAR_START_BLOCKERS_FILE", None)
        result = subprocess.run(["bash", "-c", script], env=env, text=True, capture_output=True, timeout=60)
        self.assertIn("Next: ./pulsar start abababababab --memory-estimate-file /tmp/estimate.json "
                      f"--memory-estimate-id {'e' * 64} --accept-memory-warn", result.stdout)

    def test_every_launch_record_names_its_service(self):
        launch = {code for code, kind in start_blockers.BLOCKERS.items() if kind.stage == "launch"}
        found = 0
        for path in ("scripts/up.sh", "serve.sh", "cluster/start-cluster.sh"):
            lines = (ROOT / path).read_text().splitlines()
            for index, line in enumerate(lines):
                match = re.search(r"\b(?:start_blocker|blocked|cluster_failure) (\w+)", line)
                if not match or match.group(1) not in launch:
                    continue
                call, end = line, index
                while call.rstrip().endswith("\\"):
                    end += 1
                    call = call.rstrip()[:-1] + lines[end]
                found += 1
                with self.subTest(path=path, call=line.strip()):
                    self.assertTrue("--service-id" in call or "cluster_failure" in call, call)
        self.assertGreaterEqual(found, 12)
        # cluster_failure passes the launch plan's service ID itself.
        self.assertIn('--service-id "${SERVICE_ID:-}"', lib_function("cluster_failure", "cluster/start-cluster.sh"))

    def test_launch_failures_are_labeled_failed_not_blocked(self):
        for code, kind in start_blockers.BLOCKERS.items():
            record = start_blockers.blocker(code, spec=SPEC, service_id=SERVICE_ID)
            with self.subTest(code=code):
                self.assertEqual(start_blockers.human(record).split()[0],
                                 kind.label or ("FAILED" if kind.stage == "launch" else "BLOCKED"))
                self.assertEqual(record["service_id"], SERVICE_ID)

    def test_contract_publishes_the_codes(self):
        self.assertEqual(integration_contract.contract()["start_blocker_codes"], sorted(start_blockers.BLOCKERS))
        self.assertEqual(integration_contract.contract()["start_check_ids"], list(start_checks.CHECK_IDS))
        self.assertIn("guard_unsupported", integration_contract.contract()["start_blocker_codes"])


class StartScenarios(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for directory in ("scripts", "cluster", "bin"):
            (self.root / directory).mkdir()
        shutil.copyfile(ROOT / "scripts/up.sh", self.root / "scripts/up.sh")
        shutil.copyfile(ROOT / "scripts/start_blockers.py", self.root / "scripts/start_blockers.py")
        shutil.copyfile(ROOT / "scripts/start_checks.py", self.root / "scripts/start_checks.py")
        # Start reads the saved service records (none here) for one service per spec.
        shutil.copyfile(ROOT / "scripts/service_state.py", self.root / "scripts/service_state.py")
        (self.root / "scripts/lib.sh").write_text(LIB + lib_function("start_blocker")
                                                   + lib_function("storage_overview_changed")
                                                   + lib_function("launch_plan_service_id")
                                                   + lib_function("engine_memory_refusal"))
        for name, body in (("scripts/check-image.sh", IMAGE), ("scripts/check-weights.sh", WEIGHTS),
                           ("scripts/check-memory.sh", MEMORY),
                           # Staging records the arguments it was given.
                           ("scripts/sync-image.sh", '#!/usr/bin/env bash\necho "$*" >"$FIXTURE_DIR/synced"\n'),
                           ("serve.sh", LAUNCHER), ("cluster/start-cluster.sh", LAUNCHER),
                           ("cluster/preflight.sh", "#!/usr/bin/env bash\nexit 0\n"),
                           ("bin/curl", CURL), ("bin/docker", DOCKER)):
            path = self.root / name
            path.write_text(body); path.chmod(0o700)
        self.blockers = self.root / "blockers.jsonl"
        self.checks = self.root / "checks.jsonl"

    def start(self, *flags, image="missing-on-head", weights=0, memory=0, extra_env=None, stderr=None, **fixture):
        env = {**os.environ, "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}", "PYTHONPATH": str(ROOT),
               "PYTHONDONTWRITEBYTECODE": "1", "PULSAR_START_BLOCKERS_FILE": str(self.blockers),
               "PULSAR_START_CHECKS_FILE": str(self.checks),
               "PULSAR_MODEL_LIBRARY_DIR": str(self.root / "library"), "PULSAR_DOCKER": str(self.root / "bin/docker"),
               "FIXTURE_DIR": str(self.root), "FIXTURE_IMAGE": image, "FIXTURE_WEIGHTS_RC": str(weights),
               "FIXTURE_MEMORY_RC": str(memory), "FIXTURE_SERVICE_ID": SERVICE_ID,
               "WAIT_ATTEMPTS": "2", "WAIT_SECONDS": "0"}
        for key in ("PULSAR_SPEC_FILE", "PULSAR_VERBOSE", "PULSAR_LAUNCH_PLAN_OUT", "PULSAR_SERVICE_RESULT_FILE"):
            env.pop(key, None)
        env.update({f"FIXTURE_{key.upper()}": str(value) for key, value in fixture.items()})
        env.update(extra_env or {})
        streams = {"capture_output": True} if stderr is None else {"stdout": subprocess.PIPE, "stderr": stderr}
        result = subprocess.run(["bash", str(self.root / "scripts/up.sh"), SPEC, *flags],
                                env=env, text=True, timeout=60, **streams)
        self.records = start_blockers.read(self.blockers)
        self.checked = start_checks.read(self.checks)
        return result, [row["blocker"] for row in self.records]

    def outcomes(self):
        return [(check["id"], check["outcome"]) for check in self.checked]

    def ran(self, marker):
        return (self.root / marker).exists()

    def reset(self):
        for marker in ("blockers.jsonl", "checks.jsonl", "docker-calls", "launched", "locks-released"):
            (self.root / marker).unlink(missing_ok=True)

    # TUI-79: every check start ran, with its outcome, and the ones a blocker kept it from.
    def test_checks_name_what_passed_failed_and_did_not_run(self):
        result, _ = self.start(weights=1, memory=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.outcomes(), [
            ("spec-review", "info"), ("recipe", "pass"), ("topology", "pass"), ("image", "fail"),
            ("service", "pass"), ("model-files", "fail"), ("memory", "fail"), ("port", "pass"), ("plan", "not_run")])
        image = self.checked[3]
        self.assertEqual(image["message"], "IMAGE missing-on-head")
        self.assertEqual(self.checked[6]["message"], "fixture-host: available 10 GiB << footprint 80 GiB (cannot fit)")
        self.assertEqual(self.checked[-1]["message"], start_checks.NOT_RUN)
        self.assertEqual(start_checks.checklist(self.checked),
                         "• spec review  ✓ recipe  ✓ topology  ✗ image  ✓ service  ✗ model files  ✗ memory  "
                         "✓ port  – plan (not run)")
        # A blocker that ends the checks leaves the rest not_run.
        self.reset()
        self.start(topology=0)
        self.assertEqual(self.outcomes(), [("spec-review", "info"), ("recipe", "pass"), ("topology", "fail")]
                         + [(check, "not_run") for check in ("image", "service", "model-files", "memory", "port",
                                                             "plan")])
        # A dry run that passes records every check; --pull-image turns a missing image into info.
        self.reset()
        result, codes = self.start("--dry-run", "--pull-image")
        self.assertEqual((result.returncode, codes), (0, []), result.stderr + result.stdout)
        self.assertEqual([outcome for _, outcome in self.outcomes()],
                         ["info", "pass", "pass", "info", "pass", "pass", "pass", "pass", "pass"])
        self.assertEqual(self.checked[3]["message"], "missing on fixture-host-0; --pull-image would pull it from its "
                                                     "registry on each of those nodes, because this machine does not "
                                                     "hold it")

    def test_multi_node_checks_keep_their_order_and_record_preflight(self):
        # A fabric blocker leaves the topology check passed, not not_run.
        self.start(nodes=2, fabric="needs 2 rails per pair; found 1")
        self.assertEqual(self.outcomes()[:4], [("spec-review", "info"), ("recipe", "pass"), ("topology", "pass"),
                                               ("fabric", "fail")])
        self.assertEqual({outcome for _, outcome in self.outcomes()[4:]}, {"not_run"})
        # Preflight passes are recorded whether or not --verbose shows its output.
        for flags in ((), ("--verbose",)):
            with self.subTest(flags=flags):
                self.reset()
                result, codes = self.start(*flags, "--dry-run", image="ok", nodes=2)
                self.assertEqual(codes, [], result.stdout + result.stderr)
                self.reset()
                result, codes = self.start(*flags, image="ok", nodes=2)
                ids = [check for check, _ in self.outcomes()]
                self.assertEqual(ids, [check for check in start_checks.CHECK_IDS], result.stdout + result.stderr)
                self.assertEqual(dict(self.outcomes())["preflight"], "pass")
                self.assertNotIn("not_run", dict(self.outcomes()).values())

    def test_recorded_messages_carry_no_terminal_styling(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "checks.jsonl"
            with patch.dict(os.environ, {"PULSAR_START_CHECKS_FILE": str(target)}):
                start_checks.main(["expect", "image"])
                start_checks.main(["record", "fail", "image", "\x1b[1;31mFAIL\x1b[0m  the pinned image is missing"])
            self.assertEqual(start_checks.read(target)[0]["message"], "FAIL the pinned image is missing")

    def test_independent_blockers_are_reported_together(self):
        result, codes = self.start(weights=1, memory=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(codes, ["image_missing", "model_files_not_ready", "memory_insufficient"])
        self.assertEqual(result.stdout.count("BLOCKED "), 3)
        self.assertIn("Next: ./pulsar start abababababab --node spark-1 --pull-image", result.stdout)
        self.assertIn("fixture-host: available 10 GiB << footprint 80 GiB", result.stdout)
        self.assertIn("blocked by 3 blocker(s)", result.stderr)

    def test_pull_image_waits_until_every_other_check_passes(self):
        result, codes = self.start("--pull-image", weights=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(codes, ["model_files_not_ready"])
        self.assertFalse(self.ran("synced"))
        result, codes = self.start("--pull-image")
        self.assertEqual(codes, ["model_files_not_ready"])  # from the first run only
        self.assertTrue(self.ran("synced"), result.stderr + result.stdout)

    def test_a_missing_image_offers_a_copy_from_this_machine_when_it_holds_the_image(self):
        for nodes, flags, selection in ((1, (), "--node spark-1 "), (2, (), "")):
            with self.subTest(nodes=nodes):
                self.reset()
                result, codes = self.start(*flags, image="missing-on-rank", nodes=nodes, controller_image=1)
                self.assertEqual(codes[0], "image_missing")
                self.assertEqual(self.records[0]["note"],
                                 "This machine holds the pinned image, so it can also be copied from here: "
                                 f"./pulsar image stage {SPEC} {selection}--plan, then the same command with --yes "
                                 "instead of --plan.")
                self.assertIn(f"./pulsar image stage {SPEC} {selection}--plan", result.stdout)
                # Without the image here, Start offers only --pull-image, as before.
                self.reset()
                self.start(*flags, image="missing-on-rank", nodes=nodes)
                self.assertIsNone(self.records[0]["note"])

    def test_pull_image_copies_from_this_machine_when_it_holds_the_image_whatever_the_state(self):
        # The state names count role ranks, not this machine: missing-on-head on
        # named nodes can mean two other nodes lack it while this one holds it.
        for state in ("missing-on-head", "missing-on-rank", "missing-both"):
            for held, staged, would in (
                    (1, "--yes --pull-if-stream-incomplete",
                     "--pull-image would copy it from this machine; a registry call adds only the pinned name "
                     "where the copy does not keep it"),
                    (0, "--pull --yes",
                     "--pull-image would pull it from its registry on each of those nodes, because this machine "
                     "does not hold it")):
                with self.subTest(state=state, held=held):
                    self.reset()
                    (self.root / "synced").unlink(missing_ok=True)
                    result, codes = self.start("--pull-image", "--dry-run", image=state, controller_image=held)
                    self.assertEqual((result.returncode, codes), (0, []), result.stdout + result.stderr)
                    self.assertIn(f"INFO  image     missing on fixture-host-0; {would}\n", result.stdout)
                    self.assertFalse(self.ran("synced"))
                    result, codes = self.start("--pull-image", image=state, controller_image=held)
                    self.assertEqual((result.returncode, codes), (0, []), result.stdout + result.stderr)
                    self.assertEqual((self.root / "synced").read_text().split(), [SPEC, "--node", "node-0",
                                                                                 *staged.split()])

    def test_known_missing_image_is_reported_with_an_unreachable_node(self):
        result, codes = self.start(image="mixed")
        self.assertEqual(codes, ["node_unreachable", "image_missing"])
        self.assertIn("on fixture-host-1", result.stdout)
        self.assertEqual(self.records[0]["node_id"], "node-0")
        self.assertFalse(self.ran("weights-checked"))

    def test_pull_image_covers_a_known_missing_image_behind_an_unreachable_node(self):
        for flags in (("--pull-image",), ("--pull-image", "--dry-run")):
            with self.subTest(flags=flags):
                self.reset()
                result, codes = self.start(*flags, image="mixed")
                self.assertEqual(codes, ["node_unreachable"])
                self.assertIn("INFO  image     missing on fixture-host-1; --pull-image stages it once the other "
                              "blockers are resolved", result.stdout)
                self.assertFalse(self.ran("synced"))

    def test_unreachable_node_ends_the_checks_and_names_the_node(self):
        result, codes = self.start(image="rank-unreachable")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(codes, ["node_unreachable"])
        self.assertIn("BLOCKED node_unreachable: fixture-host-0 (rank 0)", result.stdout)
        self.assertFalse(self.ran("weights-checked"))

    def test_missing_topology_is_the_only_blocker(self):
        result, codes = self.start(topology=0)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(codes, ["topology_incomplete"])
        self.assertIn("(needs 1, confirmed 0). Next: ./pulsar topology setup", result.stdout)
        for check in ("image-checked", "weights-checked", "memory-checked"):
            self.assertFalse(self.ran(check), check)

    def test_a_node_selector_without_a_topology_reports_the_topology(self):
        result, codes = self.start("--node", "spark-1", topology=0)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(codes, ["topology_incomplete"])
        self.assertIn("Next: ./pulsar topology setup", result.stdout)
        self.assertIn("start is blocked by 1 blocker(s) above", result.stderr)
        self.assertFalse(self.ran("image-checked"))
        # With a topology, a selector that matches no node is the operator's to fix.
        result, codes = self.start("--node", "elsewhere")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(codes, ["topology_incomplete"])  # from the first run only
        self.assertIn("--node 'elsewhere' does not select exactly one confirmed node; use a hostname or node ID "
                      "from ./pulsar topology show", result.stderr)

    def test_fabric_shortfall_names_its_reason(self):
        reason = "spark-1/spark-3 expose 1 shared RoCE rail; the spec requires 2"
        result, codes = self.start(nodes=2, fabric=reason)
        self.assertEqual(codes, ["fabric_incomplete"])
        self.assertIn(f"({reason}). Next: ./pulsar topology check", result.stdout)
        self.assertFalse(self.ran("image-checked"))

    def test_a_check_that_could_not_run_is_not_a_failed_condition(self):
        result, codes = self.start(image="crash", weights=3, memory=3)
        self.assertEqual(codes, ["image_check_failed", "model_files_check_failed", "memory_check_failed"])
        self.assertEqual([row["message"].rsplit(" (", 1)[1] for row in self.records],
                         ["cannot read the selected spec)", "cannot resolve the prepared copies)",
                          "cannot read available memory on spark-2)"])
        self.assertEqual({row["fix"] for row in self.records},
                         {"./pulsar start abababababab --node spark-1 --verbose"})

    def test_dry_run_suggestions_stay_dry(self):
        result, codes = self.start("--dry-run", memory=1)
        self.assertEqual(codes, ["image_missing", "memory_insufficient"])
        self.assertIn("Next: ./pulsar start abababababab --node spark-1 --dry-run --pull-image", result.stdout)

    def test_a_dry_run_says_in_words_what_start_would_do(self):
        for flags, nodes, would in (
                ((), 1, "start the service on spark-1"),
                (("--replace",), 1, "replace the existing service, then start the service on spark-1"),
                (("--skip-preflight",), 2, "start a 2-node service on fixture-host-0 (rank 0), fixture-host-1 (rank 1)")):
            with self.subTest(flags=flags, nodes=nodes):
                self.reset()
                result, codes = self.start("--dry-run", *flags, image="ok", nodes=nodes)
                self.assertEqual((result.returncode, codes), (0, []), result.stderr)
                self.assertIn(f"\n  would:    {would}\n", result.stdout)
                self.assertNotIn(".sh", result.stdout.split("would:", 1)[1].splitlines()[0])

    def test_dry_run_with_pull_image_reports_the_staging_it_would_do(self):
        result, codes = self.start("--dry-run", "--pull-image")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(codes, [])
        self.assertIn("INFO  image     missing on fixture-host-0; --pull-image would pull it from its registry on "
                      "each of those nodes, because this machine does not hold it", result.stdout)
        self.assertIn("DRY-RUN OK", result.stdout)
        # The follow-up command names the node by hostname, like the blocker fixes; a
        # spec that is not a catalog file keeps its complete ID.
        self.assertIn(f"  live:     ./pulsar status {SPEC} --node spark-1\n", result.stdout)
        self.assertFalse(self.ran("synced"))
        self.assertFalse(self.ran("launched"))

    def test_catalog_follow_up_uses_a_unique_twelve_character_prefix(self):
        releases = self.root / "releases"; releases.mkdir()
        (releases / f"{SPEC}.json").write_text("{}")
        result, _ = self.start("--dry-run", "--pull-image")
        self.assertIn(f"  live:     ./pulsar status {SPEC[:12]} --node spark-1\n", result.stdout)
        # A prefix shared with another catalog spec would be ambiguous, so the full ID stays.
        (releases / f"{SPEC[:12]}{'c' * 52}.json").write_text("{}")
        result, _ = self.start("--dry-run", "--pull-image")
        self.assertIn(f"  live:     ./pulsar status {SPEC} --node spark-1\n", result.stdout)

    def test_existing_service_ends_the_checks_before_memory(self):
        result, codes = self.start(image="ok", existing=0)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(codes, ["service_exists"])
        self.assertIn("Next: ./pulsar status abababababab --node spark-1\n  To replace it, rerun start with "
                      "--replace, only with explicit replacement approval.", result.stdout)
        self.assertEqual(self.records[0]["node_id"], "node-0")
        self.assertFalse(self.ran("weights-checked"))
        self.assertFalse(self.ran("memory-checked"))

    def test_replace_defers_memory_and_port_to_the_launch_recheck(self):
        result, codes = self.start("--replace", "--dry-run", image="ok", existing=0, busy_port=8000)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(codes, [])
        self.assertIn("--replace removes it after the image recheck", result.stdout)
        self.assertIn("SKIP  memory", result.stdout)
        self.assertIn("SKIP  port", result.stdout)
        self.assertFalse(self.ran("memory-checked"))

    def test_port_in_use_names_the_node_and_port(self):
        result, codes = self.start(image="ok", busy_port=8000)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(codes, ["port_in_use"])
        self.assertIn("BLOCKED port_in_use: fixture-host-0: the service port is already in use (port 8000). "
                      "Next: ./pulsar inventory\n  Free the port, or change the deployment port.", result.stdout)
        self.assertFalse(self.ran("launched"))
        result, codes = self.start("--skip-preflight", image="ok", nodes=2, busy_port=29500)
        self.assertEqual(codes, ["port_in_use", "port_in_use"])
        self.assertIn("(port 29500)", self.records[1]["message"])
        self.assertEqual([row["port"] for row in self.records], [8000, 29500])

    def test_a_port_that_could_not_be_checked_is_not_said_to_be_in_use(self):
        result, codes = self.start(image="ok", unchecked_port=8000)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(codes, ["port_check_failed"])
        self.assertIn("FAIL  port      8000 could not be checked on fixture-host-0\n", result.stdout)
        self.assertIn("BLOCKED port_check_failed: fixture-host-0: the port check could not complete on the node "
                      "(port 8000). Next: ./pulsar topology check\n  Whether the port is free is not known; start "
                      "again once the node answers.", result.stdout)
        self.assertNotIn("in use", result.stdout)
        self.assertFalse(self.ran("launched"))

    def test_ready_only_after_the_test_completion_answers(self):
        result, codes = self.start(image="ok")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(codes, [])
        self.assertIn("\nREADY\n", result.stdout)
        self.assertTrue(self.ran("locks-released"))
        self.assertEqual((self.root / "launched").read_text(), f"serve.sh {SPEC} -d --node node-0\n")

    def test_only_ready_writes_the_connect_card_result_from_the_launch_plan(self):
        target = self.root / "service-result.json"
        result, codes = self.start(image="ok", plan_fields=', "served_name": "example", "api_auth": true',
                                   extra_env={"PULSAR_SERVICE_RESULT_FILE": str(target)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("\nREADY\n", result.stdout)
        self.assertEqual(json.loads(target.read_text()), {
            "state": "running", "service_id": SERVICE_ID, "api_url": "http://127.0.0.1:8000",
            "served_name": "example", "api_auth": True})
        # Unrecorded fields stay null; the card then says so.
        self.reset(); target.unlink()
        self.assertEqual(self.start(image="ok", extra_env={"PULSAR_SERVICE_RESULT_FILE": str(target)})[0].returncode, 0)
        self.assertEqual(json.loads(target.read_text())["api_auth"], None)
        # Only READY writes it.
        target.unlink()
        for flags, fixture in ((("--dry-run",), {}), ((), {"smoke": "500"}), ((), {"weights": 1})):
            with self.subTest(flags=flags, fixture=fixture):
                self.reset()
                result, _ = self.start(*flags, image="ok", extra_env={"PULSAR_SERVICE_RESULT_FILE": str(target)},
                                       **fixture)
                self.assertNotIn("\nREADY\n", result.stdout)
                self.assertFalse(target.exists())

    def test_failed_test_completion_leaves_the_service_running(self):
        for smoke, detail in (("500", 'HTTP 500: {"error":"engine failure"}'),
                              ("timeout", "curl: Operation timed out after 120001 milliseconds with 0 bytes received")):
            with self.subTest(smoke=smoke):
                self.reset()
                result, codes = self.start(image="ok", smoke=smoke)
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("READY", result.stdout)
                self.assertEqual(codes, ["smoke_test_failed"])
                record = self.records[0]
                self.assertEqual((record["stage"], record["node"], record["node_id"], record["service_id"]),
                                 ("launch", "spark-1", "node-0", SERVICE_ID))
                self.assertEqual(record["fix"], "./pulsar stop abababababab --node spark-1")
                self.assertIn(f"({detail})", record["message"])
                self.assertIn("FAILED smoke_test_failed: spark-1: the service started and passed its health check",
                              result.stdout)
                # Its logs are shown; nothing stops or removes it.
                self.assertEqual((self.root / "docker-calls").read_text(), "logs --tail 80 fixture-container\n")

    def test_multi_node_start_runs_the_same_test_completion(self):
        result, codes = self.start("--skip-preflight", image="ok", nodes=2, smoke="500")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(codes, ["smoke_test_failed"])
        self.assertEqual((self.records[0]["node"], self.records[0]["node_id"]), ("fixture-host-0", "node-0"))
        self.assertIn("start-cluster.sh", (self.root / "launched").read_text())
        self.reset()
        result, codes = self.start("--skip-preflight", image="ok", nodes=2)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("\nREADY\n", result.stdout)

    def test_an_unobservable_container_at_the_timeout_is_not_called_running(self):
        result, codes = self.start(image="ok", health="fail", container="unknown")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(codes, ["health_timeout"])
        self.assertEqual(self.records[0]["note"],
                         "Its state could not be observed when the wait ended, so it may still be running.")
        self.assertEqual(self.records[0]["fix"], "./pulsar stop abababababab --node spark-1")
        self.assertIn("could not be observed", result.stderr)
        self.assertFalse(self.ran("docker-calls"))  # no logs are read from an unobservable node

    def test_launchers_receive_the_operator_estimate_for_suggestions(self):
        result, codes = self.start("--memory-estimate-file", "/tmp/estimate.json", "--memory-estimate-id", "e" * 64,
                                   image="ok")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "launch-env").read_text().splitlines(),
                         ["START_BLOCKER_MEMORY_ESTIMATE_FILE=/tmp/estimate.json",
                          "START_BLOCKER_MEMORY_ESTIMATE_ID=" + "e" * 64])

    def test_unexpected_exit_after_single_node_launch_names_the_service_and_recovery(self):
        # Fail an ordinary shell operation after detached start has succeeded.
        with (self.root/'scripts/lib.sh').open('a') as stream:
            stream.write('\nmktemp() { case "$*" in *pulsar-smoke.*) return 73;; esac; command mktemp "$@"; }\n')
        result, codes = self.start(image="ok")
        self.assertEqual(result.returncode, 73, result.stderr)
        self.assertEqual(codes, ["start_incomplete"])
        record, = self.records
        self.assertEqual((record["node_id"], record["service_id"]), ("node-0", SERVICE_ID))
        self.assertIn("passed its health check", record["message"])
        self.assertEqual(record["fix"], "./pulsar stop abababababab --node spark-1")
        self.assertFalse(self.ran("docker-calls"))

    def test_unexpected_exit_after_cluster_health_names_the_service(self):
        with (self.root/'scripts/lib.sh').open('a') as stream:
            stream.write('\nmktemp() { case "$*" in *pulsar-smoke.*) return 73;; esac; command mktemp "$@"; }\n')
        result, codes = self.start("--skip-preflight", image="ok", nodes=2)
        self.assertEqual(result.returncode, 73, result.stderr + result.stdout)
        self.assertEqual(codes, ["start_incomplete"])
        self.assertIn("./pulsar stop ", self.records[0]["fix"])
        self.assertNotIn("--node", self.records[0]["fix"])

    def test_unexpected_exit_while_loading_names_the_service_and_recovery(self):
        # The container exited during the health wait; reading its logs then fails.
        with (self.root/'scripts/lib.sh').open('a') as stream:
            stream.write('\nmktemp() { case "$*" in *pulsar-service-log.*) return 73;; esac; command mktemp "$@"; }\n')
        result, codes = self.start(image="ok", health="fail", container="exited")
        self.assertEqual(result.returncode, 73, result.stderr)
        self.assertEqual(codes, ["start_incomplete"])
        record, = self.records
        self.assertEqual((record["node_id"], record["service_id"]), ("node-0", SERVICE_ID))
        self.assertIn("after detached launch and before health was confirmed (exit 73)", record["message"])
        self.assertEqual(record["fix"], "./pulsar stop abababababab --node spark-1")
        self.assertFalse(self.ran("docker-calls"))

    def test_unexpected_exit_while_loading_clears_the_progress_line_first(self):
        # The probe shows the progress line, then sees the container exited;
        # reading its logs then fails, so start exits with no blocker recorded.
        with (self.root/'scripts/lib.sh').open('a') as stream:
            stream.write('\ncontainer_state_exact() { if [ -e "$FIXTURE_DIR/state-seen" ]; then echo exited;'
                         ' else : >"$FIXTURE_DIR/state-seen"; echo running; fi; }\n'
                         'mktemp() { case "$*" in *pulsar-service-log.*) return 73;; esac; command mktemp "$@"; }\n')
        primary, secondary = pty.openpty()
        self.addCleanup(os.close, primary)
        try:
            result, codes = self.start(image="ok", health="fail", stderr=secondary, extra_env={"TERM": "xterm"})
        finally:
            os.close(secondary)
        chunks = []
        while select.select([primary], [], [], 0.2)[0]:
            try:
                chunk = os.read(primary, 65536)
            except OSError:
                break
            if not chunk:
                break
            chunks.append(chunk)
        terminal = b"".join(chunks).decode()
        self.assertEqual(result.returncode, 73, terminal)
        self.assertEqual(codes, ["start_incomplete"])
        # The progress line is cleared before the next line, and the terminal
        # ends on a new line, so the FAILED line on stdout starts its own line.
        self.assertRegex(terminal, r"health check 1 of 2 · container running\r\x1b\[Kerror: the container ")
        self.assertRegex(terminal, r"\n$")
        self.assertNotIn("health check 2 of 2", terminal)
        self.assertIn("FAILED start_incomplete: spark-1: ", result.stdout)

    def test_killed_probe_group_reports_unknown_health_and_the_service(self):
        result, codes = self.start(image="ok", health="kill-probe")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(codes, ["health_probe_failed"], result.stdout + result.stderr)
        record, = start_blockers.read(self.blockers)
        self.assertEqual(record["stage"], "launch")
        self.assertIn("./pulsar status", record["fix"])
        self.assertIn("137", record["message"])

    def test_health_wait_outcomes_are_recorded(self):
        for container, code, fix in (("running", "health_timeout", "./pulsar stop abababababab --node spark-1"),
                                     ("exited", "container_exited", "./pulsar stop abababababab --node spark-1"),
                                     ("absent", "service_stopped", None)):
            with self.subTest(container=container):
                self.reset()
                result, codes = self.start(image="ok", health="fail", container=container)
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("READY", result.stdout)
                self.assertEqual(codes, [code])
                self.assertEqual((self.records[0]["fix"], self.records[0]["service_id"]), (fix, SERVICE_ID))
                self.assertIn(f"FAILED {code}: spark-1: ", result.stdout)

    def test_an_engine_memory_refusal_in_the_log_is_quoted_and_explained(self):
        refusal = ("ValueError: Free memory on device cuda:0 (86.66/121.69 GiB) on startup is less than desired "
                   "GPU memory utilization (0.75, 91.27 GiB)")
        result, codes = self.start(image="ok", health="fail", container="exited",
                                   log=f"(EngineCore pid=1) ERROR 01-01 00:00:00 [core.py:1] {refusal}")
        self.assertEqual(codes, ["container_exited"])
        self.assertIn(f"engine on fixture-host: {refusal}\n  The engine measures free GPU memory when it starts, and "
                      "that reading varies from one start to the next, so a retry can pass.\n", result.stderr)
        # Other logs say nothing more.
        self.reset()
        result, _ = self.start(image="ok", health="fail", container="exited")
        self.assertNotIn("engine on", result.stderr)

    # The one-node wait is as long as a multi-node Start's: 240 checks 5 s apart, 20 minutes.
    def test_the_one_node_wait_allows_240_checks_5_s_apart_and_ends_early(self):
        defaults = {"WAIT_ATTEMPTS": "", "WAIT_SECONDS": ""}
        started = time.monotonic()
        result, codes = self.start(image="ok", extra_env=defaults)
        self.assertEqual((result.returncode, codes), (0, []), result.stderr)
        self.assertIn("up to 240 health checks, 5 s apart)", result.stdout)
        self.assertIn("\nREADY\n", result.stdout)
        # A container that exits ends the wait at its first check, as before.
        self.reset()
        result, codes = self.start(image="ok", health="fail", container="exited",
                                   extra_env={**defaults, "LOAD_PROGRESS_LOG_SECONDS": "0"})
        self.assertEqual((result.returncode, codes), (1, ["container_exited"]))
        self.assertIn("up to 240 health checks, 5 s apart)", result.stdout)
        self.assertNotIn("health check 1 of 240", result.stderr)
        # Neither waited for a single 5-second interval.
        self.assertLess(time.monotonic() - started, 5 * 2)

    def test_wait_attempts_and_wait_seconds_still_set_the_wait(self):
        result, codes = self.start(image="ok", health="fail",
                                   extra_env={"WAIT_ATTEMPTS": "3", "WAIT_SECONDS": "0",
                                              "LOAD_PROGRESS_LOG_SECONDS": "0"})
        self.assertEqual(codes, ["health_timeout"])
        self.assertIn("up to 3 health checks, 0 s apart)", result.stdout)
        self.assertIn("health check 3 of 3 · container running\n", result.stderr)
        self.assertNotIn("health check 4", result.stderr)

    # TUI-31: the wait reports elapsed time, the check count and the container state.
    def test_captured_wait_progress_is_plain_lines_on_stderr(self):
        result, codes = self.start(image="ok", health="fail", extra_env={"LOAD_PROGRESS_LOG_SECONDS": "0"})
        self.assertEqual(codes, ["health_timeout"])
        self.assertIn("up to 2 health checks, 0 s apart", result.stdout)
        for check in (1, 2):
            self.assertRegex(
                result.stderr,
                rf"loading: \d+:\d{{2}} elapsed · health check {check} of 2 · container running\n",
            )
        self.assertNotIn("\r", result.stderr + result.stdout)
        self.assertNotIn("health check 1 of", result.stdout)
        # By default a captured wait prints a line only about once a minute.
        self.reset()
        result, _ = self.start(image="ok", health="fail")
        self.assertNotIn("health check 1 of 2", result.stderr)

    def test_terminal_wait_progress_rewrites_one_line_and_clears_it(self):
        primary, secondary = pty.openpty()
        self.addCleanup(os.close, primary)
        try:
            result, codes = self.start(image="ok", health="fail", container="unknown", stderr=secondary,
                                       extra_env={"TERM": "xterm"})
        finally:
            os.close(secondary)
        chunks = []
        while select.select([primary], [], [], 0.2)[0]:
            try:
                chunk = os.read(primary, 65536)
            except OSError:
                break
            if not chunk:
                break
            chunks.append(chunk)
        terminal = b"".join(chunks).decode()
        self.assertEqual(codes, ["health_timeout"])
        self.assertRegex(
            terminal,
            r"\r\x1b\[Kloading: \d+:\d{2} elapsed · health check 1 of 2 · container not observed",
        )
        self.assertIn("health check 2 of 2", terminal)
        # The line is cleared before the timeout's error, which starts its own line.
        self.assertIn("\r\x1b[Kerror: timed out waiting for health", terminal)
        self.assertNotIn("health check 1 of", result.stdout)

    def test_rank_states_collapse_when_every_rank_agrees(self):
        script = LOAD_PROGRESS + 'rank_states_text running running running; rank_states_text running unknown exited\n'
        result = subprocess.run(["bash", "-c", script], text=True, capture_output=True)
        self.assertEqual(result.stdout.splitlines(),
                         ["all 3 ranks running", "rank 0 running, rank 1 not observed, rank 2 exited"])


class Interrupts(unittest.TestCase):
    """Ctrl-C or a stop signal during start says what start left and removes nothing."""

    def setUp(self):
        self.scenario = StartScenarios("test_ready_only_after_the_test_completion_answers")
        self.scenario.setUp()
        self.addCleanup(self.scenario.doCleanups)
        self.root = self.scenario.root

    def env(self, **fixture):
        env = {**os.environ, "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}", "PYTHONPATH": str(ROOT),
               "PYTHONDONTWRITEBYTECODE": "1", "PULSAR_START_BLOCKERS_FILE": str(self.scenario.blockers),
               "PULSAR_MODEL_LIBRARY_DIR": str(self.root / "library"),
               "PULSAR_DOCKER": str(self.root / "bin/docker"), "FIXTURE_DIR": str(self.root),
               "FIXTURE_WEIGHTS_RC": "0", "FIXTURE_MEMORY_RC": "0", "FIXTURE_SERVICE_ID": SERVICE_ID,
               "WAIT_ATTEMPTS": "100", "WAIT_SECONDS": "1"}
        for key in ("PULSAR_SPEC_FILE", "PULSAR_VERBOSE", "PULSAR_LAUNCH_PLAN_OUT"):
            env.pop(key, None)
        env.update({f"FIXTURE_{key.upper()}": str(value) for key, value in fixture.items()})
        return env

    def interrupt(self, command, marker, signum=signal.SIGINT, **fixture):
        env = self.env(**fixture)
        env["FIXTURE_INTERRUPT_MARKER"] = marker
        with launcher_session(command, env=env, text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as process:
            deadline = time.monotonic() + 30
            while not (self.root / marker).exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue((self.root / marker).exists(), f"launcher missed {marker}")
            os.killpg(process.pid, signum)
            stdout, stderr = process.communicate(timeout=30)
            return process.returncode, stdout, stderr, start_blockers.read(self.scenario.blockers)

    def start(self, marker, signum=signal.SIGINT, **fixture):
        return self.interrupt(["bash", str(self.root / "scripts/up.sh"), SPEC], marker, signum, **fixture)

    def test_during_the_checks_nothing_was_started(self):
        status, stdout, stderr, records = self.start("image-checked", image="hang")
        self.assertEqual(status, 130)
        self.assertEqual(stderr.strip().splitlines()[-1], "Interrupted before launch; nothing was started.")
        self.assertEqual(records, [])
        self.assertFalse((self.root / "launched").exists())

    def test_while_waiting_for_the_lock_nothing_was_started(self):
        status, stdout, stderr, records = self.start("lock-waiting", lock="hang")
        self.assertEqual(status, 130)
        self.assertEqual(stderr.strip().splitlines()[-1], "Interrupted before launch; nothing was started.")
        self.assertEqual(records, [])

    def cluster_record(self, phase, **env):
        """The record cluster/start-cluster.sh's interrupt handler writes in PHASE."""
        blockers = self.root / f"{phase}.jsonl"
        script = "\n".join([
            f"REPO_DIR={shlex.quote(str(ROOT))} NODES=2 MODEL_NAME={SPEC} SERVICE_ID={SERVICE_ID}",
            f"CLUSTER_PHASE={phase} LAUNCHING_RANK=0 CLUSTER_NODE_IDS=(node-0 node-1)",
            'human_node_name() { echo "spark-$(( $1 + 1 ))"; }',
            # The launcher's role-to-node map, in the default order.
            "SERVING_NODE_INDEXES=(0 1)",
            *re.findall(r"^role_\w+\(\) \{.*\}$", (ROOT / "cluster/start-cluster.sh").read_text(), re.M),
            lib_function("start_blocker"),
            lib_function("cluster_interrupted", "cluster/start-cluster.sh"),
            "cluster_interrupted 2",
        ])
        environment = {**os.environ, "PULSAR_START_BLOCKERS_FILE": str(blockers), **env}
        environment.pop("START_BLOCKER_PLACEMENT", None)
        result = subprocess.run(["bash", "-c", script], env=environment, text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 130, result.stderr)
        (record,) = start_blockers.read(blockers)
        return record

    def test_after_health_a_cluster_is_running_not_loading(self):
        record = self.cluster_record("verifying")
        self.assertEqual(record["message"], "spark-1: start was interrupted after the service became healthy, while "
                                            "every rank was being verified; it is running on all 2 ranks")

    def test_an_interrupt_while_replace_removes_the_old_service_names_it(self):
        record = self.cluster_record("replacing")
        self.assertEqual(record["message"], "start was interrupted while --replace was removing the previous "
                                            "service; some of its containers may remain")
        self.assertEqual(record["note"], "Nothing was started. To remove what remains of the previous service: "
                                         "./pulsar stop abababababab")
        self.assertEqual(record["service_id"], SERVICE_ID)

    def test_an_interrupted_replacement_says_the_previous_service_was_removed(self):
        record = self.cluster_record("loading", LAUNCH_AFTER_REPLACE="1")
        self.assertEqual(record["note"], "The previous service was removed before this launch. Nothing this start "
                                         "launched was removed. To remove it: ./pulsar stop abababababab")
        # One node: start knows a service existed and that the launcher replaced it once launched.
        for marker, fixture, note in (
                ("health-polled", {"health": "fail"}, "The previous service was removed before this launch."),
                ("launched", {"launch": "hang"}, "Start was replacing the previous service, which may already be "
                                                 "removed.")):
            with self.subTest(phase=marker):
                for name in ("blockers.jsonl", "health-polled", "launched"):
                    (self.root / name).unlink(missing_ok=True)
                status, _, stderr, records = self.interrupt(
                    ["bash", str(self.root / "scripts/up.sh"), SPEC, "--replace"], marker,
                    image="ok", existing=0, **fixture)
                self.assertEqual(status, 130, stderr)
                (record,) = records
                self.assertTrue(record["note"].startswith(note), record["note"])
                self.assertNotIn("Nothing was removed.", record["note"])

    def test_an_interrupted_removal_does_not_claim_nothing_was_removed(self):
        blockers = self.root / "removal.jsonl"
        script = "\n".join([
            f"REPO_DIR={shlex.quote(str(ROOT))} NODES=2 MODEL_NAME={SPEC} SERVICE_ID={SERVICE_ID}",
            "CLUSTER_PHASE=removing LAUNCHING_RANK=0 CLUSTER_NODE_IDS=(node-0 node-1)",
            'human_node_name() { echo "spark-$(( $1 + 1 ))"; }',
            # The launcher's role-to-node map, in the default order.
            "SERVING_NODE_INDEXES=(0 1)",
            *re.findall(r"^role_\w+\(\) \{.*\}$", (ROOT / "cluster/start-cluster.sh").read_text(), re.M),
            lib_function("start_blocker"),
            lib_function("cluster_interrupted", "cluster/start-cluster.sh"),
            "cluster_interrupted 2",
        ])
        env = {**os.environ, "PULSAR_START_BLOCKERS_FILE": str(blockers)}
        env.pop("START_BLOCKER_PLACEMENT", None)
        result = subprocess.run(["bash", "-c", script], env=env, text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 130, result.stderr)
        (record,) = start_blockers.read(blockers)
        self.assertEqual(record["message"], "start was interrupted while the failed launch's containers were being "
                                            "removed; some may remain")
        self.assertEqual(record["note"], "Some may already be removed. To remove the rest: ./pulsar stop abababababab")

    def test_after_launch_it_names_the_service_and_suggests_status(self):
        for marker, fixture, detail in (
                ("health-polled", {"image": "ok", "health": "fail"},
                 "while the service was loading; it keeps loading"),
                ("smoke-sent", {"image": "ok", "smoke": "hang"},
                 "during the test completion; the service is running and passed its health check")):
            for signum in (signal.SIGINT, signal.SIGTERM):
                with self.subTest(phase=marker, signal=signum.name):
                    for name in ("blockers.jsonl", "health-polled", "smoke-sent", "launched"):
                        (self.root / name).unlink(missing_ok=True)
                    status, stdout, stderr, records = self.start(marker, signum, **fixture)
                    self.assertEqual(status, 128 + signum, stderr)
                    (record,) = records
                    self.assertEqual((record["blocker"], record["stage"], record["node"], record["service_id"]),
                                     ("start_interrupted", "launch", "spark-1", SERVICE_ID))
                    self.assertEqual(record["message"], f"spark-1: start was interrupted {detail}")
                    self.assertEqual(record["fix"], "./pulsar status abababababab --node spark-1")
                    self.assertEqual(record["note"],
                                     "Nothing was removed. To remove it: ./pulsar stop abababababab --node spark-1")
                    self.assertIn(f"INTERRUPTED start_interrupted: spark-1: start was interrupted {detail}.", stdout)
                    # An interrupt never stops or removes the service; the fixture Docker saw no call.
                    self.assertFalse((self.root / "docker-calls").exists())

    def test_while_launching_one_node_the_container_may_exist(self):
        status, stdout, stderr, records = self.start("launched", image="ok", launch="hang")
        self.assertEqual(status, 130, stderr)
        (record,) = records
        self.assertEqual(record["message"],
                         "spark-1: start was interrupted while its container was being created; the container may exist")
        self.assertEqual(record["fix"], "./pulsar status abababababab --node spark-1")

    def test_a_cluster_launch_reports_for_itself(self):
        # cluster/start-cluster.sh reports its own phases; start adds nothing of its own.
        status, stdout, stderr, records = self.interrupt(
            ["bash", str(self.root / "scripts/up.sh"), SPEC, "--skip-preflight"], "launched",
            image="ok", launch="hang", nodes=2)
        self.assertEqual(status, 130, stderr)
        self.assertEqual(records, [])
        self.assertNotIn("Interrupted", stdout + stderr)

    def test_json_callers_get_the_record_in_the_cancelled_envelope(self):
        driver = ("import sys; from pathlib import Path; import scripts.public_cli as pc; "
                  f"pc.ROOT = Path({str(self.root)!r}); raise SystemExit(pc.main(['start', {SPEC!r}, '--json']))")
        status, stdout, stderr, _ = self.interrupt([sys.executable, "-c", driver], "health-polled",
                                                   image="ok", health="fail")
        self.assertEqual(status, 130, stderr)
        error = json.loads(stdout)["error"]
        self.assertEqual(error["code"], "cancelled")
        self.assertEqual([record["blocker"] for record in error["details"]], ["start_interrupted"])
        self.assertEqual(error["details"][0]["service_id"], SERVICE_ID)
        # The message leads with the service, not only the reaped command.
        self.assertTrue(error["message"].startswith("spark-1: start was interrupted while the service was loading; "
                                                    "it keeps loading. Next: ./pulsar status abababababab"),
                        error["message"])

    def test_an_interrupt_during_the_checks_is_a_plain_cancellation(self):
        # A check blocker recorded before the interrupt does not mean a launch.
        driver = ("import sys; from pathlib import Path; import scripts.public_cli as pc; "
                  f"pc.ROOT = Path({str(self.root)!r}); raise SystemExit(pc.main(['start', {SPEC!r}, '--json']))")
        # image_missing is recorded (in the public CLI's own blocker file) before the
        # model-file check, which is still running when the interrupt arrives.
        status, stdout, stderr, _ = self.interrupt([sys.executable, "-c", driver], "weights-checked",
                                                   image="missing-on-head", weights_rc="hang")
        self.assertEqual(status, 130, stderr)
        error = json.loads(stdout)["error"]
        self.assertEqual(error["code"], "cancelled")
        self.assertEqual([detail["field"] for detail in error["details"]], ["$"])
        self.assertIn("Interrupted before launch; nothing was started.", error["message"])

    def test_the_stop_in_the_note_is_runnable(self):
        record = start_blockers.blocker("start_interrupted", spec=SPEC, placement="--node spark-2")
        Catalog.assert_runnable(Catalog(), record["note"].split("To remove it: ", 1)[1])


class ClusterCleanup(unittest.TestCase):
    """A multi-node launch failure says its containers were removed only when it
    confirmed that on every node."""

    def failure(self, states, *args, replaced=False, saved=False, outcome="retired", output=None):
        """SAVED: the launch record was saved; OUTCOME: what retiring it answers
        (retire_recorded_plan); OUTPUT, a list, receives the human lines."""
        with tempfile.TemporaryDirectory() as temp:
            blockers = Path(temp) / "blockers.jsonl"
            script = "\n".join([
                f"REPO_DIR={shlex.quote(str(ROOT))} NODES=3 CONTAINER=fixture-container MODEL_NAME={SPEC}"
                f" SERVICE_ID={SERVICE_ID}",
                "CLUSTER_NODE_IDS=(node-0 node-1 node-2) CLUSTER_NODE_SSH_HOSTS=(local alias-1 alias-2)",
                'human_node_name() { echo "spark-$(( $1 + 1 ))"; }',
                'log() { echo "$*"; }',
                'spec_reference() { echo "${1:0:12}"; }',
                # Retiring a record: logged, and answered as retire_recorded_plan answers.
                f'retire_recorded_plan() {{ echo "$1" >>{shlex.quote(temp)}/retired; echo {outcome}; }}',
                lib_function("retired_words"),
                # States by rank; rank 0 is observed without an SSH host.
                'container_state_exact() { local states=($FIXTURE_STATES); echo "${states[${2#alias-}]:-${states[0]}}"; }',
                # The launcher's role-to-node map, in the default order.
                "SERVING_NODE_INDEXES=(0 1 2)",
                *re.findall(r"^role_\w+\(\) \{.*\}$", (ROOT / "cluster/start-cluster.sh").read_text(), re.M),
                lib_function("start_blocker"),
                lib_function("cluster_failure", "cluster/start-cluster.sh"),
                lib_function("launch_containers_left", "cluster/start-cluster.sh"),
                lib_function("failed_launch_record", "cluster/start-cluster.sh"),
                *([f"SAVED_PLAN_ID={'7a' * 32}"] if saved else []),
                "cluster_failure " + " ".join(shlex.quote(arg) for arg in args),
            ])
            env = {**os.environ, "FIXTURE_STATES": states, "PULSAR_START_BLOCKERS_FILE": str(blockers),
                   **({"LAUNCH_AFTER_REPLACE": "1"} if replaced else {})}
            env.pop("START_BLOCKER_PLACEMENT", None)
            result = subprocess.run(["bash", "-c", script], env=env, text=True, capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stderr)
            if output is not None:
                # Without the blocker's own line and its note.
                output += [line for line in result.stdout.splitlines() if not line.startswith(("FAILED ", "  "))]
                retired = Path(temp) / "retired"
                output.append(f"retired {retired.read_text().strip()}" if retired.exists() else "kept")
            (record,) = start_blockers.read(blockers)
            return record

    def test_a_failed_launch_retires_its_record_only_when_removal_is_confirmed(self):
        note = "The cluster's containers were removed; the logs are shown above."
        lines = []
        self.failure("absent absent absent", "health_timeout", "0", "--no-command", "--note", note,
                     saved=True, output=lines)
        self.assertEqual(lines, ["No container this start launched is left on its nodes; retired its service "
                                 "record.", f"retired {'7a' * 32}"])
        # A node that could not be checked is not absence: the record stays.
        lines = []
        self.failure("absent unknown absent", "health_timeout", "0", "--no-command", "--note", note,
                     saved=True, output=lines)
        self.assertEqual(lines, ["The service record this start saved is kept, because removing its containers "
                                 "could not be confirmed on spark-2 (rank 1). Next: ./pulsar stop abababababab, "
                                 "which removes what remains and retires the record.", "kept"])
        # The record names another launch plan by now: it is kept, and the line says so.
        lines = []
        self.failure("absent absent absent", "health_timeout", "0", "--no-command", "--note", note,
                     saved=True, outcome="other", output=lines)
        self.assertEqual(lines, ["No container this start launched is left on its nodes; its service record now "
                                 "names another launch plan, so it was kept.", f"retired {'7a' * 32}"])
        # Before the record was saved there is nothing to say.
        lines = []
        self.failure("absent absent absent", "health_timeout", "0", "--no-command", "--note", note, output=lines)
        self.assertEqual(lines, ["kept"])

    def test_removal_confirmed_on_every_node_keeps_the_removed_note(self):
        note = "The cluster's containers were removed; the logs are shown above."
        record = self.failure("absent absent absent", "health_timeout", "0", "--no-command", "--note", note)
        self.assertEqual((record["fix"], record["note"]), (None, note))
        self.assertEqual((record["node"], record["node_id"], record["rank"], record["service_id"]),
                         ("spark-1", "node-0", 0, SERVICE_ID))
        self.assertEqual(record["cleanup"], "removed")

    def test_an_unconfirmed_node_is_named_and_stop_is_suggested(self):
        record = self.failure("absent unknown running", "container_exited", "1", "--no-command", "--note",
                              "The cluster's containers were removed; the logs are shown above.")
        self.assertEqual(record["fix"], "./pulsar stop abababababab")
        self.assertEqual(record["note"], "Removing its containers could not be confirmed on spark-2 (rank 1), "
                                         "spark-3 (rank 2); stop removes what remains.")
        self.assertEqual(record["service_id"], SERVICE_ID)
        self.assertEqual(record["cleanup"], "unconfirmed")

    def test_a_start_failure_after_a_replacement_says_nothing_runs_only_when_confirmed(self):
        note = "Docker's error is shown above. The cluster's containers were removed."
        record = self.failure("absent absent absent", "container_start_failed", "2", "--note", note, replaced=True)
        self.assertEqual(record["fix"], "./pulsar doctor")
        self.assertEqual(record["note"], note + " " + start_blockers.AFTER_REPLACE_NOTE)
        record = self.failure("running absent absent", "container_start_failed", "2", "--note", note, replaced=True)
        self.assertEqual(record["fix"], "./pulsar stop abababababab")
        self.assertEqual(record["cleanup"], "unconfirmed")
        self.assertNotIn(start_blockers.AFTER_REPLACE_NOTE, record["note"])


class StatusWithoutService(unittest.TestCase):
    def status(self, worker):
        with tempfile.TemporaryDirectory() as temp:
            scripts = Path(temp) / "scripts"; scripts.mkdir()
            shutil.copyfile(ROOT / "scripts/status.sh", scripts / "status.sh")
            shutil.copyfile(ROOT / "scripts/service_status.py", scripts / "service_status.py")
            (scripts / "observe-serving.sh").write_text("#!/usr/bin/env bash\nexit 1\n")
            head = {"hostname": "spark-1", "node_id": "node-0", "local": True, "confirmed": True, "probe_status": "ok"}
            (scripts / "inventory.sh").write_text("#!/usr/bin/env bash\necho '" + json.dumps(
                {"services": [], "worker": worker, "nodes": {"head": head}}) + "'\n")
            for name in ("observe-serving.sh", "inventory.sh"):
                (scripts / name).chmod(0o700)
            return subprocess.run(["bash", str(scripts / "status.sh"), SPEC], text=True, capture_output=True,
                                  env={**os.environ, "PYTHONPATH": str(ROOT)}, timeout=30)

    def test_start_is_suggested_only_when_absence_is_established(self):
        complete = self.status({"status": "ok"})
        self.assertEqual(complete.returncode, 1)
        self.assertIn("Start it with ./pulsar start abababababab", " ".join(complete.stderr.split()))
        unknown = self.status({"status": "unreachable", "reason": "spark-2 · SSH unreachable"})
        # Absent is a known answer (1); could not tell is not (3).
        self.assertEqual(unknown.returncode, 3)
        self.assertIn("is unknown: spark-2 · SSH unreachable", " ".join(unknown.stderr.split()))
        self.assertNotIn("pulsar start", unknown.stderr)


class JsonEnvelope(unittest.TestCase):
    def test_start_json_lists_blockers_in_details(self):
        records = [start_blockers.blocker("image_missing", spec=SPEC),
                   start_blockers.blocker("smoke_test_failed", spec=SPEC, service_id=SERVICE_ID)]

        def refuse(command, env, cwd):
            Path(env["PULSAR_START_BLOCKERS_FILE"]).write_text("".join(json.dumps(r) + "\n" for r in records))
            return type("Completed", (), {"returncode": 1, "stdout": "", "stderr": "start is blocked\n"})()
        output = io.StringIO()
        with patch.object(public_cli, "run_command", side_effect=refuse), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            status = public_cli.main(["start", SPEC, "--json"])
        error = json.loads(output.getvalue())["error"]
        # A refusal exits 1 with or without --json.
        self.assertEqual(status, 1)
        self.assertEqual(error["code"], "prerequisite_failed")
        self.assertEqual(error["details"], records)
        self.assertEqual(error["checks"], [])

    # TUI-79: checks sit in the result, or beside the blocker records in the error.
    def test_start_json_returns_its_checks(self):
        recorded = [{"id": "recipe", "outcome": "pass", "node": None, "message": "exact spec contract parsed"},
                    {"id": "memory", "outcome": "fail", "node": None, "message": "not enough"}]
        lines = [json.dumps({"expected": ["recipe", "memory", "port"]})] + [json.dumps(r) for r in recorded]

        def run(blocked):
            def command(command, env, cwd):
                Path(env["PULSAR_START_CHECKS_FILE"]).write_text("\n".join(lines) + "\n")
                if blocked:
                    Path(env["PULSAR_START_BLOCKERS_FILE"]).write_text(
                        json.dumps(start_blockers.blocker("memory_insufficient", spec=SPEC)) + "\n")
                else:
                    Path(env["PULSAR_LAUNCH_RESULT_FILE"]).write_text(json.dumps({"service_id": SERVICE_ID}))
                return type("Completed", (), {"returncode": int(blocked), "stdout": "", "stderr": ""})()
            output = io.StringIO()
            with patch.object(public_cli, "run_command", side_effect=command), \
                    contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                status = public_cli.main(["start", SPEC, "--dry-run", "--json"])
            return status, json.loads(output.getvalue())
        expected = recorded + [{"id": "port", "outcome": "not_run", "node": None, "message": start_checks.NOT_RUN}]
        status, document = run(blocked=False)
        self.assertEqual((status, document["result"]["service_id"]), (0, SERVICE_ID))
        self.assertEqual(document["result"]["checks"], expected)
        status, document = run(blocked=True)
        self.assertEqual(status, 1)
        self.assertEqual(document["error"]["checks"], expected)
        self.assertEqual([record["blocker"] for record in document["error"]["details"]], ["memory_insufficient"])

    def test_every_start_failure_carries_its_checks(self):
        # A failure without blocker records, such as image staging, keeps its code and adds its checks.
        def staging_failed(command, env, cwd):
            Path(env["PULSAR_START_CHECKS_FILE"]).write_text(
                json.dumps({"expected": ["recipe"]}) + "\n"
                + json.dumps({"id": "recipe", "outcome": "pass", "node": None, "message": "parsed"}) + "\n")
            return type("Completed", (), {"returncode": 1, "stdout": "", "stderr": "error: pulling failed\n"})()
        output = io.StringIO()
        with patch.object(public_cli, "run_command", side_effect=staging_failed), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            status = public_cli.main(["start", SPEC, "--json"])
        error = json.loads(output.getvalue())["error"]
        self.assertEqual((status, error["code"]), (1, "prerequisite_failed"))
        self.assertEqual(error["checks"], [{"id": "recipe", "outcome": "pass", "node": None, "message": "parsed"}])
        self.assertEqual(error["details"][0]["field"], "$")

        # Stopped before the checks began: an empty list.
        def refused(command, env, cwd):
            return type("Completed", (), {"returncode": 1, "stdout": "", "stderr": "error: no spec\n"})()
        output = io.StringIO()
        with patch.object(public_cli, "run_command", side_effect=refused), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            public_cli.main(["start", SPEC, "--json"])
        self.assertEqual(json.loads(output.getvalue())["error"]["checks"], [])


if __name__ == "__main__":
    unittest.main()
