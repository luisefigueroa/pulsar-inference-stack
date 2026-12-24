"""Local reads match the public dispatcher, including saved data and errors."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

from model_library import catalog, catalog_cache
from release_spec import immutable_io, serving, verify
from tests import test_catalog
from tests.support.topology_fixture import Fixture

ROOT = Path(__file__).resolve().parents[1]
CLOSED_STDOUT = (">&-", "<&- >&-", ">&- 2>&-", "<&- >&- 2>&-")


class LocalReads(unittest.TestCase):
    def setUp(self):
        self.fixture = test_catalog.Catalog()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root, self.repo, self.store = self.fixture.root, self.fixture.repo, self.fixture.store
        self.spec = self.fixture.add_spec()
        self.sid = self.spec["spec_id"]
        self.path = self.repo / "releases" / f"{self.sid}.json"
        self.cache = self.root / "cache"
        self.enterContext(patch.dict(os.environ, XDG_CACHE_HOME=str(self.cache), _PULSAR_CATALOG_CACHE_DIR=""))

    def checkout(self):
        # Include the real selector and both dispatchers. Keep all writes
        # (including the optional .env and clock-independent records) here.
        shutil.copy2(ROOT / "pulsar", self.repo)
        for name in ("scripts", "model_library"):
            shutil.copytree(ROOT / name, self.repo / name, symlinks=True)
        for name in ("release_spec", "cluster", "platforms", "docs"):
            (self.repo / name).symlink_to(ROOT / name, target_is_directory=True)
        self.cluster = Fixture(self.root)
        self.env = dict(self.cluster.env, PULSAR_MODEL_LIBRARY_DIR=str(self.store.root),
                        XDG_CACHE_HOME=str(self.cache), COLUMNS="44")
        self.env.pop("PULSAR_COLD_STORAGE_TEST_DOTENV")
        self.env.pop("PULSAR_COLD_ROOT", None)
        self.dotenv = self.repo / ".env"

    def command(self, *args, legacy=False):
        result = subprocess.run([str(self.repo / "pulsar"), *args], cwd=self.root, capture_output=True,
                                env=dict(self.env, PULSAR_LOCAL_READS="legacy" if legacy else ""), timeout=30)
        return result.returncode, result.stdout, result.stderr

    def compare(self, *args, status=0, warm=False):
        expected = self.command(*args, legacy=True)
        self.assertEqual(expected[0], status, expected[2])
        self.assertEqual(self.command(*args), expected)
        if warm:
            self.assertEqual(self.command(*args), expected)
        self.assertEqual(self.cluster.calls(), [])
        return expected[1:]

    def test_invoked_checkout_wins_even_if_it_is_second_in_pythonpath(self):
        self.checkout()
        other = self.root / "other"
        shutil.copytree(self.repo, other, symlinks=True, ignore=shutil.ignore_patterns("releases"))
        (other / "releases").mkdir()
        # Use the real interpreter. The fixture's Python shim imports a
        # topology module of its own before running the selected command.
        self.env["PATH"] = os.environ["PATH"]
        self.env["PYTHONPATH"] = os.pathsep.join([str(other), str(self.repo)])
        for words in (("list",), ("show", self.sid)):
            with self.subTest(words=words):
                output, _ = self.compare("models", *words, "--json", warm=True)
                self.assertEqual([row["spec_id"] for row in json.loads(output)["entries"]], [self.sid])
        # An incompatible formatter in another checkout must never run.
        (other / "scripts/terminal_format.py").write_text('raise RuntimeError("other checkout")\n')
        (other / "model_library/catalog_menu.py").write_text('raise RuntimeError("other checkout")\n')
        for command in (("models", "show", self.sid[:12]), ("help", "terms"),
                        ("contract", "--json"), ("topology", "show")):
            with self.subTest(command=command):
                self.compare(*command)

    def test_dotenv_sees_the_same_script_name_and_positional_arguments(self):
        self.checkout()
        self.fixture.observe(self.spec, checked_at=None, local_state="changed")
        self.env.update(PULSAR_MODEL_LIBRARY_DIR="missing", CLUSTER_TOPOLOGY_FILE="missing")
        self.dotenv.write_text('printf "%s\\n" "$0" "$@" >&2\n'
                               'PULSAR_MODEL_LIBRARY_DIR="$(dirname "$0")/../../state"\n'
                               'CLUSTER_TOPOLOGY_FILE="$(dirname "$0")/../../topology.json"\n')
        output, _ = self.compare("models", "list", "--json")
        self.assertEqual(json.loads(output)["entries"][0]["local_state"], "changed")
        self.compare("models", "show", self.sid[:12])
        self.compare("topology", "show", "--json")

    def test_dotenv_exit_stops_dispatch_even_when_successful(self):
        self.checkout()
        for status in (0, 17):
            self.dotenv.write_text(f'echo before-exit\nexit {status}\n')
            for command in ("models list", "topology show"):
                with self.subTest(command=command, status=status):
                    output, _ = self.compare(*command.split(), "--json", status=status)
                    self.assertEqual(output, b"before-exit\n")
        self.assertFalse(self.cache.exists())

    def test_dotenv_keeps_the_logical_checkout_path(self):
        self.checkout()
        self.fixture.observe(self.spec, checked_at=None, local_state="changed")
        site = self.root / "site"
        site.mkdir()
        (site / "library").symlink_to(self.store.root, target_is_directory=True)
        (site / "saved-topology.json").symlink_to(self.cluster.path)
        (site / "checkout").symlink_to(self.repo, target_is_directory=True)
        self.repo = site / "checkout"
        self.dotenv.write_text('printf "%s\\n" "$0" "$REPO_DIR" "$PWD" >&2\n'
                               'PULSAR_MODEL_LIBRARY_DIR="$(dirname "$REPO_DIR")/library"\n'
                               'CLUSTER_TOPOLOGY_FILE="$(dirname "$PWD")/saved-topology.json"\n')
        output, _ = self.compare("models", "list", "--json")
        self.assertEqual(json.loads(output)["entries"][0]["local_state"], "changed")
        self.compare("topology", "show", "--json")

    def test_dotenv_directory_change_applies_to_relative_settings(self):
        self.checkout()
        self.fixture.observe(self.spec, checked_at=None, local_state="changed")
        self.dotenv.write_text('cd ..\nPULSAR_MODEL_LIBRARY_DIR=state\nCLUSTER_TOPOLOGY_FILE=topology.json\n')
        output, _ = self.compare("models", "list", "--json")
        self.assertEqual(json.loads(output)["entries"][0]["local_state"], "changed")
        self.compare("topology", "show", "--json")

    def test_dotenv_cache_location_respects_benchmark_redirection(self):
        self.checkout()
        self.env["SITE_ROOT"] = str(self.root)
        self.dotenv.write_text('XDG_CACHE_HOME="$SITE_ROOT/site cache"\n')
        self.compare("models", "list", "--json")
        self.assertTrue((self.root / "site cache/pulsar/catalog").is_dir())
        self.assertFalse(self.cache.exists())
        self.env["_PULSAR_CATALOG_CACHE_DIR"] = str(self.root / "temporary")
        self.dotenv.write_text('XDG_CACHE_HOME="$SITE_ROOT/other"\nunset _PULSAR_CATALOG_CACHE_DIR\n')
        self.compare("models", "list", "--json")
        self.assertTrue((self.root / "temporary").is_dir())
        self.assertFalse((self.root / "other").exists())

    def compare_standard_streams(self, closures):
        def read(mode):
            return subprocess.run(["bash", "-c", 'exec "$@" ' + closures, "fixture",
                                   str(self.repo / "pulsar"), "models", "list", "--json"],
                                  env=dict(self.env, PULSAR_LOCAL_READS=mode),
                                  cwd=self.root, capture_output=True, timeout=15)

        old, new = read("legacy"), read("")
        self.assertEqual((new.returncode, new.stdout, new.stderr),
                         (old.returncode, old.stdout, old.stderr))
        return new

    def test_dotenv_closed_standard_streams_and_binary_output(self):
        self.checkout()
        self.env["PATH"] = os.environ["PATH"]
        self.dotenv.write_text('printf "site banner\\0XDG_CACHE_HOME\\0unexpected\\0\\0"\n'
                               'bash -c \'printf "child banner\\0HOME\\0unexpected\\0\\0"\'\n')
        for closures in CLOSED_STDOUT:
            with self.subTest(closures=closures):
                self.compare_standard_streams(closures)
        for closures in ("<&-", "2>&-", "<&- 2>&-", ""):
            with self.subTest(closures=closures):
                new = self.compare_standard_streams(closures)
                self.assertEqual(new.returncode, 0)
                self.assertTrue(new.stdout.startswith(b"site banner\0XDG_CACHE_HOME\0unexpected\0\0"
                                                      b"child banner\0HOME\0unexpected\0\0"))
                self.assertTrue((self.cache / "pulsar/catalog").is_dir())

    def test_dotenv_write_error_stops_before_cache_creation(self):
        self.checkout()
        self.env["PATH"] = os.environ["PATH"]
        # A shell or a utility can reopen a closed descriptor at startup.
        # Close it inside the writer and require an actual bad-descriptor error.
        self.dotenv.write_text("""python3 - > /dev/null <<'PY'
