"""Storage browsing, external changes, failed checks and bounded refresh."""
from contextlib import nullcontext
import fcntl
import os
from pathlib import Path
import pty
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from unittest.mock import Mock, patch

from scripts import menu_session, storage_overview as so
from tests.test_models_page import G, T, budget, cluster, files, node


class StorageLanding(unittest.TestCase):
    def test_usage_keeps_disk_and_copy_bytes_separate_and_labels_the_tight_limit(self):
        report = budget(short={"n1"})
        report["nodes"][0].update(available=T, used=300 * G, limit=250 * G)
        current = cluster([], files([]), report)
        table = [" ".join(line.split()) for line in so.disk_usage(current, 80)]
        self.assertEqual(table[0], "Machine Used or reserved Available Reserve Copy limit")
        self.assertEqual(table[1], "spark-1 3.00 TiB 1.00 TiB OK Over")
        self.assertTrue(table[2].endswith("Below OK"), table)
        details = "\n".join(so.disk_usage(current, 80, detail=True))
        self.assertIn("Capacity 4.00 TiB · Used or reserved 3.00 TiB · Available 1.00 TiB", details)
        self.assertIn("Reserve 200 GiB (OK) · Copy files 300 GiB · Limit 250 GiB (Over)", details)
        self.assertIn("Original files at /fixture/homes", details)
        self.assertIn("Serving copies at /fixture/views", details)
        self.assertIn("reserve Below", so.disk_usage(current, 31)[1])

    def test_unknown_unavailable_and_zero_are_distinct(self):
        current = cluster([], files([], nodes=[node("n0", "fast"), node("n1", "offline", unread=True),
                                              node("n3", "no-budget")]))
        current.budget["n0"].update(available=0, used=0)
        table = [" ".join(line.split()) for line in so.disk_usage(current, 100)]
        self.assertIn("0 bytes Below", table[1])
        self.assertIn("offline Unavailable", table[2])
        self.assertIn("offline · unavailable", so.disk_usage(current, 31))
        self.assertIn("no-budget unknown", table[3])
        self.assertIsNone(so._occupied(1, 5))
        self.assertIsNone(so._occupied(1, None))
        self.assertEqual(so._occupied(1, 1), 0)

    def test_choices_identify_the_action_when_unregistered_files_appear(self):
        from tests.test_cluster_menu import FORBIDDEN
        empty = cluster([], files([]))
        found = cluster([], files([], nodes=[node("n0", "worker", unfinished=[{"kind": "incomplete"}])]))
        normal = ["disk", "files", "free", "move", "archives", "again", "back"]
        for state in (None, empty, found):
            choices = so.storage_choices(state)
            expected = [*normal[:-2], "find", *normal[-2:]] if state is found else normal
            self.assertEqual([key for key, _ in choices], expected)
            for _, label in choices:
                self.assertIsNone(FORBIDDEN.search(label), label)
                self.assertLessEqual(len(label) + 2, 31)

    def test_all_actions_remain_reachable_by_arrow_on_short_screens(self):
        screen = Mock()
        screen.getmaxyx.return_value = (7, 32)
        records = ({"data": files([]), "entries": [], "checked": time.time()}, {"error": "unknown"})
        for index, expected in enumerate(("files", "free", "move", "archives", "again", 0), start=1):
            with self.subTest(action=expected):
                screen.getch.side_effect = [so.curses.KEY_DOWN] * index + [13]
                self.assertEqual(so.view(screen, None, direct=records), expected)

    def test_old_content_is_marked_after_a_failed_check(self):
        records = ({"data": files([]), "entries": [], "error": "unavailable"}, {"error": "unavailable"})
        content, choices = so.screen_rows(records, width=80, detail=False)
        self.assertIn("Previous results only", content[0])
        self.assertNotIn("find", dict(choices))


