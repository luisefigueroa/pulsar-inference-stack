#!/usr/bin/env python3
"""Record where the time of one ./pulsar command goes, and report it.

    PULSAR_TRACE_TIMING=/absolute/file.jsonl ./pulsar inventory --json
    python3 scripts/trace_timing.py report /absolute/file.jsonl

The trace is off unless PULSAR_TRACE_TIMING names a file. ./pulsar then starts
one collector beside the command and puts the directories below
scripts/trace-shims first in PATH: each holds scripts/trace-shim.sh under one
traced program's name. A shim reports its process ID through a private pipe and
becomes the program, so each process keeps its ID, parent, descriptors, signals
and exit status. A program that outlives the command keeps these directories in
PATH; once the pipe is gone, a shim only becomes the program. The collector is
not the command's parent; it waits on process descriptors and stamps every time
with its own clock. Nothing is printed: the records go only to the named file,
shortly after the command ends.

What a record names is limited to words fixed in this file and to the modules
and scripts of this checkout. A node is a number, in the order of the first
call to it. Addresses, host names, arguments and other paths are never written.

Not visible here: programs other than TOOLS, programs that a node starts, and
the hashing inside a copy stream. A node program that runs under the
controller's supervision reports its own working and hashing time
(model_library/node_timing.py).
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets
import select
import shutil
import signal
import stat
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
SHIMS = ROOT / "scripts/trace-shims"
KIND = "pulsar-timing-trace"
SCHEMA_VERSION = 1
# The program each stage is made of.
TOOLS = {"ssh": "node_call", "rsync": "copy", "docker": "docker", "nvidia-smi": "gpu_query", "curl": "http",
         "python3": "python", "bash": "shell"}
# At each moment the elapsed time belongs to a program that waits for no other
# traced program. When several such programs run beside each other, it belongs
# to the first of their stages in this order.
SHARE_ORDER = ("copy", "node_call", "docker", "gpu_query", "http", "python", "shell")
STAGE_LABELS = {"node_call": "Node calls (ssh)", "copy": "Copies (rsync)", "docker": "Docker on this node",
                "gpu_query": "GPU queries", "http": "HTTP requests (curl)", "python": "Python programs",
                "shell": "Shell scripts and the programs they run untraced"}
DOCKER_WORDS = frozenset("ps inspect info version run rm stop start kill logs top load save pull tag create exec "
                         "image container context ls images".split())
COMMANDS = frozenset("start stop status model models logs flare image observe resources policy evidence privacy "
                     "selftest contribution memory guarded gum wizard inventory doctor contract mcp spec release "
                     "topology ssh-trust configure help".split())
SUBCOMMANDS = frozenset("list show files menu acquire prepare info check move restore archive pin unpin purge remove "
                        "budget create verify detect setup configure forget enroll run reconcile stage "
                        "archive-root".split())
PACKAGES = ("scripts", "model_library", "release_spec", "serving_guard", "mcp_server", "cluster")
# Settings that name another program than the one the trace can see.
OVERRIDES = {"PULSAR_SSH": "ssh", "INVENTORY_SSH": "ssh", "PULSAR_DOCKER": "docker", "INVENTORY_DOCKER": "docker",
             "PULSAR_NVIDIA_SMI": "nvidia-smi", "INVENTORY_NVIDIA_SMI": "nvidia-smi", "PULSAR_RSYNC": "rsync",
             "PULSAR_NODE_PYTHON": "python3"}


class TraceError(ValueError):
    """The trace cannot be written or read as asked."""


def command_label(argv: list[str]) -> str:
    """The command's own words, without IDs, names or paths."""
    if not argv:
        return "menu"
    if argv[0] not in COMMANDS:
        return "other"
    words = [argv[0]]
    for word in argv[1:]:
        if word not in SUBCOMMANDS or len(words) == 3:
            break
        words.append(word)
    return " ".join(words)