import errno, os
os.close(1)
try:
    os.write(1, b"site banner")
except OSError as error:
    if error.errno != errno.EBADF:
        raise
    raise SystemExit(1)
PY
""")
        for closures in CLOSED_STDOUT:
            with self.subTest(closures=closures):
                new = self.compare_standard_streams(closures)
                self.assertEqual(new.returncode, 1)
                self.assertFalse(self.cache.exists())

    def test_invalid_settings_are_rejected_before_changing_directory(self):
        from scripts import local_reads

        path = self.root / "settings"
        path.touch()
        valid_directory = os.fsencode(self.root) + b"\n\0"
        for data in (b"banner\n\0\0", valid_directory + b"HOME\0truncated\0",
                     valid_directory + b"HOME\0one\0HOME\0two\0\0",
                     valid_directory + b"UNEXPECTED\0value\0\0"):
            def reply(*args, file_actions):
                os.write(file_actions[0][1], data)
                return 17

            with self.subTest(data=data), patch.dict(os.environ, PULSAR_SELFTEST="1",
                                                     PULSAR_COLD_STORAGE_TEST_DOTENV=str(path)), \
                    patch.object(os, "posix_spawnp", side_effect=reply), \
                    patch.object(os, "waitpid", return_value=(17, 0)), \
                    patch.object(os, "chdir") as change, patch.object(sys, "stderr"):
                self.assertEqual(local_reads.load_settings("models", ["list"]), 1)
                change.assert_not_called()

    def test_dotenv_home_selects_the_default_cache(self):
        self.checkout()
        process, site = self.root / "process", self.root / "site"
        process.mkdir()
        site.mkdir()
        self.env.update(HOME=str(process), SITE_HOME=str(site))
        self.dotenv.write_text('unset XDG_CACHE_HOME\nHOME="$SITE_HOME"\n')
        self.compare("models", "list", "--json", warm=True)
        self.assertTrue((site / ".cache/pulsar/catalog").is_dir())
        self.assertFalse((process / ".cache").exists())
        self.assertFalse(self.cache.exists())
        self.dotenv.write_text('HOME="$SITE_HOME"\n')
        self.compare("models", "list", "--json")
        self.assertTrue((self.cache / "pulsar/catalog").is_dir())

    def test_cache_accepts_only_ancestor_links_of_the_configured_base(self):
        physical, alias = self.root / "physical", self.root / "alias"
        physical.mkdir()
        alias.symlink_to(physical, target_is_directory=True)
        for key in ("HOME", "XDG_CACHE_HOME"):
            base = physical / key
            base.mkdir()
            with self.subTest(key=key), patch.dict(os.environ, {"XDG_CACHE_HOME": "", key: str(alias / key)}), \
                    patch.object(verify, "verify_spec", wraps=verify.verify_spec) as verify_call:
                for _ in range(2):
                    self.assertEqual(catalog_cache.SpecCache(self.repo).load(self.path), self.spec)
                verify_call.assert_called_once()
                cache = base / ".cache" if key == "HOME" else base
                self.assertTrue((cache / "pulsar/catalog").is_dir())

    def test_cache_does_not_follow_links_below_the_base_or_create_missing_homes(self):
        redirect = self.root / "outside"
        redirect.mkdir()
        home = self.root / "home"
        home.mkdir()
        (home / ".cache").symlink_to(redirect, target_is_directory=True)
        xdg = self.root / "xdg"
        xdg.mkdir()
        (xdg / "pulsar").symlink_to(redirect, target_is_directory=True)
        absent = self.root / "absent"
        for key, value in (("HOME", home), ("HOME", absent), ("XDG_CACHE_HOME", xdg),
                           ("XDG_CACHE_HOME", absent / "cache"), ("XDG_CACHE_HOME", home / "../escaped")):
            with self.subTest(value=value), patch.dict(os.environ, {"XDG_CACHE_HOME": "", key: str(value)}):
                self.assertIsNone(catalog_cache.SpecCache(self.repo).root)
        self.assertEqual(list(redirect.iterdir()), [])
        self.assertFalse(absent.exists())
        self.assertFalse((self.root / "escaped").exists())

    def test_cold_and_warm_catalog_and_fresh_saved_records(self):
        self.checkout()
        self.fixture.add_spec(historical=True)
        self.fixture.add_spec(guarded=True)
        self.fixture.add_spec(speculative=True)
        model = self.spec["recipe"]["model"]
        mid = model["snapshot_manifest"]["manifest_id"]
        self.fixture.put_view(self.sid, "fixture-node-0", 0, mid)
        self.store.put("archives", mid, {"verified": True, "snapshot_manifest_id": mid})
        self.fixture.observe(self.spec, checked_at=None, local_state="changed")
        first, _ = self.compare("models", "list", "--json", warm=True)
        self.assertEqual(len(json.loads(first)["entries"]), 4)
        self.compare("models", "list")
        self.compare("models", "show", self.sid, "--json", warm=True)
        _, notice = self.compare("models", "show", self.sid[:12])
        self.assertIn(self.sid.encode()[:12], notice)
        self.fixture.observe(self.spec, checked_at=None, local_state="ready")
        self.fixture.put_view("a" * 64, "fixture-node-1", 1, mid)
        second, _ = self.compare("models", "list", "--json")
        self.assertNotEqual(first, second)
        self.store.put("observations", self.sid, {})
        self.compare("models", "list", "--json", status=2)

    def test_dispatch_errors_and_prefixes(self):
        self.checkout()
        for args in (("models", "show"), ("models", "show", self.sid[:12], "--json"),
                     ("models", "show", self.sid[:5]), ("models", "list", "--unknown"),
                     ("topology", "show", "--extra"), ("help", "unknown"), ("contract", "--unknown")):
            with self.subTest(args=args):
                self.compare(*args, status=2)
        self.compare("topology", "show", "--help")
        self.compare("models", "show", "--help")
        self.compare("contract", "--json")
        self.compare("help", "terms")
        self.path.write_text("{")
        self.compare("models", "show", self.sid, "--json", status=2)

    def test_site_settings_and_platform_errors(self):
        self.checkout()
        self.fixture.observe(self.spec, checked_at=None, local_state="changed")
        self.env.update(PULSAR_MODEL_LIBRARY_DIR="missing", CLUSTER_TOPOLOGY_FILE="missing")
        self.compare("topology", "show", "--json", status=1)
        self.dotenv.write_text('base="$REPO_DIR/.."\nPULSAR_MODEL_LIBRARY_DIR=""\n'
                               'MODEL_LIBRARY_DIR="$base/state"\nCLUSTER_TOPOLOGY_FILE="$base/topology.json"\n'
                               'PULSAR_COLD_ROOT="/archive with spaces"\nCOLUMNS=62\n')
        self.compare("topology", "show")
        self.compare("topology", "show", "--json")
        data, _ = self.compare("models", "list", "--json")
        self.assertEqual(json.loads(data)["entries"][0]["local_state"], "changed")
        self.compare("models", "show", self.sid)
        self.env["PULSAR_COLD_ROOT"] = ""
        self.compare("models", "list")
        self.dotenv.write_text('echo "site diagnostic" >&2\necho "site banner"\nCOLUMNS=56\n')
        self.compare("models", "show", self.sid[:12])
        self.dotenv.write_text('PULSAR_PLATFORM_FILE="relative"\nPULSAR_VERBOSE=1\n')
        self.compare("models", "list", "--json", status=1)
        self.dotenv.unlink()
        self.dotenv.symlink_to(self.root / "missing")
        self.compare("models", "show", self.sid[:4], status=2)
        self.compare("models", "show", self.sid[:12], status=1)
        self.compare("topology", "show", "--json", status=1)
        self.compare("topology", "show", "--help")
        self.env["PULSAR_COLD_STORAGE_TEST_DOTENV"] = "relative"
        self.compare("models", "list", status=1)

    def test_one_python_program_and_no_shell_libraries(self):
        self.checkout()
        self.dotenv.write_text('PULSAR_MODEL_LIBRARY_DIR="$PWD/../state"\nPULSAR_LOCAL_READS=legacy\n')
        (self.repo / "scripts/lib.sh").write_text("exit 97\n")
        log = self.root / "python-starts"
        wrapper = self.root / "python3"
        wrapper.write_text('#!/bin/sh\necho python >>"$LOG"\nexec "$PYTHON" "$@"\n')
        wrapper.chmod(0o700)
        self.env.update(PATH=str(self.root) + os.pathsep + self.env["PATH"], PYTHON=sys.executable, LOG=str(log))
        for args in (("models", "list", "--json"), ("models", "show", self.sid[:12]),
                     ("topology", "show", "--json"), ("contract", "--json"), ("help", "terms")):
            with self.subTest(args=args):
                log.write_text("")
                status, _, error = self.command(*args)
                self.assertEqual(status, 0, error)
                self.assertEqual(log.read_text().splitlines(), ["python"])
        self.dotenv.write_text("PULSAR_LOCAL_READS=fast\n")
        self.assertEqual(self.command("models", "list", legacy=True)[0], 97)
        self.assertFalse(self.store.root.exists())
        self.assertFalse((self.repo / ".pulsar").exists())

    def test_views_scanned_once_and_only_reads_opt_in(self):
        from model_library import controller

        self.fixture.add_spec(guarded=True)
        with patch.object(self.store, "views", wraps=self.store.views) as views:
            rows = catalog.entries(self.repo, self.store, cache=True)
            self.assertEqual(len(rows), 2)
            views.assert_called_once_with()
        with patch.object(catalog_cache.SpecCache, "load", side_effect=AssertionError("cache used")):
            self.assertEqual(catalog.entries(self.repo, self.store), rows)
            self.assertEqual(verify.load_spec(self.path), self.spec)
            self.assertEqual(serving.load_spec(self.path), self.spec)
            self.assertEqual(controller.resolve(self.repo, {"spec_id": self.sid})["spec"], self.spec)
            self.path.write_text(self.path.read_text().replace(self.sid, "a" * 64))
            with self.assertRaisesRegex(ValueError, "spec_id"):
                controller.resolve(self.repo, {"spec_id": self.sid})

    def test_edit_with_same_size_and_mtime_and_changed_verifier(self):
        cache = catalog_cache.SpecCache(self.repo)
        with patch.object(verify, "verify_spec", wraps=verify.verify_spec) as check:
            self.assertEqual(cache.load(self.path), self.spec)
            self.assertEqual(catalog_cache.SpecCache(self.repo).load(self.path), self.spec)
            self.assertEqual(check.call_count, 1)
            with patch.object(catalog_cache, "verifier_digest", return_value=b"changed"):
                self.assertEqual(catalog_cache.SpecCache(self.repo).load(self.path), self.spec)
                self.assertEqual(check.call_count, 2)
            # Restore the original verifier receipt before the edit.
            self.assertEqual(cache.load(self.path), self.spec)
            self.assertEqual(check.call_count, 3)
        before = self.path.stat()
        self.path.write_text(self.path.read_text().replace(self.sid, "a" * 64))
        os.utime(self.path, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual((self.path.stat().st_size, self.path.stat().st_mtime_ns),
                         (before.st_size, before.st_mtime_ns))
        # Even on a filesystem that reports no metadata change, the new
        # content has to pass the canonical verifier.
        with patch.object(catalog_cache, "metadata", return_value=catalog_cache.metadata(before)), \
                self.assertRaisesRegex(ValueError, "spec_id"):
            cache.load(self.path)

    def test_metadata_edit_keeps_identity_but_invalidates_the_cached_verification(self):
        self.checkout()
        self.compare("models", "list", "--json")
        self.spec["state"] = "released"
        self.path.write_text(json.dumps(self.spec))
        data, _ = self.compare("models", "show", self.sid, "--json", warm=True)
        self.assertEqual(json.loads(data)["entries"][0]["state"], "released")
        self.spec["state"] = "invalid"
        self.path.write_text(json.dumps(self.spec))
        self.compare("models", "list", "--json", status=2)

    def test_bad_private_cache_falls_back_to_verification(self):
        cache = catalog_cache.SpecCache(self.repo)
        cache.load(self.path)
        receipt, = cache.root.iterdir()
        self.assertEqual((cache.root.stat().st_mode & 0o777, receipt.stat().st_mode & 0o777), (0o700, 0o600))
        self.assertRegex(receipt.read_text(), r'^"[0-9a-f]{64}"\n$')
        receipt.write_text("incomplete")
        with patch.object(verify, "verify_spec", wraps=verify.verify_spec) as check:
            self.assertEqual(cache.load(self.path), self.spec)
            check.assert_called_once()
        target = self.root / "outside"
        target.write_text("unchanged")
        receipt.unlink()
        receipt.symlink_to(target)
        self.assertEqual(cache.load(self.path), self.spec)
        self.assertEqual(target.read_text(), "unchanged")
        self.assertTrue(receipt.is_symlink())
        link = self.root / "redirect"
        link.symlink_to(self.root, target_is_directory=True)
        for directory in (link, "relative", target):
            with patch.dict(os.environ, XDG_CACHE_HOME=str(directory)):
                fallback = catalog_cache.SpecCache(self.repo)
                self.assertIsNone(fallback.root)
                self.assertEqual(fallback.load(self.path), self.spec)
        self.assertFalse((self.root / "pulsar").exists())

    def test_directory_scan_still_rechecks_files(self):
        folder = self.root / "candidate"
        folder.mkdir(mode=0o700)
        member = folder / "record"
        member.write_bytes(b"first")
        member.chmod(0o600)
        fd, snapshot = immutable_io.open_and_scan_immutable_directory(folder)
        self.addCleanup(os.close, fd)
        self.addCleanup(snapshot.close)
        self.assertEqual(snapshot.file_bytes("record"), b"first")
        immutable_io.recheck_immutable_directory(fd, snapshot, folder)
        member.write_bytes(b"later")
        with self.assertRaises(immutable_io.ImmutableDescriptorDirectoryError):
            immutable_io.recheck_immutable_directory(fd, snapshot, folder)