class StorageOverview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        with patch.dict(os.environ, PULSAR_MODEL_LIBRARY_DIR=str(self.root)):
            self.cache = so.StorageCache(self.root)
        topology = self.root / ".cluster-topology.json"
        topology.write_text("{}")
        env = patch.dict(os.environ, CLUSTER_TOPOLOGY_FILE=str(topology))
        env.start()
        self.addCleanup(env.stop)
        self.scope = self.cache.scope()

    def test_event_during_scan_is_pending_and_service_change_only_rescans_files(self):
        def scan(repo, *args):
            if args[0] == "models":
                return {"entries": []}
            (self.cache.directory / "service").touch()
            return files([])
        with patch.object(so, "probe", side_effect=scan):
            so.refresh(self.cache, "files", self.scope)
        rec = self.cache.record("files", self.scope)
        self.assertTrue(so.due(rec, self.cache.generation("files"), time.time()))
        with patch.object(so, "probe", side_effect=[{"entries": []}, files([]), budget()]) as probe:
            for section in ("files", "budget", "files", "budget"):
                so.refresh(self.cache, section, self.scope)
            self.assertEqual(probe.call_count, 3)
        (self.cache.directory / "service").touch()
        for section in so.SECTIONS:
            rec = self.cache.record(section, self.scope)
            self.assertEqual(so.due(rec, self.cache.generation(section), time.time()), section == "files")
            self.assertTrue(so.due(rec, self.cache.generation(section), rec["attempt"] + so.MAX_AGE))

    def test_partial_and_failed_scan_keep_last_successful_time(self):
        for data in (files([]), files([], nodes=[node("n0", "spark-1", unread=True)])):
            (self.cache.directory / "storage").touch()
            with patch.object(so, "probe", side_effect=[{"entries": []}, data]):
                so.refresh(self.cache, "files", self.scope)
        previous = self.cache.record("files", self.scope)
        self.assertIsNotNone(previous["last_seen"]["n0"])
        self.assertEqual(previous["data"]["nodes"][0]["status"], "unknown")
        (self.cache.directory / "service").touch()
        with patch.object(so, "probe", side_effect=ValueError("check failed")):
            so.refresh(self.cache, "files", self.scope)
        failed = self.cache.record("files", self.scope)
        self.assertEqual(failed["checked"], previous["checked"])
        self.assertEqual(failed["last_seen"], previous["last_seen"])
        self.assertIn("unknown now", so.status("Files", failed, self.cache.generation("files"), time.time()))
        self.assertEqual(self.cache.record("files", "other"), {})

    def test_interrupted_background_check_preserves_the_previous_result_until_retry(self):
        with patch.object(so, "probe", side_effect=[{"entries": []}, files([])]):
            so.try_refresh(self.cache, "files", self.scope)
        for rc in (130, -signal.SIGINT):
            with self.subTest(rc=rc):
                previous = self.cache.record("files", self.scope)
                (self.cache.directory / "service").touch()
                with patch.object(so.subprocess, "run", return_value=Mock(returncode=rc)):
                    self.assertTrue(so.try_refresh(self.cache, "files", self.scope))
                failed = self.cache.record("files", self.scope)
                self.assertEqual(failed["error"], "check interrupted")
                self.assertEqual(failed["data"], previous["data"])
                self.assertEqual(failed["checked"], previous["checked"])
                with patch.object(so.time, "time", return_value=failed["attempt"] + so.RETRY), \
                        patch.object(so, "probe", side_effect=[{"entries": []}, files([])]):
                    self.assertTrue(so.try_refresh(self.cache, "files", self.scope))
                self.assertIsNone(self.cache.record("files", self.scope)["error"])

    def capture_during_refresh(self, *, force=False):
        started = threading.Event()
        joined = threading.Event()
        calls = []
        def probe(repo, *args):
            calls.append(args)
            if args == ("models", "list"):
                started.set()
                if not joined.wait(5):
                    raise AssertionError("controls did not join the running check")
                return {"entries": []}
            return files([]) if args == ("model", "files") else budget()

        try_refresh = so.try_refresh
        def attempt(*args, **kwargs):
            result = try_refresh(*args, **kwargs)
            if not result:
                joined.set()
            return result

        with patch.object(so, "probe", side_effect=probe), patch.object(so, "try_refresh", side_effect=attempt):
            worker = threading.Thread(target=try_refresh, args=(self.cache, "files", self.scope))
            worker.start()
            try:
                self.assertTrue(started.wait(5))
                self.assertEqual(so.capture_for_menu(self.cache, self.root, since=time.time(), force=force), 0)
            finally:
                joined.set()
                worker.join(5)
            self.assertFalse(worker.is_alive())
            self.assertEqual(so.capture_for_menu(self.cache, self.root), 0)
        self.assertEqual(so.read_json(self.root / "files.json")["nodes"], files([])["nodes"])
        return calls

    def test_controls_join_a_refresh_that_already_holds_the_lock(self):
        calls = self.capture_during_refresh()
        self.assertEqual(calls, [("models", "list"), ("model", "files"), ("model", "budget")])

    def test_after_a_change_the_menu_waits_for_the_lock_then_collects_new_observations(self):
        calls = self.capture_during_refresh(force=True)
        self.assertEqual(calls, [("models", "list"), ("model", "files")] * 2 + [("model", "budget")])

    def test_controls_do_not_export_a_previous_success_when_the_new_probe_failed(self):
        with patch.object(so, "probe", side_effect=[{"entries": []}, files([]), budget()]):
            so.capture_for_menu(self.cache, self.root)
        with patch.object(so, "probe", side_effect=[{"entries": []}, files([]), ValueError("budget unavailable")]):
            so.capture_for_menu(self.cache, self.root, since=time.time())
        self.assertIsNone(so.read_json(self.root / "budget.json"))
        (self.cache.directory / "service").touch()
        with patch.object(so, "probe", side_effect=ValueError("files unavailable")):
            with self.assertRaisesRegex(ValueError, "files unavailable"):
                so.capture_for_menu(self.cache, self.root)

    def test_change_during_budget_check_prevents_exporting_superseded_files(self):
        def scan(repo, *args):
            if args == ("model", "budget"):
                (self.cache.directory / "service").touch()
                return budget()
            return {"entries": []} if args == ("models", "list") else files([])
        with patch.object(so, "probe", side_effect=scan):
            with self.assertRaisesRegex(ValueError, "changed during the check"):
                so.capture_for_menu(self.cache, self.root)
        self.assertFalse((self.root / "files.json").exists())

    def test_menu_uses_newer_file_failure_published_while_waiting_for_budget(self):
        with patch.dict(os.environ, PULSAR_MODEL_LIBRARY_DIR=str(self.root)):
            other_session = so.StorageCache(self.root)
        with patch.object(so, "probe", side_effect=[{"entries": []}, files([])]):
            so.try_refresh(other_session, "files", self.scope)
        refresh = so.try_refresh

        def other_session_finishes_first(cache, section, scope, **kwargs):
            self.assertEqual(section, "budget")
            with patch.object(so, "probe", side_effect=ValueError("file check unavailable")):
                refresh(other_session, "files", scope, since=time.time())
            return refresh(cache, section, scope, **kwargs)

        with patch.object(so, "try_refresh", side_effect=other_session_finishes_first), \
                patch.object(so, "probe", return_value=budget()):
            with self.assertRaisesRegex(ValueError, "file check unavailable"):
                so.capture_for_menu(self.cache, self.root)
        self.assertFalse((self.root / "files.json").exists())

    def test_slow_successful_budget_opens_controls_on_entry_and_look_again(self):
        clock = [time.time()]
        calls = []
        def scan(repo, *args):
            calls.append(args)
            if args == ("model", "budget"):
                clock[0] += so.MAX_AGE + 1
                return budget()
            return {"entries": []} if args == ("models", "list") else files([])
        with patch.object(so.time, "time", side_effect=lambda: clock[0]), patch.object(so, "probe", side_effect=scan):
            self.assertEqual(so.capture_for_menu(self.cache, self.root), 0)
            clock[0] += 1
            self.assertEqual(so.capture_for_menu(self.cache, self.root, since=clock[0]), 0)
        self.assertEqual(calls, [("models", "list"), ("model", "files"), ("model", "budget")] * 2)
        report = so.read_json(self.root / "budget.json")
        self.assertEqual(report["nodes"], budget()["nodes"])
        self.assertEqual(report["observed_at"], time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(clock[0])))


