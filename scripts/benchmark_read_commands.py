#!/usr/bin/env python3
"""Measure how long the read commands of ./pulsar take on this cluster.

    python3 scripts/benchmark_read_commands.py
    python3 scripts/benchmark_read_commands.py --status-spec SPEC_ID --save FILE

It runs each command many times and reports the median and the spread, then
runs it a few more times with the timing trace (scripts/trace_timing.py) to
show where the time goes. The traced runs are never part of the medians.
Each command starts with no benchmark connection open. On enrolled nodes
the references also time an empty command on an open connection. They
sample the resident memory of its idle master and the node's session process.

What the commands do here:
  models list, Home     read local files only
  inventory             Docker and the GPU query on every confirmed node
  model files, budget   a Python program on every confirmed node
  doctor                every confirmed node, Docker, the local API port, and
                        a Hugging Face login check from each node
  status SPEC_ID        Docker and saved file fingerprints on the serving nodes
  references            an empty command and an empty Python program on this
                        node and over SSH on every other confirmed node

No service is started or stopped, no file is copied or downloaded, and no record changes. Two
commands save what they saw for the menu, and two take the model library's
shared lock; both go to a private temporary directory instead, so a start or a
preparation neither waits for this script nor delays it. status can hash every
model file, and record that, when a saved fingerprint no longer matches. The
script asks for a preview first and leaves status out unless the fingerprints
match.

Results hold times, counts and exit statuses. They never hold a host name, an
address, a path or a command's output.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import platform
import pty
import re
import select
import signal
import stat
import statistics
import struct
import subprocess
import sys
import tempfile
import termios
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import ssh_control, trace_timing  # noqa: E402

KIND = "pulsar-read-benchmark"
# Where each redirected file goes, by the setting that names it. lib.sh loads
# .env over the process environment, so the values are checked before a run.
REDIRECTED = {ssh_control.BENCHMARK_DIR: "ssh",
              "PULSAR_SERVICE_INVENTORY_FILE": "service-inventory.json",
              "PULSAR_STORAGE_BUDGET_FILE": "storage-budget.json",
              "PULSAR_MODEL_LIBRARY_LOCK_FILE": "lifecycle.lock",
              "_PULSAR_CATALOG_CACHE_DIR": "catalog-cache",
              "PULSAR_MODEL_LIBRARY_HOT_LOCK_FILE": "hot.lock"}
# Name, arguments of ./pulsar, and the exit statuses of a complete run. doctor
# exits 1 when it finds a problem, after the same checks.
COMMANDS = {"models-list": (["models", "list", "--json"], (0,)),
            "home": (None, (0,)),
            "inventory": (["inventory", "--json"], (0,)),
            "model-files": (["model", "files", "--json"], (0,)),
            "model-budget": (["model", "budget", "--json"], (0,)),
            "doctor": (["doctor", "--json"], (0, 1)),
            "status": (None, (0,))}
TITLES = {"home": "Home menu, until it is drawn", "status": "status SPEC_ID --json"}
RUN_LIMIT = 300  # seconds
STOP_LIMIT = 15
COLUMNS, ROWS = 120, 40


class BenchmarkError(ValueError):
    """The benchmark cannot run as asked."""


class Case:
    """One measured command and its samples in milliseconds."""

    def __init__(self, name: str, title: str, argv: list[str], *, accepted=(0,), pulsar=True, menu=False,
                 document=False, open_connection=None):
        self.name, self.title, self.argv, self.accepted = name, title, argv, accepted
        self.pulsar, self.menu, self.document = pulsar, menu, document
        self.open_connection = open_connection
        self.ssh_memory: list[dict] = []
        self.samples: list[float] = []
        self.traced: list[float] = []
        self.traces: list[dict] = []
        self.exits: dict[str, int] = {}
        self.failures: dict[str, int] = {}
        self.warm_up: float | None = None
        self.unanswered = 0


def group_exists(pid: int) -> bool:
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    return True


def stop(pid: int, ended) -> None:
    """End a command that this script started and its whole group; ENDED says when the command itself is gone."""
    # A second Ctrl-C must not leave the command behind: this takes at most twice STOP_LIMIT.
    asked: list[int] = []
    kept = {number: signal.signal(number, lambda received, _: asked.append(received))
            for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    gone = False
    try:
        for number in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(pid, number)
            except ProcessLookupError:
                pass
            limit = time.monotonic() + STOP_LIMIT
            while time.monotonic() < limit:
                gone = gone or ended()
                if gone and not group_exists(pid):  # A child can ignore SIGTERM and outlive the command.
                    return
                time.sleep(.05)
    finally:
        for number, handler in kept.items():
            signal.signal(number, handler)
        if asked:
            raise KeyboardInterrupt


def run_command(argv: list[str], env: dict[str, str], *, include_stderr=False) -> tuple[float, int | None, bytes]:
    """Milliseconds, exit status (None after the time limit) and stdout."""
    with tempfile.TemporaryFile() as output:
        start = time.perf_counter_ns()
        process = subprocess.Popen(argv, cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=output,
                                   stderr=subprocess.STDOUT if include_stderr else subprocess.DEVNULL,
                                   start_new_session=True)
        # Popen.wait(timeout=...) looks again only every few milliseconds, up to
        # 50, and would round every time up to one of those moments.
        code = None
        ended = os.pidfd_open(process.pid)
        try:
            finished = select.select([ended], [], [], RUN_LIMIT)[0]
            elapsed = (time.perf_counter_ns() - start) / 1e6
            if finished:
                code = process.wait()
        finally:
            os.close(ended)
            # Over the time limit, or this script is interrupted: the command has
            # its own session, so the terminal's Ctrl-C does not reach it.
            if code is None:
                stop(process.pid, lambda: process.poll() is not None)
        output.seek(0)
        return elapsed, code, output.read()


ANSI = re.compile(rb"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
# What a terminal answers when Gum asks for its background color and cursor.
REPLIES = ((b"\x1b]11;?\x1b\\", b"\x1b]11;rgb:0000/0000/0000\x1b\\"), (b"\x1b[6n", b"\x1b[1;1R"))


def run_menu(argv: list[str], env: dict[str, str]) -> tuple[float, int | None, bytes]:
    """Milliseconds until Home shows its last row, Exit; then Esc leaves it."""
    env = {**env, "TERM": "xterm-256color", "COLUMNS": str(COLUMNS), "LINES": str(ROWS)}
    start = time.perf_counter_ns()
    pid, master = pty.fork()
    if pid == 0:
        try:
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLUMNS, 0, 0))
            os.chdir(ROOT)
            os.execve(argv[0], argv, env)
        finally:
            os._exit(127)
    seen = b""
    answered = 0
    drawn = None
    status = None
    deadline = time.monotonic() + RUN_LIMIT
    try:
        while status is None and time.monotonic() < deadline:
            if select.select([master], [], [], .05)[0]:
                try:
                    chunk = os.read(master, 65536)
                except OSError:  # The menu closed its terminal.
                    chunk = b""
                if chunk:
                    seen += chunk
                    for query, reply in REPLIES:
                        position = seen.find(query, answered)
                        if position >= 0:
                            os.write(master, reply)
                            answered = position + len(query)
                    if drawn is None and re.search(rb"(?m)^\W*Exit\b", ANSI.sub(b"", seen)):
                        drawn = (time.perf_counter_ns() - start) / 1e6
                        os.write(master, b"\x1b")
                else:
                    time.sleep(.01)
            done, status_word = os.waitpid(pid, os.WNOHANG)
            if done:
                status = os.waitstatus_to_exitcode(status_word)
    finally:
        if status is None:
            stop(pid, lambda: os.waitpid(pid, os.WNOHANG)[0] != 0)
        os.close(master)
    if drawn is None:
        return (time.perf_counter_ns() - start) / 1e6, None if status is None else status or 1, b""
    return drawn, status, b""


def lib_values(env: dict[str, str]) -> dict:
    """What ./pulsar commands see: settings after .env, and the SSH command per remote node."""
    script = r'''. "$1/scripts/lib.sh" >/dev/null || exit 1
shift
for name in "$@"; do printf 'setting\0%s\0%s\0\0' "$name" "${!name-}"; done
printf 'setting\0library\0%s\0\0' "$PULSAR_MODEL_LIBRARY_DIR"
if load_cluster_topology >/dev/null 2>&1; then
  printf 'nodes\0%s\0\0' "$CLUSTER_TOPOLOGY_COUNT"
  for ((rank=1; rank<CLUSTER_TOPOLOGY_COUNT; rank++)); do
    SSH_NODE_COMMAND=()
    ssh_node_command "$rank" >/dev/null 2>&1 || exit 1
    printf 'ssh'; printf '\0%s' "${SSH_NODE_COMMAND[@]}"; printf '\0\0'
  done
fi'''
    result = subprocess.run(["bash", "-c", script, "benchmark", str(ROOT), *REDIRECTED], cwd=ROOT, env=env,
                            stdin=subprocess.DEVNULL, capture_output=True)
    if result.returncode:
        raise BenchmarkError("the settings of this checkout cannot be loaded; run ./pulsar doctor to see why")
    values: dict = {"settings": {}, "nodes": 0, "ssh": []}
    fields = result.stdout.decode().split("\0")
    # A setting may be empty, so its row has a fixed length; the others end at an empty field.
    index = 0
    while index < len(fields) - 1:
        kind = fields[index]
        if kind == "setting":
            values["settings"][fields[index + 1]] = fields[index + 2]
            index += 4
        elif kind == "nodes":
            values["nodes"] = int(fields[index + 1])
            index += 3
        else:
            row = []
            index += 1
            while fields[index]:
                row.append(fields[index])
                index += 1
            values["ssh"].append(row)
            index += 1
    return values


def methods(value) -> list[str]:
    """How each set of files in a prepared-set preview was verified."""
    if isinstance(value, dict):
        own = [str(value.get("method"))] if value.get("kind") == "pulsar-verification-stamp" else []
        return own + [name for item in value.values() for name in methods(item)]
    return [name for item in value for name in methods(item)] if isinstance(value, list) else []


def status_blocker(spec: str, library: str, env: dict[str, str], work: Path) -> str | None:
    """Why status cannot be measured without hashing or recording, or None."""
    located = subprocess.run([sys.executable, str(ROOT / "scripts/service_state.py"), "locate", "--state-root",
                              library, "--selected-spec-id", spec], cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                             capture_output=True)
    try:
        plan = json.loads(located.stdout) if located.returncode == 0 else None
        nodes = [row["node_id"] for row in plan["ranks"]]
        selected = plan["selected_spec"]
    except (ValueError, KeyError, TypeError):
        return "no service of this spec is recorded here"
    path = work / "selected-spec.json"
    path.write_text(json.dumps(selected))
    placement = ["--node", nodes[0]] if len(nodes) == 1 else ["--placement-nodes", ",".join(nodes)]
    _, code, output = run_command([str(ROOT / "pulsar"), "model", "info", spec, "--spec-file", str(path), "--plan",
                                   "--json", *placement], env)
    if code is None:
        return (f"the preview of its model files did not finish in {RUN_LIMIT} seconds; status would hash them. "
                "./pulsar model check records their fingerprints again")
    try:
        found = methods(json.loads(output)) if code == 0 else []
    except ValueError:
        found = []
    if not found:
        return "its model files could not be checked in a preview"
    if set(found) != {"metadata"}:
        return ("saved fingerprints of its model files no longer match, so status would hash the files and record "
                "that; ./pulsar model check does this once")
    return None


def menu_blocker() -> str | None:
    gum = ROOT / "third_party/gum/linux-arm64/gum"
    if platform.system() == "Linux" and platform.machine() == "aarch64" and os.access(gum, os.X_OK):
        return None
    return "the bundled Gum needs Linux arm64"


def build_cases(args, values: dict, env: dict[str, str], work: Path, skipped: dict[str, str]) -> list[Case]:
    chosen = args.only or [*COMMANDS, "references"]
    pulsar = str(ROOT / "pulsar")
    cases = []
    for name in COMMANDS:
        if name not in chosen:
            continue
        words, accepted = COMMANDS[name]
        if name == "home":
            reason = menu_blocker()
            if reason:
                skipped[name] = reason
            else:
                cases.append(Case(name, TITLES[name], [pulsar], accepted=accepted, menu=True))
            continue
        if name == "status":
            if not args.status_spec:
                skipped[name] = "name the spec of a running service with --status-spec"
                continue
            reason = status_blocker(args.status_spec, values["settings"]["library"], env, work)
            if reason:
                skipped[name] = reason
                continue
            words = ["status", args.status_spec, "--json"]
        elif not values["nodes"] and name not in ("models-list", "doctor"):
            skipped[name] = "this checkout has no saved cluster that it can use; see ./pulsar topology show"
            continue
        cases.append(Case(name, TITLES.get(name, " ".join(words)), [pulsar, *words], accepted=accepted,
                          document=True))
    if "references" in chosen:
        cases.append(Case("python", "python3 that does nothing", ["python3", "-c", "pass"], pulsar=False))
        cases.append(Case("lib", "bash that loads scripts/lib.sh",
                          ["bash", "-c", '. "$1/scripts/lib.sh"', "benchmark", str(ROOT)], pulsar=False))
        for number, command in enumerate(values["ssh"], 1):
            cases.append(Case(f"ssh-{number}", f"SSH to remote node {number}, empty command, new connection",
                              [*command, "true"], pulsar=False))
            if "ControlMaster=auto" in command:
                # Force failure if ssh would reconnect, as in measure-ssh-latency.sh.
                warm = [command[0], "-o", "ControlMaster=no", "-o", "ProxyCommand=false", *command[1:]]
                cases.append(Case(f"ssh-warm-{number}", f"SSH to remote node {number}, empty command, open connection",
                                  [*warm, "true"], pulsar=False, open_connection=command))
            cases.append(Case(f"ssh-python-{number}", f"SSH to remote node {number}, empty python3",
                              [*command, "python3 -c pass"], pulsar=False))
    return cases


def close_connections(directory: Path) -> None:
    """Only the private sockets inside this run's temporary directory."""
    if not directory.exists():
        return
    if not ssh_control._private(directory, os.geteuid()):
        raise BenchmarkError("the private SSH directory changed during the benchmark")
    for path in directory.iterdir():
        try:
            info = path.lstat()
        except FileNotFoundError:  # a master reached its idle limit
            continue
        if not (re.fullmatch(r"[0-9a-f]{40}", path.name) and stat.S_ISSOCK(info.st_mode)
                and info.st_uid == os.geteuid()):
            raise BenchmarkError("unexpected file in the benchmark SSH directory")
        try:
            subprocess.run(["/usr/bin/ssh", "-F", "none", "-S", str(path), "-O", "exit",
                            "-o", "ProxyCommand=false", "unused"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        except subprocess.TimeoutExpired as exc:
            raise BenchmarkError("a benchmark SSH master did not answer") from exc
        deadline = time.monotonic() + 5
        while path.exists():
            if time.monotonic() >= deadline:
                raise BenchmarkError("a benchmark SSH master did not close")
            time.sleep(.02)


# The parent of the login shell is the session process, not the node's
# listener. A missing or hidden reading is unknown, never zero.
SESSION_MEMORY = """case $(cat /proc/$PPID/comm) in
    sshd|sshd-session) awk '/^VmRSS:/ {print $2}' /proc/$PPID/status ;;
esac
exit 0"""


def open_connection(case: Case, env: dict) -> bool:
    """Prime the reference outside its timer. Measure the idle master after that channel closes."""
    command = case.open_connection
    _, code, output = run_command([*command, SESSION_MEMORY], env)
    if code != 0:
        return False
    _, code, reply = run_command([command[0], "-O", "check", *command[1:]], env, include_stderr=True)
    if code != 0:
        return False
    master = None
    if pid := re.search(rb"pid=(\d+)", reply):
        try:
            status = Path(f"/proc/{int(pid[1])}/status").read_text()
        except (FileNotFoundError, PermissionError):
            status = ""
        if found := re.search(r"^VmRSS:\s+(\d+)", status, re.MULTILINE):
            master = int(found[1])
    session = int(output) if re.fullmatch(rb"\d{1,12}\s*", output) else None
    case.ssh_memory.append({"idle_master_kib": master, "sshd_session_kib": session})
    return True


def unanswered_nodes(output: bytes) -> int:
    """Confirmed nodes that an inventory could not read."""
    nodes = json.loads(output).get("nodes")
    rows = nodes.values() if isinstance(nodes, dict) else nodes if isinstance(nodes, list) else []
    return sum(isinstance(row, dict) and row.get("probe_status") not in (None, "ok", "unset") for row in rows)


def measure(case: Case, env: dict[str, str], trace: Path | None = None) -> float:
    """One run; its time is kept only when the command did all its work. TRACE is a new file for this run."""
    if case.menu:
        # Home reads the saved records, and writes none: it needs the real ones.
        saved = set(REDIRECTED) - {ssh_control.BENCHMARK_DIR, "_PULSAR_CATALOG_CACHE_DIR"}
        env = {name: value for name, value in env.items() if name not in saved}
        env.update({name: os.environ[name] for name in saved if name in os.environ})
    if trace is not None:
        env = {**env, "PULSAR_TRACE_TIMING": str(trace)}
    if case.open_connection and not open_connection(case, env):
        problem = "shared connection unavailable"
        case.failures[problem] = case.failures.get(problem, 0) + 1
        return 0
    elapsed, code, output = (run_menu if case.menu else run_command)(case.argv, env)
    outcome = "time limit" if code is None else f"exit {code}"
    case.exits[outcome] = case.exits.get(outcome, 0) + 1
    problem = None if code in case.accepted else outcome
    if problem is None and case.document:
        try:
            if not isinstance(json.loads(output), (dict, list)):
                raise ValueError
            if case.name == "inventory":
                case.unanswered = max(case.unanswered, unanswered_nodes(output))
            # status exits 0 too when it could not observe the service and showed the inventory instead.
            if case.name == "status" and json.loads(output)["result"]["verified"] is not True:
                problem = "service not verified"
        except (ValueError, KeyError, TypeError):
            problem = "incomplete JSON"
    if problem:
        case.failures[problem] = case.failures.get(problem, 0) + 1
    elif trace is None:
        case.samples.append(elapsed)
    else:
        # The trace is written shortly after the command ends.
        limit = time.monotonic() + 5
        while not (runs := finished_traces(trace)) and time.monotonic() < limit:
            time.sleep(.02)
        if runs:
            case.traced.append(elapsed)
            case.traces.append(runs[-1])
    return elapsed


def finished_traces(path: Path) -> list[dict]:
    try:
        return trace_timing.read_traces(path)
    except trace_timing.TraceError:
        return []


def spread(samples: list[float]) -> dict | None:
    if not samples:
        return None
    low, _, high = statistics.quantiles(samples, n=4, method="inclusive") if len(samples) > 1 else [samples[0]] * 3
    return {"runs": len(samples), "median_ms": round(statistics.median(samples), 1), "quartile_1_ms": round(low, 1),
            "quartile_3_ms": round(high, 1), "min_ms": round(min(samples), 1), "max_ms": round(max(samples), 1)}


def breakdown(traces: list[dict]) -> dict | None:
    """The median of each stage over the traced runs."""
    if not traces:
        return None
    stages = {name: round(statistics.median(run["elapsed_share_ms"].get(name, 0) for run in traces), 1)
              for name in trace_timing.SHARE_ORDER}
    counts = {name: statistics.median_high(run["stages"].get(name, {}).get("count", 0) for run in traces)
              for name in dict.fromkeys(trace_timing.TOOLS.values())}
    hashing = max(run["node_programs"]["hash_bytes"] for run in traces)
    return {"elapsed_share_ms": stages, "calls": counts, "hash_bytes": hashing,
            "node_work_ms": round(statistics.median(run["node_programs"]["work_ms"] for run in traces), 1),
            "untraced_programs": sorted({name for run in traces for name in run["untraced_programs"]})}


def machine() -> dict:
    memory = None
    try:
        found = re.search(r"MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text())
        memory = round(int(found[1]) / 1024 ** 2, 1) if found else None
    except OSError:
        pass
    commit = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True)
    changed = subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain", "--untracked-files=no"],
                             capture_output=True, text=True)
    return {"stack_commit": commit.stdout.strip() or None, "stack_changed": bool(changed.stdout.strip()),
            "system": platform.system(), "architecture": platform.machine(),
            "python_version": platform.python_version(), "cpus": os.cpu_count(),
            "load_average": round(os.getloadavg()[0], 2), "memory_available_gib": memory}


def document(cases: list[Case], skipped: dict[str, str], values: dict, args, started: str, before: dict) -> dict:
    rows = []
    for case in cases:
        traced = spread(case.traced)
        plain = spread(case.samples)
        rows.append({"name": case.name, "title": case.title, "result": plain,
                     "samples_ms": [round(value, 1) for value in case.samples],
                     "warm_up_ms": None if case.warm_up is None else round(case.warm_up, 1),
                     "exits": case.exits, "failures": case.failures,
                     **({"ssh_memory": case.ssh_memory} if case.open_connection else {}),
                     "traced": traced and {**traced, **breakdown(case.traces),
                                           "added_by_trace_ms": plain and round(
                                               traced["median_ms"] - plain["median_ms"], 1)}})
    return {"schema_version": 1, "kind": KIND, "started_at": started, "runs": args.runs,
            "traced_runs": args.traced_runs, "confirmed_nodes": values["nodes"],
            "nodes_without_answer": max((case.unanswered for case in cases), default=0),
            "before": before, "load_average_after": round(os.getloadavg()[0], 2),
            "commands": rows, "not_measured": skipped}


def duration(milliseconds: float) -> str:
    return f"{milliseconds:.0f} ms" if milliseconds < 10000 else f"{milliseconds / 1000:.1f} s"


def render(result: dict) -> None:
    from scripts.terminal_format import TerminalWriter
    out = TerminalWriter()
    out.emit(f"Read commands, {result['runs']} runs each on {result['confirmed_nodes']} confirmed nodes",
             role="heading")
    for row in result["commands"]:
        out.blank()
        out.emit(row["title"], role="term")
        found = row["result"]
        if found:
            out.emit(f"median {duration(found['median_ms'])}; middle half {duration(found['quartile_1_ms'])} to "
                     f"{duration(found['quartile_3_ms'])}; all {duration(found['min_ms'])} to "
                     f"{duration(found['max_ms'])}", "  ", "    ")
        else:
            out.emit("no complete run", "  ", "    ", role="fail")
        if row["failures"]:
            what = ", ".join(f"{count} × {name}" for name, count in row["failures"].items())
            out.emit(f"left out of the times: {what}", "  ", "    ", role="warn")
        if "ssh_memory" in row:
            for name, label in (("idle_master_kib", "Idle SSH master on controller"),
                                ("sshd_session_kib", "SSH session on node")):
                readings = [value[name] for value in row["ssh_memory"] if value[name] is not None]
                amount = f"up to {max(readings)} KiB resident" if readings else "memory unknown"
                out.emit(f"{label}, {amount} ({len(readings)} readings)", "  ", "    ")
        traced = row["traced"]
        if traced:
            parts = [f"{trace_timing.STAGE_LABELS[name]} {duration(value)}"
                     for name, value in traced["elapsed_share_ms"].items() if value >= .5]
            calls = [f"{count} {name.replace('_', ' ')}" for name, count in traced["calls"].items() if count]
            whole = "where it goes, with leaving the menu: " if row["name"] == "home" else "where it goes: "
            out.emit(whole + "; ".join(parts), "  ", "    ")
            out.emit(f"started: {', '.join(calls)}", "  ", "    ")
            if traced["added_by_trace_ms"] is not None:
                out.emit(f"the trace added {duration(traced['added_by_trace_ms'])} to its {traced['runs']} runs",
                         "  ", "    ")
            if traced["hash_bytes"]:
                out.emit(f"hashed {traced['hash_bytes']} bytes, so this is not the usual time", "  ", "    ",
                         role="warn")
            if traced["untraced_programs"]:
                out.emit(f"the trace did not see {', '.join(traced['untraced_programs'])}: a setting replaces it",
                         "  ", "    ", role="warn")
    if result["not_measured"]:
        out.blank()
        out.emit("Not measured", role="heading")
        for name, reason in result["not_measured"].items():
            out.emit(f"{name}: {reason}", "  ", "    ")
    if result["nodes_without_answer"]:
        out.blank()
        out.emit(f"{result['nodes_without_answer']} confirmed nodes did not answer. The times include waiting for "
                 "them and are not a baseline.", role="warn")


def parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--runs", type=int, default=10, help="measured runs of each command (default 10)")
    parser.add_argument("--traced-runs", type=int, default=3,
                        help="further runs with the timing trace (default 3; 0 for none)")
    parser.add_argument("--only", action="append", choices=[*COMMANDS, "references"], metavar="NAME",
                        help=f"measure only this; repeat for more: {', '.join([*COMMANDS, 'references'])}")
    parser.add_argument("--status-spec", metavar="SPEC_ID", help="the complete spec ID of a running service")
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    parser.add_argument("--save", type=Path, metavar="FILE", help="also write the JSON result to a new file")
    args = parser.parse_args(argv)
    if args.runs < 1 or args.traced_runs < 0:
        parser.error("--runs must be at least 1 and --traced-runs at least 0")
    if args.status_spec and not re.fullmatch(r"[0-9a-f]{64}", args.status_spec):
        parser.error("--status-spec needs the complete 64-character spec ID")
    return args


def benchmark(args: argparse.Namespace, work: Path) -> dict:
    env = {key: value for key, value in os.environ.items() if key != "PULSAR_TRACE_TIMING"}
    env.update({name: str(work / file) for name, file in REDIRECTED.items()}, PYTHONDONTWRITEBYTECODE="1")
    sockets = work / REDIRECTED[ssh_control.BENCHMARK_DIR]
    try:
        return run_cases(args, work, env, sockets)
    finally:
        close_connections(sockets)


def run_cases(args: argparse.Namespace, work: Path, env: dict, sockets: Path) -> dict:
    values = lib_values(env)
    lost = [name for name in REDIRECTED if values["settings"].get(name) != env[name]]
    if lost:
        raise BenchmarkError(f"this checkout's .env sets {', '.join(lost)}, so the commands would change that file; "
                             "take it out of .env for the measurement")
    skipped: dict[str, str] = {}

    def say(text: str) -> None:
        print(text, file=sys.stderr, flush=True)

    say("checking what can be measured")
    cases = build_cases(args, values, env, work, skipped)
    started = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    before = machine()
    say(f"warm-up: one run of each of {len(cases)} commands")
    for case in cases:
        close_connections(sockets)
        case.warm_up = measure(case, env)
        case.ssh_memory.clear()
        case.samples.clear()
        case.exits.clear()
        case.failures.clear()
    traced = [case for case in cases if case.pulsar]
    seconds = (sum(case.warm_up for case in cases) * args.runs
               + sum(case.warm_up for case in traced) * args.traced_runs) / 1000
    say(f"about {max(1, round(seconds))} seconds left, from the warm-up")
    # One run of every command per round, so that a busy moment does not fall on one command.
    for number in range(args.runs):
        for case in cases:
            close_connections(sockets)
            measure(case, env)
        say(f"round {number + 1} of {args.runs} done")
    for number in range(args.traced_runs):
        for case in traced:
            close_connections(sockets)
            measure(case, env, work / f"trace-{number}-{case.name}.jsonl")
        say(f"traced round {number + 1} of {args.traced_runs} done")
    return document(cases, skipped, values, args, started, before)


def interrupted(*_) -> None:
    raise KeyboardInterrupt


def main(argv: list[str] | None = None) -> int:
    args = parse(argv)
    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, interrupted)
    saved = None
    try:
        if args.save:
            saved = os.open(args.save, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        # Resolve only the system root before creating the private directory.
        # Catalog receipts and SSH sockets reject links in redirected paths.
        with tempfile.TemporaryDirectory(dir=ssh_control.benchmark_root(), prefix="pulsar-benchmark.") as work:
            result = benchmark(args, Path(work))
    except (BenchmarkError, OSError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) else exc
        print(f"error: {reason}", file=sys.stderr)
        if saved is not None:
            os.close(saved)
            args.save.unlink()
        return 2
    except KeyboardInterrupt:
        print("stopped; nothing was saved", file=sys.stderr)
        if saved is not None:
            os.close(saved)
            args.save.unlink()
        return 130
    text = json.dumps(result, indent=2) + "\n"
    if saved is not None:
        with os.fdopen(saved, "w") as stream:
            stream.write(text)
    if args.json:
        sys.stdout.write(text)
    else:
        render(result)
    return 0 if all(row["result"] and not row["failures"] for row in result["commands"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
