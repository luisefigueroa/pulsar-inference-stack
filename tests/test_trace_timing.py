"""The timing trace changes no output, status or process, and names nothing private."""
import fcntl
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT)]
from scripts import trace_timing  # noqa: E402
from tests.support.model_library_fixture import Fixture  # noqa: E402
from tests.support.service_cluster import ServiceCluster  # noqa: E402

# What two runs of one command may show differently: the time, and this machine's free memory.
MOMENT = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z|(?<=\"mem_available_gib\": )[\d.]+")


def traces(path, count=1):
    """The runs in PATH once COUNT are there: each is written after its command ends."""
    limit = time.monotonic() + 20
    while time.monotonic() < limit:
        try:
            runs = trace_timing.read_traces(path)
            if len(runs) >= count:
                return runs
        except trace_timing.TraceError:
            pass
        time.sleep(.05)
    raise AssertionError("the trace was not written")


class Temporary(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.trace = self.root / "trace.jsonl"

    def traced_shell(self, body, **env):
        """BODY in a shell that starts a trace as ./pulsar does."""
        work = self.root / "tmp"
        work.mkdir(exist_ok=True)
        return subprocess.run(["bash", "-c", 'REPO_DIR=$1; . "$1/scripts/trace-timing.sh"\n' + body, "traced",
                               str(ROOT)], env={**os.environ, "PULSAR_TRACE_TIMING": str(self.trace),
                                                "TMPDIR": str(work), **env}, capture_output=True, text=True, timeout=60)

    def assert_cleaned(self):
        limit = time.monotonic() + 10
        while list((self.root / "tmp").glob("pulsar-trace.*")) and time.monotonic() < limit:
            time.sleep(.05)
        self.assertEqual(list((self.root / "tmp").glob("pulsar-trace.*")), [])


class Commands(Temporary):
    def cluster(self):
        (self.root / "cluster").mkdir()
        cluster = ServiceCluster(self.root / "cluster")
        # The doubles answer under the names that the trace follows.
        for name in ("PULSAR_SSH", "PULSAR_DOCKER"):
            cluster.env.pop(name)
        cluster.env["INVENTORY_NVIDIA_SMI"] = "nvidia-smi"
        for tool in ("ssh", "docker"):
            path = cluster.root / "bin" / tool
            path.write_text(path.read_text().replace("#!/usr/bin/env python3", "#!" + sys.executable, 1))
        spec, manifest = cluster.spec(2)
        cluster.run(cluster.plan(spec, manifest, [0, 1]))
        return cluster

    def test_inventory_is_the_same_and_the_trace_names_nothing_private(self):
        cluster = self.cluster()
        plain = cluster.pulsar("inventory", "--json")
        traced = cluster.pulsar("inventory", "--json", PULSAR_TRACE_TIMING=str(self.trace),
                                API_KEY="synthetic-secret-value")
        self.assertEqual((plain.returncode, plain.stderr), (0, ""))
        self.assertEqual((traced.returncode, traced.stderr), (0, ""))
        self.assertEqual(MOMENT.sub("<now>", traced.stdout), MOMENT.sub("<now>", plain.stdout))
        run, = traces(self.trace)
        self.assertEqual((run["command"], run["nodes_called"], run["unfinished"], run["untraced_programs"]),
                         ("inventory", 3, 0, []))
        calls = [call for call in run["calls"] if call["stage"] == "node_call"]
        self.assertEqual([call["node"] for call in calls], [1, 2, 3])
        self.assertGreater(run["stages"]["docker"]["count"], 0)
        self.assertGreater(run["stages"]["python"]["count"], 0)
        self.assertAlmostEqual(sum(run["elapsed_share_ms"].values()), run["elapsed_ms"], places=1)
        text = self.trace.read_text()
        private = [str(self.root), str(ROOT), str(Path.home()), "synthetic-secret-value"]
        for node in cluster.nodes:
            private += [node["hostname"], node["ssh_host"], node["control"]["ip"], node["node_id"]]
        for value in private:
            self.assertNotIn(value, text)
        self.assertEqual(self.trace.stat().st_mode & 0o777, 0o600)
        report = subprocess.run([sys.executable, str(ROOT / "scripts/trace_timing.py"), "report", str(self.trace)],
                                env={**os.environ, "COLUMNS": "44"}, capture_output=True, text=True)
        self.assertEqual(report.returncode, 0, report.stderr)
        self.assertLessEqual(max(map(len, report.stdout.splitlines())), 44)

    def test_an_unusable_trace_file_stops_before_the_command(self):
        cluster = self.cluster()
        other = self.root / "notes.txt"
        other.write_text("not a trace\n")
        link = self.root / "link"
        link.symlink_to(self.root / "elsewhere")
        for value in ("1", "relative.jsonl", str(self.root), str(other), str(link), "/dev/null",
                      str(self.root / "absent/trace")):
            with self.subTest(value=value):
                result = cluster.pulsar("inventory", "--json", PULSAR_TRACE_TIMING=value)
                self.assertEqual((result.returncode, result.stdout), (2, ""))
                self.assertRegex(result.stderr, r"\Aerror: [^\n]+\n\Z")
        self.assertEqual(cluster.calls()["ssh"], [])
        self.assertEqual(other.read_text(), "not a trace\n")
        self.assertFalse((self.root / "elsewhere").exists())

    def test_without_the_setting_no_trace_code_runs(self):
        copy = self.root / "stack"
        (copy / "scripts").mkdir(parents=True)
        shutil.copy2(ROOT / "pulsar", copy / "pulsar")
        # What the dispatcher hands on, from a stand-in for one command.
        (copy / "scripts/doctor.sh").write_text('#!/bin/sh\necho "$PATH ${_PULSAR_TRACE_DIR-none} $*"\nexit 7\n')
        (copy / "scripts/doctor.sh").chmod(0o755)
        (copy / "scripts/trace-timing.sh").write_text("exit 99\n")
        env = {key: value for key, value in os.environ.items() if key != "PULSAR_TRACE_TIMING"}
        for setting, status in (({}, 7), ({"PULSAR_TRACE_TIMING": ""}, 7), ({"PULSAR_TRACE_TIMING": "x"}, 99)):
            with self.subTest(setting=setting):
                result = subprocess.run([str(copy / "pulsar"), "doctor", "--json"], env={**env, **setting},
                                        capture_output=True, text=True)
                self.assertEqual((result.returncode, result.stderr), (status, ""))
                self.assertEqual(result.stdout, f"{env['PATH']} none --json\n" if status == 7 else "")

    def test_node_programs_report_their_hashing_only_to_the_trace(self):
        fixture = Fixture(self.root / "library", nodes=2)
        shutil.copy2(ROOT / "pulsar", fixture.repo / "pulsar")
        for name in ("PULSAR_SSH", "PULSAR_DOCKER", "PULSAR_RSYNC"):
            fixture.env.pop(name)
        self.assertEqual(fixture.acquire().returncode, 0)
        spec = fixture.candidate(2)
        prepared = fixture.run("prepare", "--yes", spec=True)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)

        def info(*words, **env):
            return subprocess.run([str(fixture.repo / "pulsar"), "model", "info", spec["spec_id"], "--spec-file",
                                   str(fixture.spec_path), "--plan", "--json", *words], cwd=fixture.repo,
                                  env={**fixture.env, **env}, capture_output=True, text=True)
        for words, files in (((), 0), (("--full",), 4)):
            with self.subTest(words=words):
                plain = info(*words)
                traced = info(*words, PULSAR_TRACE_TIMING=str(self.trace))
                self.assertEqual((traced.returncode, traced.stderr), (plain.returncode, plain.stderr))
                self.assertEqual(plain.returncode, 0, plain.stderr)
                self.assertEqual(MOMENT.sub("<now>", traced.stdout), MOMENT.sub("<now>", plain.stdout))
                node = traces(self.trace, 2 if words else 1)[-1]["node_programs"]
                size = sum(row["size"] for row in json.loads(fixture.manifest_path.read_text())["files"])
                self.assertEqual((node["hash_files"], node["hash_bytes"]), (files, size * files // 2))
                self.assertGreater(node["reported"], 0)
                self.assertGreater(node["work_ms"], node["hash_ms"])

    def test_a_node_program_is_the_same_text_without_a_trace(self):
        def program(**env):
            return subprocess.run([sys.executable, str(ROOT / "scripts/node-bundle.py"), "--supervised"],
                                  input='{"operation":"roots"}', env={**os.environ, **env}, capture_output=True,
                                  text=True, check=True).stdout
        self.assertTrue(program().startswith("import base64,"))
        self.assertNotIn("node_timing.begin", program())
        self.assertIn("node_timing.begin", program(_PULSAR_TRACE_DIR="/nonexistent"))


class Processes(Temporary):
    def test_a_traced_program_keeps_its_process(self):
        probe = ("import os,sys; os.write(12, b'lock'); print(os.getpid(), os.getppid(), os.getpgid(0), "
                 "sys.stdin.read(), *sys.argv[1:]); sys.exit(7)")
        result = self.traced_shell(f'''exec 12>"$2"
python3 -c "{probe}" 'one  two' '*' <<<input >"$3" & child=$!
wait $child; echo "$? $child $$"
python3 -c 'import os,signal; os.kill(os.getpid(), signal.SIGTERM)'; echo $?
'''.replace("$2", str(self.root / "lock")).replace("$3", str(self.root / "out")))
        status, child, shell, killed = result.stdout.split()
        self.assertEqual((status, killed), ("7", "143"), result.stderr)
        pid, parent, _, rest = (self.root / "out").read_text().split(" ", 3)
        self.assertEqual((pid, parent, rest), (child, shell, "input\n one  two *\n"))
        self.assertEqual((self.root / "lock").read_text(), "lock")
        run, = traces(self.trace)
        self.assertEqual([call["name"] for call in run["calls"]], ["pulsar", "inline", "inline"])
        self.assert_cleaned()

    def test_a_missing_program_is_still_missing(self):
        tools = self.root / "tools"
        tools.mkdir()
        for name in ("python3", "bash", "sh", "env"):
            (tools / name).symlink_to(shutil.which(name))
        result = self.traced_shell("command -v docker; docker ps; echo $?", PATH=str(tools))
        self.assertEqual(result.stdout, "127\n")
        self.assertIn("command not found", result.stderr)
        self.assert_cleaned()

    def test_a_command_inside_joins_the_open_trace(self):
        result = self.traced_shell('"$1/pulsar" help >/dev/null; echo $?')
        self.assertEqual((result.stdout, result.stderr), ("0\n", ""))
        self.assertEqual(len(traces(self.trace)), 1)
        self.assert_cleaned()
        self.assertEqual(len(traces(self.trace)), 1)

    def test_a_killed_command_leaves_its_trace_and_no_directory(self):
        result = self.traced_shell("python3 -c pass; kill -KILL $$")
        self.assertEqual(result.returncode, -signal.SIGKILL)
        run, = traces(self.trace)
        self.assertEqual(run["programs_traced"], 1)
        self.assert_cleaned()

    def test_a_program_that_outlives_the_command_is_marked(self):
        result = self.traced_shell("python3 -c 'import time; time.sleep(3)' >/dev/null 2>&1 & disown; python3 -c pass")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        run, = traces(self.trace)
        self.assertEqual(run["unfinished"], 1)
        self.assertLess(run["elapsed_ms"], 2500)
        self.assert_cleaned()


    def test_a_program_that_outlives_the_command_keeps_its_tools(self):
        late = 'python3 -c pass; sleep 2; python3 -c pass; echo $? >"$DONE"'
        cases = {"subshell of the command": f"( {late} )",
                 "subshell of a program": f"bash -c '( {late} ) & sleep .5'",
                 # This one starts after the trace was written.
                 "program of a program": """bash -c 'sleep 1.5; bash -c "$LATE" & sleep .5'"""}
        for name, body in cases.items():
            with self.subTest(name):
                done = self.root / "done"
                done.unlink(missing_ok=True)
                self.trace.unlink(missing_ok=True)
                result = self.traced_shell(f"{body} >/dev/null 2>&1 & disown; sleep .2", DONE=str(done), LATE=late)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.wait_for(done)
                self.assertEqual(done.read_text(), "0\n")
                self.assertLess(traces(self.trace)[0]["elapsed_ms"], 1500)
                self.assert_cleaned()

    def wait_for(self, path):
        limit = time.monotonic() + 30
        while not (path.exists() and path.read_text()) and time.monotonic() < limit:
            time.sleep(.05)
        self.assertTrue(path.exists() and path.read_text(), "the program did not finish")

    def test_a_program_that_outlives_the_command_can_start_many_others(self):
        done = self.root / "done"
        # They start before, while and after the collector ends; each reports about 900 characters.
        result = self.traced_shell(f"""bash -c 'end=$((SECONDS+4)); while [ $SECONDS -lt $end ]; do
for i in 1 2 3 4; do bash /{"x/" * 450} & done; wait; done; echo done >{done}' >/dev/null 2>&1 & disown; sleep .2""")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.wait_for(done)
        self.assertEqual(len(traces(self.trace)), 1)
        self.assert_cleaned()

    def test_a_report_that_waits_for_room_ends_when_the_trace_does(self):
        work = self.root / "pulsar-trace.test"
        work.mkdir()
        os.mkfifo(work / "events")
        events = os.open(work / "events", os.O_RDWR | os.O_NONBLOCK)
        writer = subprocess.Popen(["sh", "-c", 'printf %0300000d 0 1<>"$1"', "writer", str(work / "events")])
        self.addCleanup(writer.kill)
        limit = time.monotonic() + 10
        ready = bytearray(4)
        while int.from_bytes(ready, sys.byteorder) < 65536 and time.monotonic() < limit:
            time.sleep(.02)
            fcntl.ioctl(events, termios.FIONREAD, ready)
        self.assertIsNone(writer.poll())
        trace_timing.close_pipe(str(work), events)
        self.assertEqual(writer.wait(timeout=10), 0)
        self.assertEqual(list(self.root.iterdir()), [])

    def second_checkout(self):
        other = self.root / "other"
        (other / "scripts").mkdir(parents=True)
        for name in ("trace_timing.py", "trace-timing.sh", "trace-shim.sh"):
            shutil.copy2(ROOT / "scripts" / name, other / "scripts")
        shutil.copytree(ROOT / "scripts/trace-shims", other / "scripts/trace-shims", symlinks=True)
        return other

    def test_a_second_checkout_joins_the_open_trace(self):
        other = self.second_checkout()
        inner = 'REPO_DIR=$0; . "$0/scripts/trace-timing.sh"; python3 -c "print(1)"'
        result = self.traced_shell(f"bash -c '{inner}' {other}")
        self.assertEqual((result.stdout, result.stderr), ("1\n", ""))
        run, = traces(self.trace)
        self.assertEqual([call["name"] for call in run["calls"]], ["pulsar", "inline", "inline"])
        self.assert_cleaned()

    def test_the_shims_of_two_checkouts_do_not_call_each_other(self):
        # As in a program that outlived one trace and starts a command of another checkout.
        other, second = self.second_checkout(), self.root / "second.jsonl"
        inner = 'REPO_DIR=$0; . "$0/scripts/trace-timing.sh"; python3 -c "print(1)"; docker-is-no-program; echo $?'
        result = self.traced_shell(f"_PULSAR_TRACE_DIR=/nonexistent PULSAR_TRACE_TIMING={second} "
                                   f"timeout 20 bash -c '{inner}' {other}")
        self.assertEqual(result.stdout, "1\n127\n", result.stderr)
        run, = traces(second)
        self.assertEqual([call["name"] for call in run["calls"]], ["pulsar", "inline"])

    def test_a_checkout_without_its_links_stops_before_the_command(self):
        other = self.second_checkout()
        (other / "scripts/trace-shims/python3/python3").unlink()
        result = subprocess.run(["bash", "-c", 'REPO_DIR=$1; . "$1/scripts/trace-timing.sh"; echo ran', "traced",
                                 str(other)], env={**os.environ, "PULSAR_TRACE_TIMING": str(self.trace)},
                                capture_output=True, text=True, timeout=60)
        self.assertEqual((result.returncode, result.stdout), (2, ""))
        self.assertIn("scripts/trace-shims", result.stderr)

    def test_every_traced_program_has_its_link(self):
        links = {path.parent.name: os.readlink(path) for path in (ROOT / "scripts/trace-shims").glob("*/*")}
        self.assertEqual(links, dict.fromkeys(trace_timing.TOOLS, "../../trace-shim.sh"))

    def test_a_start_that_is_read_late_still_comes_before_its_end(self):
        # The command and its program ended before the collector looks at either.
        process = subprocess.Popen(["true"])
        events = self.root / "events"
        os.mkfifo(events)
        pipe = os.open(events, os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, pipe)
        ended = os.pidfd_open(process.pid)
        select.select([ended], [], [], 10)
        os.write(pipe, f"R {process.pid}\nX {process.pid} 1 python3 -c\n".encode())
        trace = trace_timing.Trace("other")
        trace_timing.follow(trace, pipe, process.pid, ended)
        process.wait()
        rows = trace.records([])
        self.assertGreaterEqual(rows[0]["elapsed_ms"], 0)
        self.assertEqual(len(rows), 3)
        for row in rows[1:]:
            self.assertGreaterEqual(row["duration_ms"], 0)

    def test_a_program_that_starts_after_the_command_is_not_part_of_it(self):
        result = self.traced_shell("(sleep .8; python3 -c 'import time; time.sleep(.2)') >/dev/null 2>&1 & disown\n"
                                   "python3 -c 'import time; time.sleep(2)' >/dev/null 2>&1 & disown\nsleep .3")
        self.assertEqual(result.returncode, 0, result.stderr)
        run, = traces(self.trace)
        self.assertEqual(run["programs_traced"], 1)
        self.assertGreaterEqual(min(call["duration_ms"] for call in run["calls"]), 0)
        self.assert_cleaned()


class Reading(unittest.TestCase):
    def test_hash_time_counts_overlaps_once_and_excludes_idle_gaps(self):
        from concurrent.futures import ThreadPoolExecutor
        from model_library import node_timing

        entered = threading.Event()
        leave = threading.Event()

        def read():
            with node_timing.hashing(12):
                entered.set()
                self.assertTrue(leave.wait(5))

        with patch.object(node_timing, 'time') as clock, patch.object(node_timing, '_started', None), \
                patch.object(node_timing, '_hashing', [0, 0, 0]), ThreadPoolExecutor(1) as pool:
            node_timing.begin(0)
            clock.monotonic_ns.return_value = 10
            with node_timing.hashing(11):
                clock.monotonic_ns.return_value = 20
                other = pool.submit(read)
                self.assertTrue(entered.wait(5))
                clock.monotonic_ns.return_value = 30
            clock.monotonic_ns.return_value = 40
            leave.set()
            other.result(timeout=5)
            clock.monotonic_ns.return_value = 60
            with self.assertRaises(OSError):
                with node_timing.hashing(lambda: 4):
                    clock.monotonic_ns.return_value = 66
                    raise OSError('partial file')
            clock.monotonic_ns.return_value = 100
            with patch('builtins.print') as output:
                node_timing.report('test')
            output.assert_called_once_with('pulsar-verifier:test:timing:100:36:27:3',
                                           file=sys.stderr, flush=True)

    def test_a_node_that_the_shim_cannot_pass_on_has_no_number(self):
        trace = trace_timing.Trace("inventory")
        trace.begin(10, 0)
        for pid, destination in ((11, "a"), (12, "?"), (13, "b"), (14, "?"), (15, "a")):
            trace.program(pid, 10, "ssh", destination, pid)
        self.assertEqual([call.target for call in trace.calls[1:]], [1, None, 2, None, 1])

    def test_each_moment_counts_once_for_the_program_that_works(self):
        # Shell 0 waits for Python 1, which waits for two node calls beside each other.
        calls = [("shell", 0, None, 0, 100), ("python", 1, 0, 10, 80), ("node_call", 2, 1, 20, 50),
                 ("node_call", 3, 1, 30, 70)]
        shares, own = trace_timing.elapsed_shares(calls, 0, 100)
        self.assertEqual({name: value for name, value in shares.items() if value},
                         {"shell": 30, "python": 20, "node_call": 50})
        self.assertEqual(own, [30, 20, 30, 40])

    def test_a_copy_owns_the_connection_it_opened(self):
        trace = trace_timing.Trace("model prepare")
        trace.begin(10, 0)
        trace.program(11, 10, "rsync", "", 1_000_000)
        trace.program(12, 11, "ssh", "a", 2_000_000)
        trace.program(13, 10, "ssh", "a", 9_000_000)
        for pid, moment in ((12, 8_000_000), (11, 9_000_000), (13, 10_000_000), (10, 10_000_000)):
            trace.ended(pid, moment)
        trace.end = 10_000_000
        shares = trace.records([])[0]["elapsed_share_ms"]
        self.assertEqual((shares["copy"], shares["node_call"]), (8.0, 1.0))

    def test_labels_hold_only_words_of_this_checkout(self):
        self.assertEqual(trace_timing.program_label(str(ROOT / "scripts/inventory.sh")), "scripts/inventory.sh")
        self.assertEqual(trace_timing.program_label("-m model_library.controller"), "model_library.controller")
        for private in ("/opt/someone/tool.py", "-m someone.tool", "-m scripts.someone", "someone.py", "?", "",
                        f"{ROOT}/scripts/../../someone/x.py"):
            self.assertEqual(trace_timing.program_label(private), "other", private)
        self.assertEqual(trace_timing.docker_label("run"), "run")
        self.assertEqual(trace_timing.docker_label("image inspect"), "image inspect")
        self.assertEqual(trace_timing.docker_label("image someone"), "image")
        self.assertEqual(trace_timing.docker_label("--host=node"), "other")
        self.assertEqual(trace_timing.command_label(["model", "prepare", "a" * 64, "--node", "someone"]),
                         "model prepare")
        self.assertEqual(trace_timing.command_label(["someone"]), "other")
        self.assertEqual(trace_timing.command_label([]), "menu")

    def test_a_setting_that_hides_a_program_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text("PULSAR_DOCKER=/opt/docker\nPULSAR_RSYNC=rsync\nAPI_KEY=x\n")
            self.assertEqual(trace_timing.untraced_tools({"PULSAR_SSH": "/opt/ssh"}, env_file), ["docker", "ssh"])


if __name__ == "__main__":
    unittest.main()