def program_label(detail: str) -> str:
    """A module or script of this checkout, or a fixed word."""
    if detail in ("-c", "-"):
        return {"-c": "inline", "-": "stdin"}[detail]
    if detail.startswith("-m "):
        parts = detail[3:].split(".")
        relative = Path(*parts)
        if parts[0] in PACKAGES and all(part.isidentifier() for part in parts):
            if (ROOT / relative).with_suffix(".py").is_file():
                return ".".join(parts)
        return "other"
    if not detail or detail == "?":
        return "other"
    path = Path(os.path.normpath(detail))
    try:
        relative = path.relative_to(ROOT) if path.is_absolute() else path
    except ValueError:
        return "other"
    if len(relative.parts) == 2 and relative.parts[0] in PACKAGES and (ROOT / relative).is_file():
        return f"{relative.parts[0]}/{relative.name}"
    return "other"


def docker_label(detail: str) -> str:
    words = detail.split()
    if not words or words[0] not in DOCKER_WORDS:
        return "other"
    if words[0] in ("image", "container", "context") and len(words) == 2 and words[1] in DOCKER_WORDS:
        return " ".join(words)
    return words[0]


def untraced_tools(environ: dict[str, str], env_file: Path) -> list[str]:
    """Programs that a setting replaces by another file, which the shims do not see."""
    values = {name: environ[name] for name in OVERRIDES if environ.get(name)}
    try:
        for line in env_file.read_text(errors="replace").splitlines():
            found = re.match(r"\s*(?:export\s+)?(\w+)=[\"']?([^\"'\s]*)", line)
            if found and found[1] in OVERRIDES and found[2]:
                values[found[1]] = found[2]
    except OSError:
        pass
    return sorted({OVERRIDES[name] for name, value in values.items() if value != OVERRIDES[name]})


def open_output(value: str) -> int:
    """The trace file, for appending: a new file or one that holds only traces."""
    if not os.path.isabs(value):
        raise TraceError("PULSAR_TRACE_TIMING must be the absolute path of a file for the timing trace; "
                         "unset it to run without a trace")
    try:
        descriptor = os.open(value, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError as exc:
        raise TraceError(f"the file that PULSAR_TRACE_TIMING names cannot be opened: {exc.strerror}") from exc
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode):
        os.close(descriptor)
        raise TraceError("PULSAR_TRACE_TIMING must name a regular file")
    if info.st_size:
        first = os.pread(descriptor, 65536, 0).split(b"\n", 1)[0]
        try:
            document = json.loads(first)
        except ValueError:
            document = None
        if not isinstance(document, dict) or document.get("kind") != KIND:
            os.close(descriptor)
            raise TraceError("the file that PULSAR_TRACE_TIMING names holds something other than timing traces; "
                             "name a new file")
    return descriptor


class Call:
    """One traced program from its start to its end, in nanoseconds."""
    __slots__ = ("stage", "name", "target", "start", "end", "node", "process", "parent")

    def __init__(self, stage: str, name: str, target: int | None, start: int, process: int, parent: int | None):
        self.stage, self.name, self.target, self.start = stage, name, target, start
        # Numbers of the process that ran it and of the nearest traced process above.
        self.process, self.parent = process, parent
        self.end: int | None = None
        self.node: tuple[int, int, int, int] | None = None