class StorageMenuSession(unittest.TestCase):
    def test_collector_with_unavailable_cache_waits_for_another_visit(self):
        with tempfile.TemporaryDirectory() as tmp:
            request = Path(tmp) / "storage-request"
            request.touch()
            starts = []
            home = Mock(returncode=0)
            ticks = iter(range(25))
            timer = Mock()

            def home_status():
                tick = next(ticks, 24)
                timer.monotonic.return_value = tick
                if tick == 12:
                    os.utime(request, ns=(1, 1))  # A later visit requests a retry.
                return 0 if tick == 24 else None

            def start(argv, **kwargs):
                if argv[0] != "bash":
                    return home
                starts.append(timer.monotonic.return_value)
                return Mock(returncode=10, **{"poll.return_value": 10})

            home.poll.side_effect = home_status
            with patch.object(menu_session.tempfile, "TemporaryDirectory", return_value=nullcontext(tmp)), \
                    patch.object(menu_session.subprocess, "Popen", side_effect=start), \
                    patch.object(menu_session.signal, "signal"), patch.object(menu_session, "time", timer):
                self.assertEqual(menu_session.session(), 0)
            self.assertEqual(starts, [0, 12])
            self.assertTrue((Path(tmp) / "storage-unavailable-1").is_file())

    def test_unavailable_cache_keeps_direct_checks_without_requesting_a_collector(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unavailable = root / "file"
            unavailable.touch()
            screen = Mock()
            screen.getmaxyx.return_value = (24, 80)
            screen.getch.return_value = ord("q")
            with patch.dict(os.environ, PULSAR_MODEL_LIBRARY_DIR=str(unavailable)):
                self.assertEqual(so.view(screen, root), 10)
                self.assertFalse((root / "storage-request").exists())
                worker = subprocess.run([sys.executable, str(so.ROOT / "scripts/storage_overview.py"), "collect"],
                                        capture_output=True, timeout=5)
                self.assertEqual(worker.returncode, 10, worker.stderr)
            topology = root / "topology.json"
            topology.write_text("{}")
            with patch.dict(os.environ, PULSAR_MODEL_LIBRARY_DIR=str(root / "library"),
                            CLUSTER_TOPOLOGY_FILE=str(topology)):
                self.assertEqual(so.view(screen, root), 0)
                self.assertTrue((root / "storage-request").is_file())

    def test_an_unusable_refresh_lock_cannot_leave_the_landing_page_waiting_forever(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            topology = root / "topology.json"
            topology.write_text("{}")
            (root / "lib" / ".storage-overview" / "refresh.lock").mkdir(parents=True)
            screen = Mock()
            screen.getmaxyx.return_value = (24, 80)
            screen.getch.return_value = ord("q")
            with patch.dict(os.environ, PULSAR_MODEL_LIBRARY_DIR=str(root / "lib"),
                            CLUSTER_TOPOLOGY_FILE=str(topology)):
                self.assertEqual(so.view(screen, root), 10)
                self.assertFalse((root / "storage-request").exists())
                screen.getch.assert_not_called()

    def test_interactive_entry_starts_one_requested_collector_and_reaps_it_on_exit(self):
        for args in ([], ["gum"]):
            with self.subTest(args=args), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                scripts = root / "scripts"
                scripts.mkdir()
                shutil.copy2(so.ROOT / "pulsar", root / "pulsar")
                shutil.copy2(so.ROOT / "scripts/menu_session.py", scripts)
                (scripts / "menu-settings.sh").touch()
                home = scripts / "home.sh"
                home.write_text('#!/bin/bash\nprintf "%s" "$PULSAR_MENU_SESSION" > session\n'
                                'read -r request && touch "$PULSAR_MENU_SESSION/storage-request"\nread -r quit\n')
                home.chmod(0o755)
                (scripts / "storage_overview.py").write_text(
                    'import os, signal, sys\nfrom pathlib import Path\n'
                    'assert sys.argv[1:] == ["collect"]\n'
                    'assert (Path(Path("session").read_text()) / "storage-request").is_file()\n'
                    'Path("collector").write_text(str(os.getpid()))\nsignal.pause()\n')
                master, slave = pty.openpty()
                proc = subprocess.Popen([str(root / "pulsar"), *args], cwd=root, stdin=slave, stdout=slave, stderr=slave)
                os.close(slave)
                try:
                    for name, key in (("session", b"storage\n"), ("collector", b"exit\n")):
                        deadline = time.monotonic() + 5
                        while not (root / name).exists() and proc.poll() is None and time.monotonic() < deadline:
                            time.sleep(.02)
                        self.assertTrue((root / name).exists(), name)
                        os.write(master, key)
                    self.assertEqual(proc.wait(timeout=5), 0)
                    self.assertFalse(Path((root / "session").read_text()).exists())
                    with self.assertRaises(ProcessLookupError):
                        os.kill(int((root / "collector").read_text()), 0)
                finally:
                    if proc.poll() is None:
                        proc.terminate()
                        proc.wait(timeout=5)
                    os.close(master)


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux node fixture")
class ExternalStorageChange(unittest.TestCase):
    def test_open_page_observes_an_acquire_from_another_pulsar_process(self):
        from tests.support.model_library_fixture import Fixture
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture = Fixture(root)
            shutil.copy2(so.ROOT / "pulsar", fixture.repo / "pulsar")
            env = dict(fixture.env, PULSAR_MENU_SESSION=tmp, TERM="xterm-256color")
            command = [sys.executable, str(fixture.repo / "scripts/storage_overview.py")]
            master, slave = pty.openpty()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 100, 0, 0))
            self.addCleanup(os.close, master)
            view = subprocess.Popen([*command, "view"], env=env, stdin=slave, stdout=slave, stderr=slave)
            os.close(slave)
            collector = None

            def wait_text(wanted):
                data = b""
                deadline = time.monotonic() + 30
                while wanted not in data and time.monotonic() < deadline:
                    if select.select([master], [], [], .2)[0]:
                        data += os.read(master, 65536)
                self.assertIn(wanted, data, data[-1500:])

            try:
                wait_text(b"waiting for first check")
                collector = subprocess.Popen([*command, "collect"], env=env, start_new_session=True)
                wait_text(b"No model in the catalog")
                result = subprocess.run([str(fixture.repo / "pulsar"), "model", "acquire", "--model-id",
                                         fixture.cfg["model_id"], "--revision", fixture.cfg["revision"],
                                         "--node", fixture.cfg["nodes"][0]["node_id"], "--yes", "--json"],
                                        cwd=fixture.repo, env=env, capture_output=True, timeout=45)
                self.assertEqual(result.returncode, 0, result.stderr)
                wait_text(fixture.cfg["model_id"].encode())
                os.write(master, b"q")
                self.assertEqual(view.wait(timeout=3), 0)
            finally:
                if collector and collector.poll() is None:
                    os.killpg(collector.pid, signal.SIGTERM)
                    collector.wait(timeout=15)
                if view.poll() is None:
                    view.terminate()
                    view.wait(timeout=3)
