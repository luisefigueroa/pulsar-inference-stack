"""The read benchmark changes nothing, counts only complete runs and names no node."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT)]
from scripts import benchmark_read_commands as benchmark  # noqa: E402
from tests.support.service_cluster import ServiceCluster  # noqa: E402

SCRIPT = ROOT / "scripts/benchmark_read_commands.py"


def files(root):
    """Every file below ROOT with its content and modification time."""
    return {str(path): (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
            for path in root.rglob("*") if path.is_file()}


class OnTheClusterDoubles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        root = Path(cls.temp.name).resolve()
        (root / "cluster").mkdir()
        cluster = cls.cluster = ServiceCluster(root / "cluster")
        spec, manifest = cluster.spec(2)
        cluster.run(cluster.plan(spec, manifest, [0, 1]))
        for name in ("homes", "views"):
            (cluster.root / name).mkdir()
        cluster.env.update(PULSAR_HOME_ROOT=str(cluster.root / "homes"), PULSAR_HOT_ROOT=str(cluster.root / "views"))
        (cluster.root / "model-library/hot.lock").write_text("")
        cls.logs = {str(cluster.root / name) for name in ("docker-calls.jsonl", "ssh-calls.jsonl", "trace.log")}
        # A normal list may cache verification. A benchmark must keep even
        # its warm-up and subsequent hits out of the operator's cache.
        cluster.env["XDG_CACHE_HOME"] = str(root / "user-cache")
        cls.before = files(root)
        cls.checkout = files(ROOT / ".pulsar") if (ROOT / ".pulsar").exists() else {}
        # doctor asks the Hugging Face Hub, which a test must not reach.
        command = [sys.executable, str(SCRIPT), "--runs", "2", "--traced-runs", "1", "--save", str(root / "saved.json")]
        for name in ("models-list", "inventory", "model-files", "model-budget", "status", "references"):
            command += ["--only", name]
        cls.result = subprocess.run(command, env=cluster.env, capture_output=True, text=True, timeout=600)
        cls.after = files(root)
        cls.saved = (root / "saved.json").read_text()
        cls.after.pop(str(root / "saved.json"))

    def test_every_command_is_measured(self):
        self.assertEqual(self.result.returncode, 0, self.result.stdout + self.result.stderr)
        document = json.loads(self.saved)
        rows = {row["name"]: row for row in document["commands"]}
        self.assertEqual(list(rows), ["models-list", "inventory", "model-files", "model-budget", "python", "lib",
                                      "ssh-1", "ssh-python-1", "ssh-2", "ssh-python-2", "ssh-3", "ssh-python-3"])
        self.assertEqual((document["confirmed_nodes"], document["nodes_without_answer"]), (4, 0))
        for name, row in rows.items():
            with self.subTest(name):
                self.assertEqual((row["result"]["runs"], len(row["samples_ms"]), row["failures"]), (2, 2, {}))
                self.assertEqual(row["traced"] is None, name in ("python", "lib") or name.startswith("ssh-"))
        self.assertEqual(document["not_measured"], {"status": "name the spec of a running service with --status-spec"})

    def test_no_record_or_lock_changes(self):
        changed = {name for name in self.before.keys() | self.after.keys()
                   if self.before.get(name) != self.after.get(name)}
        self.assertEqual(changed - self.logs, set())
        self.assertEqual(files(ROOT / ".pulsar") if (ROOT / ".pulsar").exists() else {}, self.checkout)
        self.assertFalse((Path(self.temp.name) / "user-cache" / "pulsar" / "catalog").exists())

    def test_docker_is_only_read(self):
        for _, args in self.cluster.calls()["docker"]:
            self.assertIn(args[0], ("info", "ps", "inspect", "top", "image"), args)

    def test_the_result_names_no_node_and_no_path(self):
        for text in (self.saved, self.result.stdout, self.result.stderr):
            for node in self.cluster.nodes:
                for value in (node["hostname"], node["ssh_host"], node["control"]["ip"], node["node_id"]):
                    self.assertNotIn(value, text)
            for path in (str(ROOT), str(Path.home()), self.temp.name):
                self.assertNotIn(path, text)


class Refusals(unittest.TestCase):
    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = benchmark.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_a_redirection_that_env_file_undoes_stops_it(self):
        values = {"settings": {name: "/somewhere" for name in benchmark.REDIRECTED}, "nodes": 1, "ssh": []}
        with mock.patch.object(benchmark, "lib_values", return_value=values), \
                mock.patch.object(benchmark, "measure", side_effect=AssertionError("nothing may run")):
            code, out, err = self.run_main()
        self.assertEqual((code, out), (2, ""))
        self.assertIn("PULSAR_STORAGE_BUDGET_FILE", err)

    def test_an_existing_result_file_is_kept(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "result.json"
            path.write_text("mine")
            self.assertEqual(self.run_main("--save", str(path))[0], 2)
            self.assertEqual(path.read_text(), "mine")

    def test_private_cache_and_sockets_use_the_physical_temporary_root(self):
        from model_library.catalog_cache import SpecCache
        from release_spec import verify
        from tests.test_catalog import Catalog

        fixture = Catalog()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        spec = fixture.add_spec()
        source = fixture.repo / "releases" / f"{spec['spec_id']}.json"
        physical = fixture.root.resolve() / "tmp"
        physical.mkdir()
        alias = fixture.root / "alias"
        alias.symlink_to(physical, target_is_directory=True)
        operator = fixture.root / "operator"

        def inspect_run(args, work, env, sockets):
            self.assertEqual(work.parent, physical)
            self.assertEqual(benchmark.ssh_control._directory(env), sockets)
            self.assertEqual(sockets, work / "ssh")
            self.assertEqual(Path(env["_PULSAR_CATALOG_CACHE_DIR"]), work / "catalog-cache")
            with mock.patch.dict(os.environ, env), mock.patch.object(verify, "verify_spec",
                                                                    wraps=verify.verify_spec) as check:
                for _ in range(2):
                    self.assertEqual(SpecCache(fixture.repo).load(source), spec)
                check.assert_called_once()
                # A link created below the run directory is still unsafe.
                link = work / "linked"
                link.symlink_to(operator, target_is_directory=True)
                os.environ["_PULSAR_CATALOG_CACHE_DIR"] = str(link)
                self.assertIsNone(SpecCache(fixture.repo).root)
            return {"commands": []}

        operator.mkdir()
        for root in (physical, alias):
            with self.subTest(root=root), mock.patch.object(benchmark.ssh_control, "BENCHMARK_ROOT", root), \
                    mock.patch.dict(os.environ, XDG_CACHE_HOME=str(operator)), \
                    mock.patch.object(benchmark, "run_cases", side_effect=inspect_run) as run:
                code, _, err = self.run_main("--only", "models-list", "--json")
                self.assertEqual(code, 0, err)
                run.assert_called_once()
                self.assertEqual(list(physical.iterdir()), [])
                self.assertEqual(list(operator.iterdir()), [])

    def blocker(self, info, code=0, located=None):
        """What stands against status when the preview of its model files is INFO."""
        located = located or {"selected_spec": {}, "ranks": [{"node_id": "n0"}, {"node_id": "n1"}]}
        with tempfile.TemporaryDirectory() as work, \
                mock.patch.object(benchmark.subprocess, "run", return_value=mock.Mock(
                    returncode=0, stdout=json.dumps(located).encode())), \
                mock.patch.object(benchmark, "run_command", return_value=(1.0, code, json.dumps(info).encode())) as run:
            result = benchmark.status_blocker("a" * 64, "/library", {}, Path(work))
        self.assertIn("--plan", run.call_args.args[0])
        self.assertEqual(run.call_args.args[0][-2:], ["--placement-nodes", "n0,n1"])
        return result

    def test_status_is_measured_only_when_no_file_would_be_hashed(self):
        def stamp(method):
            return {"verification": {"kind": "pulsar-verification-stamp", "method": method}}
        self.assertIsNone(self.blocker({"result": {"home": stamp("metadata"), "ranks": [stamp("metadata")]}}))
        self.assertIn("hash", self.blocker({"result": {"home": stamp("metadata"), "ranks": [stamp("sha256")]}}))
        self.assertIn("preview", self.blocker({"result": {"ranks": []}}))
        self.assertIn("preview", self.blocker({"ok": False}, code=1))
        self.assertIn("did not finish", self.blocker({}, code=None))


class SharedConnections(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory(dir=benchmark.ssh_control.benchmark_root())))
        self.directory = self.work / "ssh"
        self.directory.mkdir(mode=0o700)
        self.socket = self.directory / ("a" * 40)
        self.command = ["ssh", "-o", "ControlMaster=auto", "-o", f"ControlPath={self.socket}", "--", "fixture"]
        self.args = benchmark.parse(["--only", "references", "--runs", "1"])
        self.values = {"nodes": 2, "ssh": [self.command]}
        self.cases = benchmark.build_cases(self.args, self.values, {}, self.work, {})
        self.warm, = [case for case in self.cases if case.name == "ssh-warm-1"]

    def test_only_the_benchmark_master_is_closed(self):
        other = self.work / ("b" * 40)
        for path in (self.socket, other):
            self.enterContext(socket.socket(socket.AF_UNIX)).bind(str(path))

        def stop(argv, **kwargs):
            self.assertEqual(argv[argv.index("-O") + 1], "exit")
            self.assertEqual(argv[argv.index("-S") + 1], str(self.socket))
            self.assertIn("ProxyCommand=false", argv)
            self.socket.unlink()

        with mock.patch.object(benchmark.subprocess, "run", side_effect=stop) as run:
            benchmark.close_connections(self.directory)
        run.assert_called_once()
        self.assertTrue(other.is_socket())

    def test_a_symlink_to_an_unrelated_socket_is_never_followed(self):
        self.socket.symlink_to(self.work / "other")
        with mock.patch.object(benchmark.subprocess, "run") as run, self.assertRaises(benchmark.BenchmarkError):
            benchmark.close_connections(self.directory)
        run.assert_not_called()

    def test_only_the_empty_command_over_an_open_connection_is_timed(self):
        replies = [(400, 0, b"5120\n"), (8, 0, b"Master running (pid=123)\n"), (9, 0, b"")]
        with mock.patch.object(benchmark, "run_command", side_effect=replies) as run, \
                mock.patch.object(Path, "read_text", return_value="VmRSS: 6192 kB\n"):
            benchmark.measure(self.warm, {})
        self.assertEqual(self.warm.samples, [9])
        self.assertEqual(self.warm.ssh_memory, [{"idle_master_kib": 6192, "sshd_session_kib": 5120}])
        warm = run.call_args.args[0]
        self.assertEqual(warm[-1], "true")
        self.assertIn("ProxyCommand=false", warm)
        self.assertLess(warm.index("ControlMaster=no"), warm.index("ControlMaster=auto"))
        report = benchmark.document([self.warm], {}, self.values, self.args, "start", {})
        self.assertNotIn("fixture", json.dumps(report))
        self.assertNotIn(str(self.work), json.dumps(report))
        with mock.patch.dict(os.environ, COLUMNS="44", NO_COLOR="1"), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            benchmark.render(report)
        self.assertLessEqual(max(map(len, output.getvalue().splitlines())), 44)
        self.assertIn("6192 KiB", " ".join(output.getvalue().split()))

    def test_a_missing_or_lost_connection_never_counts_as_warm(self):
        for codes in ((255,), (0, 255), (0, 0, 255)):
            with self.subTest(codes=codes), mock.patch.object(benchmark, "run_command",
                                                            side_effect=[(1, code, b"") for code in codes]):
                benchmark.measure(self.warm, {})
                self.assertEqual(self.warm.samples, [])
        self.assertEqual(sum(self.warm.failures.values()), 3)

    def test_every_run_and_the_final_cleanup_close_their_own_sockets(self):
        events = []

        def measure(case, env, trace=None):
            events.append("traced" if trace else "plain")
            return 1.0

        def values(env):
            return {"settings": {key: env[key] for key in benchmark.REDIRECTED}, "nodes": 1, "ssh": []}

        with mock.patch.object(benchmark, "lib_values", side_effect=values), \
                mock.patch.object(benchmark, "close_connections", side_effect=lambda path: events.append(path)), \
                mock.patch.object(benchmark, "measure", side_effect=measure), contextlib.redirect_stderr(io.StringIO()):
            benchmark.benchmark(benchmark.parse(["--only", "inventory", "--runs", "1", "--traced-runs", "1"]),
                                self.work)
        self.assertEqual(events, [self.directory, "plain", self.directory, "plain", self.directory, "traced",
                                  self.directory])


class Measuring(unittest.TestCase):
    def test_home_keeps_the_private_cache_while_reading_the_real_records(self):
        case = benchmark.Case("home", "home", ["pulsar"], menu=True)
        env = {name: "temporary" for name in benchmark.REDIRECTED}
        env[benchmark.ssh_control.BENCHMARK_DIR] = "private-sockets"
        with mock.patch.dict(os.environ, _PULSAR_CATALOG_CACHE_DIR="operator-cache",
                             _PULSAR_SSH_BENCHMARK_DIR="operator-sockets",
                             PULSAR_SERVICE_INVENTORY_FILE="operator-record"), \
                mock.patch.object(benchmark, "run_menu", return_value=(1, 0, b"")) as run:
            benchmark.measure(case, env)
        settings = run.call_args.args[1]
        self.assertEqual(settings["_PULSAR_CATALOG_CACHE_DIR"], "temporary")
        self.assertEqual(settings[benchmark.ssh_control.BENCHMARK_DIR], "private-sockets")
        self.assertEqual(settings["PULSAR_SERVICE_INVENTORY_FILE"], "operator-record")

    def test_a_time_is_not_rounded_to_a_polling_step(self):
        # Popen.wait(timeout=...) would show 113 or 163 ms here.
        times = [benchmark.run_command(["sleep", "0.115"], dict(os.environ))[0] for _ in range(5)]
        self.assertLess(min(times), 130)
        self.assertGreaterEqual(min(times), 115)

    def test_incomplete_runs_stay_out_of_the_times(self):
        for body, accepted, failure in (("echo '{}'; exit 1", (0,), "exit 1"), ("echo '{'", (0,), "incomplete JSON"),
                                        ("echo '{}'; exit 1", (0, 1), None)):
            with self.subTest(body=body, accepted=accepted):
                case = benchmark.Case("doctor", "doctor", ["sh", "-c", body], accepted=accepted, document=True)
                benchmark.measure(case, dict(os.environ))
                self.assertEqual((case.failures, len(case.samples)),
                                 ({}, 1) if failure is None else ({failure: 1}, 0))

    def test_a_status_that_fell_back_to_the_inventory_is_no_status_time(self):
        for result, failures in (('{"verified": true}', {}), ('{"verified": false}', {"service not verified": 1}),
                                 ("{}", {"incomplete JSON": 1})):
            with self.subTest(result):
                case = benchmark.Case("status", "status", ["echo", f'{{"ok": true, "result": {result}}}'],
                                      document=True)
                benchmark.measure(case, dict(os.environ))
                self.assertEqual((case.failures, len(case.samples)), (failures, 0 if failures else 1))

    def test_a_child_that_ignores_the_stop_signal_is_ended_too(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(benchmark, "RUN_LIMIT", 1), \
                mock.patch.object(benchmark, "STOP_LIMIT", 1):
            child = Path(directory) / "child"
            body = f"(trap '' TERM; echo $BASHPID >{child}; while :; do sleep .1; done) & wait"
            for run in (benchmark.run_command, benchmark.run_menu):
                with self.subTest(run.__name__):
                    child.unlink(missing_ok=True)
                    self.assertIsNone(run(["/bin/bash", "-c", body], dict(os.environ))[1])
                    self.assertFalse(Path(f"/proc/{child.read_text().strip()}").exists())

    def test_a_command_over_the_time_limit_is_ended_with_its_children(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(benchmark, "RUN_LIMIT", .5):
            child = Path(directory) / "child"
            elapsed, code, _ = benchmark.run_command(["sh", "-c", f"sleep 60 & echo $! >{child}; wait"],
                                                     dict(os.environ))
            self.assertIsNone(code)
            self.assertLess(elapsed, 5000)
            pid = child.read_text().strip()
            limit = time.monotonic() + 5
            while Path(f"/proc/{pid}").exists() and time.monotonic() < limit:
                time.sleep(.05)
            self.assertFalse(Path(f"/proc/{pid}").exists())

    def test_an_interrupted_benchmark_ends_the_command_it_measures(self):
        for run in ("run_command", "run_menu"):
            with self.subTest(run), tempfile.TemporaryDirectory() as directory:
                script, child = Path(directory) / "command", Path(directory) / "child"
                script.write_text(f"#!/bin/sh\nsleep 60 & echo $! >{child}.new; mv {child}.new {child}; wait\n")
                script.chmod(0o755)
                process = subprocess.Popen([sys.executable, "-c", "import os,sys; sys.path.insert(0, sys.argv[1])\n"
                                            "from scripts import benchmark_read_commands as b\n"
                                            f"b.{run}([sys.argv[2]], dict(os.environ))", str(ROOT), str(script)],
                                           stderr=subprocess.DEVNULL)
                limit = time.monotonic() + 20
                while not child.exists() and time.monotonic() < limit:
                    time.sleep(.02)
                process.send_signal(signal.SIGINT)
                self.assertNotEqual(process.wait(timeout=20), 0)
                pid = child.read_text().strip()
                while Path(f"/proc/{pid}").exists() and time.monotonic() < limit:
                    time.sleep(.05)
                self.assertFalse(Path(f"/proc/{pid}").exists())

    def test_a_second_interrupt_does_not_leave_the_command_behind(self):
        with tempfile.TemporaryDirectory() as directory:
            ready = Path(directory) / "ready"
            process = subprocess.Popen([sys.executable, "-c", "import os,sys; sys.path.insert(0, sys.argv[1])\n"
                                        "from scripts import benchmark_read_commands as b\nb.STOP_LIMIT = 1\n"
                                        "b.run_command(['bash', '-c', sys.argv[2]], dict(os.environ))", str(ROOT),
                                        f"trap '' TERM; echo $$ >{ready}.new; mv {ready}.new {ready}; "
                                        "while :; do sleep .1; done"], stderr=subprocess.DEVNULL)
            limit = time.monotonic() + 20
            while not ready.exists() and time.monotonic() < limit:
                time.sleep(.02)
            for _ in range(3):
                process.send_signal(signal.SIGINT)
                time.sleep(.2)
            self.assertNotEqual(process.wait(timeout=20), 0)
            self.assertFalse(Path(f"/proc/{ready.read_text().strip()}").exists())

    def test_an_interrupt_during_the_cleanup_still_stops_the_benchmark(self):
        process = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(process.wait)

        def ended():
            os.kill(os.getpid(), signal.SIGINT)
            return process.poll() is not None
        with self.assertRaises(KeyboardInterrupt):
            benchmark.stop(process.pid, ended)
        self.assertIsNotNone(process.poll())

    def test_every_traced_run_has_a_trace_file_of_its_own(self):
        # A failed run's trace can arrive late; in a shared file the next run would take it.
        files = []

        def measure(case, env, trace=None):
            files.extend([] if trace is None else [trace])
            return 1.0
        values = {"settings": {}, "nodes": 0, "ssh": []}
        with tempfile.TemporaryDirectory() as work, mock.patch.object(benchmark, "measure", side_effect=measure), \
                mock.patch.object(benchmark, "lib_values", side_effect=lambda env: {
                    **values, "settings": {name: env[name] for name in benchmark.REDIRECTED}}), \
                contextlib.redirect_stderr(io.StringIO()):
            benchmark.benchmark(benchmark.parse(["--only", "models-list", "--only", "doctor", "--runs", "1"]),
                                Path(work))
        self.assertEqual((len(files), len(set(files))), (6, 6))

    def test_nodes_that_do_not_answer_are_counted(self):
        output = json.dumps({"nodes": {"head": {"probe_status": "ok"}, "worker": {"probe_status": "unreachable"}}})
        self.assertEqual(benchmark.unanswered_nodes(output.encode()), 1)

    @unittest.skipIf(benchmark.menu_blocker(), "the bundled Gum requires Linux arm64")
    def test_home_is_timed_until_its_last_row_and_left_with_esc(self):
        with tempfile.TemporaryDirectory() as directory:
            env = {**os.environ, "CLUSTER_TOPOLOGY_FILE": f"{directory}/absent",
                   "PULSAR_MODEL_LIBRARY_DIR": f"{directory}/library"}
            elapsed, code, _ = benchmark.run_menu([str(ROOT / "pulsar")], env)
            self.assertEqual(code, 0)
            self.assertGreater(elapsed, 0)
            self.assertEqual(os.listdir(directory), [])

    @unittest.skipIf(benchmark.menu_blocker(), "the bundled Gum requires Linux arm64")
    def test_a_menu_that_never_draws_has_no_time(self):
        self.assertIsNone(self.menu("sleep 60", .5)[1])
        self.assertNotIn(self.menu("exit 0", 30)[1], (0, None))

    def menu(self, body, limit):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(benchmark, "RUN_LIMIT", limit):
            script = Path(directory) / "menu"
            script.write_text("#!/bin/sh\n" + body + "\n")
            script.chmod(0o755)
            return benchmark.run_menu([str(script)], dict(os.environ))


if __name__ == "__main__":
    unittest.main()