class Trace:
    """What the shims and node programs reported; no process or file work."""

    def __init__(self, command: str):
        self.command = command
        self.calls: list[Call] = []
        self.latest: dict[int, Call] = {}
        self.reports: list[tuple[int, int, int, int]] = []
        self.targets: dict[str, int] = {}
        self.start: int | None = None
        self.end: int | None = None

    def begin(self, pid: int, now: int) -> None:
        self.start = now
        self.started_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        call = Call("shell", "pulsar", None, now, 0, None)
        self.calls.append(call)
        self.latest[pid] = call

    def running(self, pid: int) -> bool:
        return pid in self.latest and self.latest[pid].end is None

    def program(self, pid: int, parent: int | None, tool: str, detail: str, now: int) -> bool:
        """PID became TOOL; True when PID was not being followed yet. PARENT is a running PID or None."""
        if tool not in TOOLS or self.start is None:
            return False
        target = None
        if tool == "ssh":
            name = "ssh"
            # The shim writes `?` for a destination it cannot pass on: which node that is stays unknown.
            target = self.targets.setdefault(detail, len(self.targets) + 1) if detail not in ("", "?") else None
        elif tool == "docker":
            name = docker_label(detail)
        elif tool in ("python3", "bash"):
            name = program_label(detail)
        else:
            name = tool
        followed = self.running(pid)
        if followed:  # exec: the same process now runs another program.
            previous = self.latest[pid]
            previous.end = now
            process, above = previous.process, previous.parent
        else:
            process, above = len(self.calls), self.latest[parent].process if parent is not None else None
        stage = TOOLS[tool]
        if tool == "ssh" and parent is not None and self.latest[parent].stage == "copy":
            stage = "copy"  # The connection that rsync opened carries the copy.
        call = Call(stage, name, target, now, process, above)
        self.calls.append(call)
        self.latest[pid] = call
        return not followed

    def ended(self, pid: int, now: int) -> None:
        call = self.latest.get(pid)
        if call is not None and call.end is None:
            call.end = now

    def node_report(self, pid: int, values: list[int]) -> None:
        if len(values) == 4:
            self.reports.append(tuple(values))
            if pid in self.latest:
                self.latest[pid].node = tuple(values)

    def records(self, untraced: list[str]) -> list[dict]:
        end = self.end
        trace_id = secrets.token_hex(8)
        unfinished = sum(call.end is None for call in self.calls)
        spans = [(call.start, end if call.end is None else min(call.end, end)) for call in self.calls]
        shares, own = elapsed_shares([(call.stage, call.process, call.parent, *span)
                                      for call, span in zip(self.calls, spans)], self.start, end)
        stages: dict[str, dict] = {}
        for stage, start, stop in ((call.stage, *span) for call, span in zip(self.calls, spans)):
            entry = stages.setdefault(stage, {"count": 0, "total_ms": 0, "longest_ms": 0})
            entry["count"] += 1
            entry["total_ms"] += stop - start
            entry["longest_ms"] = max(entry["longest_ms"], stop - start)
        for entry in stages.values():
            entry.update(total_ms=milliseconds(entry["total_ms"]), longest_ms=milliseconds(entry["longest_ms"]))
        run = {"kind": KIND, "schema_version": SCHEMA_VERSION, "record": "run", "trace_id": trace_id,
               "started_at": self.started_at, "command": self.command, "elapsed_ms": milliseconds(end - self.start),
               "elapsed_share_ms": {name: milliseconds(value) for name, value in shares.items()},
               "stages": stages, "programs_traced": len(self.calls) - 1, "nodes_called": len(self.targets),
               "node_programs": {"reported": len(self.reports), "work_ms": milliseconds(sum(row[0] for row in self.reports)),
                                 "hash_ms": milliseconds(sum(row[1] for row in self.reports)),
                                 "hash_bytes": sum(row[2] for row in self.reports),
                                 "hash_files": sum(row[3] for row in self.reports)},
               "untraced_programs": untraced, "unfinished": unfinished}
        rows = [run]
        for number, (call, (start, stop)) in enumerate(zip(self.calls, spans)):
            row = {"kind": KIND, "schema_version": SCHEMA_VERSION, "record": "call", "trace_id": trace_id,
                   "number": number, "stage": call.stage, "name": call.name,
                   "start_ms": milliseconds(start - self.start), "duration_ms": milliseconds(stop - start),
                   "own_ms": milliseconds(own[number])}
            if call.target is not None:
                row["node"] = call.target
            if call.end is None:
                row["unfinished"] = True
            if call.node:
                row.update(node_work_ms=milliseconds(call.node[0]), hash_ms=milliseconds(call.node[1]),
                           hash_bytes=call.node[2], hash_files=call.node[3])
            rows.append(row)
        return rows


def milliseconds(nanoseconds: int) -> float:
    return round(nanoseconds / 1e6, 3)


def elapsed_shares(calls: list[tuple[str, int, int | None, int, int]], start: int,
                   end: int) -> tuple[dict[str, int], list[int]]:
    """Divide START..END among the stages, and give each call its own time.

    A call is (stage, process, parent process, start, end). Its own time is the
    time in which no traced program below it ran. The shares add up to
    END - START: each moment counts once, for the first stage in SHARE_ORDER
    among the calls that are in their own time.
    """
    begins: dict[int, list[int]] = {}
    ends: dict[int, list[int]] = {}
    for number, (_, _, _, begin, stop) in enumerate(calls):
        if stop > begin:
            begins.setdefault(begin, []).append(number)
            ends.setdefault(stop, []).append(number)
    shares = dict.fromkeys(SHARE_ORDER, 0)
    own = [0] * len(calls)
    running: set[int] = set()
    moments = sorted({start, end, *begins, *ends})
    for moment, following in zip(moments, moments[1:]):
        running.difference_update(ends.get(moment, ()))
        running.update(begins.get(moment, ()))
        waiting = {calls[number][2] for number in running}
        working = [number for number in running if calls[number][1] not in waiting]
        for number in working:
            own[number] += following - moment
        stages = {calls[number][0] for number in working}
        if start <= moment < end:
            shares[next((stage for stage in SHARE_ORDER if stage in stages), "shell")] += following - moment
    return shares, own


def traced_parent(trace: Trace, pid: int) -> int | None:
    """PID, or the nearest process above it, that runs a traced program: subshells are not traced."""
    for _ in range(64):
        if trace.running(pid):
            return pid
        try:
            # The second field is a name in parentheses and may hold anything.
            pid = int(Path(f"/proc/{pid}/stat").read_text(errors="replace").rpartition(")")[2].split()[1])
        except (OSError, ValueError, IndexError):
            return None
        if pid <= 1:
            return None
    return None


def follow(trace: Trace, events: int, root: int, root_process: int) -> None:
    """Collect until the command ends, and shortly after it for what still runs."""
    followed = {root: root_process}
    by_descriptor = {root_process: root}
    poller = select.poll()
    poller.register(events, select.POLLIN)
    poller.register(root_process, select.POLLIN)
    partial = b""

    def read_events() -> None:
        nonlocal partial
        while True:
            try:
                data = os.read(events, 65536)
            except BlockingIOError:
                return
            now = time.monotonic_ns()
            *lines, partial = (partial + data).split(b"\n")
            for line in lines:
                receive(line.decode("ascii", "replace"), now)

    def receive(line: str, now: int) -> None:
        fields = line.split(" ", 4)
        if len(fields) < 2 or not fields[1].isdigit():
            return
        pid = int(fields[1])
        if fields[0] == "R" and pid == root:
            trace.begin(pid, now)
        elif fields[0] == "X" and len(fields) == 5 and fields[2].isdigit():
            if trace.end is not None:  # Started after the command ended: not part of it.
                return
            parent = None if trace.running(pid) else traced_parent(trace, int(fields[2]))
            if trace.program(pid, parent, fields[3], fields[4], now) and pid not in followed:
                try:
                    descriptor = os.pidfd_open(pid)
                except OSError:  # It already ended.
                    trace.ended(pid, now)
                    return
                followed[pid] = descriptor
                by_descriptor[descriptor] = pid
                poller.register(descriptor, select.POLLIN)
        elif fields[0] == "N":
            values = " ".join(fields[2:]).split()
            if all(value.isdigit() for value in values):
                trace.node_report(pid, [int(value) for value in values])

    grace = None
    while True:
        ready = poller.poll(None if grace is None else max(0, (grace - time.monotonic_ns()) / 1e6))
        # Reports first: a program that just ended has already written its line.
        # Its end is stamped after that, so no program ends before it starts.
        read_events()
        now = time.monotonic_ns()
        for descriptor, _ in ready:
            pid = by_descriptor.get(descriptor)
            if pid is None:
                continue
            poller.unregister(descriptor)
            os.close(descriptor)
            del followed[pid], by_descriptor[descriptor]
            trace.ended(pid, now)
            if pid == root:
                trace.end = now
                grace = now + 1_000_000_000
        if grace is not None and (not followed or time.monotonic_ns() >= grace):
            return


def shim_directories() -> list[str]:
    """The directory of each installed program's shim. A missing program must still be reported missing."""
    found = [SHIMS / tool for tool in TOOLS if shutil.which(tool)]
    if ":" in str(SHIMS) or "\n" in str(SHIMS):
        raise TraceError("the timing trace needs a checkout without a colon in its path")
    if not all(os.access(directory / directory.name, os.X_OK) for directory in found):
        raise TraceError("the timing trace needs the links in scripts/trace-shims, and this checkout lacks them")
    return [str(directory) for directory in found]


def close_pipe(work: str, events: int) -> None:
    """Remove the trace's directory; no program that still reports waits or fails."""
    # Under its new name no shim finds the pipe, or makes a file in its place.
    ended = f"{work}.ended"
    os.rename(work, ended)
    # A shim that opened it before can wait for room: read until the last one closed it.
    reader = os.open(f"{ended}/events", os.O_RDONLY | os.O_NONBLOCK)
    os.close(events)
    os.set_blocking(reader, True)
    while os.read(reader, 65536):
        pass
    shutil.rmtree(ended, ignore_errors=True)


def collect(pid: int, argv: list[str]) -> int:
    """Start the collector for the command that process PID is about to run."""
    output = open_output(os.environ.get("PULSAR_TRACE_TIMING", ""))
    if not hasattr(os, "pidfd_open"):
        raise TraceError("the timing trace needs Linux and Python 3.9 or newer")
    try:
        root_process = os.pidfd_open(pid)
    except OSError as exc:
        raise TraceError(f"the timing trace cannot follow the command: {exc.strerror}") from exc
    shims = shim_directories()
    work = tempfile.mkdtemp(prefix="pulsar-trace.")
    try:
        if "\n" in work:
            raise TraceError("the timing trace needs a temporary directory without a line break in its path")
        os.mkfifo(f"{work}/events", 0o600)
        events = os.open(f"{work}/events", os.O_RDWR | os.O_NONBLOCK)
        untraced = untraced_tools(dict(os.environ), ROOT / ".env")
        if os.fork():
            print(work, ":".join(shims), sep="\n", flush=True)
            os._exit(0)
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    # A second fork: the command never has this process as a child to wait for.
    os.setsid()
    if os.fork():
        os._exit(0)
    for number in (signal.SIGINT, signal.SIGHUP):
        signal.signal(number, signal.SIG_IGN)
    os.chdir("/")
    keep = {output, root_process, events}
    null = os.open(os.devnull, os.O_RDWR)
    for descriptor in (0, 1, 2):
        if descriptor not in keep:
            os.dup2(null, descriptor)
    for name in os.listdir("/proc/self/fd"):
        if int(name) > 2 and int(name) not in keep:
            try:
                os.close(int(name))
            except OSError:
                pass
    try:
        trace = Trace(command_label(argv))
        follow(trace, events, pid, root_process)
        if trace.start is not None:
            payload = "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in trace.records(untraced))
            view = memoryview(payload.encode())
            while view:
                view = view[os.write(output, view):]
    finally:
        try:
            close_pipe(work, events)
        finally:
            os._exit(0)


def read_traces(path: Path) -> list[dict]:
    """Every run in a trace file, each with its `calls`."""
    runs: dict[str, dict] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise TraceError(f"the trace file cannot be read: {exc.strerror}") from exc
    for number, line in enumerate(lines, 1):
        try:
            row = json.loads(line)
            if row["kind"] != KIND or row["schema_version"] != SCHEMA_VERSION:
                raise ValueError
            if row["record"] == "run":
                runs[row["trace_id"]] = {**row, "calls": []}
            else:
                runs[row["trace_id"]]["calls"].append(row)
        except (ValueError, KeyError, TypeError) as exc:
            raise TraceError(f"line {number} is not a timing trace record") from exc
    if not runs:
        raise TraceError("the trace file holds no finished run; it is written shortly after the command ends")
    return list(runs.values())


def slowest(calls: list[dict], count: int = 8) -> list[dict]:
    """The own time of calls of one kind added together, the longest first."""
    groups: dict[tuple, dict] = {}
    for call in calls:
        key = (call["stage"], call["name"], call.get("node"))
        entry = groups.setdefault(key, {"stage": key[0], "name": key[1], "node": key[2], "count": 0,
                                        "own_ms": 0.0, "longest_ms": 0.0})
        entry["count"] += 1
        entry["own_ms"] = round(entry["own_ms"] + call["own_ms"], 3)
        entry["longest_ms"] = max(entry["longest_ms"], call["own_ms"])
    return sorted(groups.values(), key=lambda entry: -entry["own_ms"])[:count]


def render(run: dict, out) -> None:
    out.emit(f"{run['command']}  {run['elapsed_ms']:.1f} ms at {run['started_at']}", role="heading")
    for stage, value in run["elapsed_share_ms"].items():
        if not value and stage not in run["stages"]:
            continue
        entry = run["stages"].get(stage)
        calls = f"; {entry['count']} calls, longest {entry['longest_ms']:.1f} ms" if entry else ""
        share = 100 * value / run["elapsed_ms"] if run["elapsed_ms"] else 0
        out.emit(f"{value:10.1f} ms  {share:3.0f}%  {STAGE_LABELS[stage]}{calls}", subsequent_indent=" " * 21)
    node = run["node_programs"]
    if node["reported"]:
        out.emit(f"{node['reported']} supervised node programs report {node['work_ms']:.1f} ms of work in all, "
                 f"of which {node['hash_ms']:.1f} ms is hashing {node['hash_files']} files "
                 f"({node['hash_bytes']} bytes). Nodes that work at the same time each count.")
    out.emit("Longest, without the traced programs that each one waited for:")
    for entry in slowest(run["calls"]):
        place = f" to node {entry['node']}" if entry["node"] is not None else ""
        out.emit(f"{entry['own_ms']:10.1f} ms  {entry['count']:4d} × {entry['stage']} {entry['name']}{place}",
                 subsequent_indent=" " * 21)
    if run["untraced_programs"]:
        out.emit(f"Incomplete: a setting replaces {', '.join(run['untraced_programs'])}, which the trace did not "
                 "see. Their time is in other rows.", role="warn")
    if run["unfinished"]:
        out.emit(f"{run['unfinished']} programs were still running when the command ended.", role="warn")


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description="Record or report the stage timing of ./pulsar commands.")
    commands = parser.add_subparsers(dest="action", required=True)
    start = commands.add_parser("collect", help="used by ./pulsar when PULSAR_TRACE_TIMING is set")
    start.add_argument("--pid", type=int, required=True)
    start.add_argument("command", nargs=argparse.REMAINDER)
    report = commands.add_parser("report", help="show each run in a trace file")
    report.add_argument("file", type=Path)
    report.add_argument("--json", action="store_true", help="print the runs and their calls as JSON")
    args = parser.parse_args(argv)
    try:
        if args.action == "collect":
            return collect(args.pid, args.command[1:] if args.command[:1] == ["--"] else args.command)
        runs = read_traces(args.file)
        if args.json:
            json.dump({"kind": "pulsar-timing-report", "schema_version": 1, "runs": runs}, sys.stdout, indent=2)
            print()
            return 0
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from scripts.terminal_format import TerminalWriter
        out = TerminalWriter()
        for index, run in enumerate(runs):
            if index:
                out.blank()
            render(run, out)
        return 0
    except (TraceError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
