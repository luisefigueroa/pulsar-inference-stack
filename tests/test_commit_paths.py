"""Verify the named-path commit boundary in an isolated Git repository."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class CommitPaths(unittest.TestCase):
    def test_checks_gate_the_commit_and_preserve_staged_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=root, text=True, stderr=subprocess.PIPE)
            git("init", "-q")
            git("config", "user.name", "Example")
            git("config", "user.email", "example@example.org")
            deleted = root / "deleted"
            deleted.write_text("delete me")
            git("add", "deleted")
            git("commit", "-qm", "Base")
            git("rm", "-q", "--", "deleted")
            base = git("rev-parse", "HEAD")
            scripts = root / "scripts"
            scripts.mkdir()
            checker = scripts / "check_publishable_privacy.py"
            test_checker = """#!/usr/bin/env python3
import subprocess, sys
from pathlib import Path
if Path('usage-error').exists(): sys.exit(2)
data = subprocess.check_output(['git','show',':selected'])
sys.exit(1 if b'sensitive' in data else 0)
"""
            checker.write_text(test_checker)
            checker.chmod(0o700)
            def commit(*paths):
                return subprocess.run([sys.executable, str(ROOT / "scripts/commit_paths.py"), "-m", "Example",
                                       "--", *paths], cwd=root, capture_output=True, text=True)
            file = root / "selected"
            file.write_text("sensitive\n")
            for invalid in ((), ("-A",), (".",)):
                self.assertNotEqual(commit(*invalid).returncode, 0)
            self.assertIn("Restage failed", commit("missing").stderr)
            result = commit("selected", "deleted")
            self.assertEqual(result.returncode, 1)
            self.assertIn("Privacy check failed (exit 1)", result.stderr)
            self.assertEqual(git("diff", "--cached", "--name-only"), "deleted\nselected\n")
            file.write_text("safe\n")
            flag = root / "usage-error"
            flag.touch()
            result = commit("selected", "deleted")
            self.assertEqual(result.returncode, 2)
            self.assertIn("Privacy check failed (exit 2)", result.stderr)
            flag.unlink()
            file.write_text("trailing  \n")
            result = commit("selected", "deleted")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Whitespace check failed", result.stderr)
            file.write_text("safe\n")
            (root / "other").write_text("other\n")
            git("add", "other")
            self.assertNotEqual(commit("selected", "deleted").returncode, 0)
            self.assertEqual(git("rev-parse", "HEAD"), base)
            git("restore", "--staged", "--", "other")
            git("config", "diff.ignoreSubmodules", "all")
            git("update-index", "--add", "--cacheinfo", f"160000,{base.strip()},module")
            self.assertNotEqual(commit("selected", "deleted").returncode, 0)
            self.assertEqual(git("rev-parse", "HEAD"), base)
            git("restore", "--staged", "--", "module")
            git("config", "core.ignorecase", "true")
            # A user may type a different case for a deletion already in the index.
            if not (root / "SELECTED").exists():
                file.write_text("unstaged work\n")
                self.assertNotEqual(commit("SELECTED", "deleted").returncode, 0)
                self.assertEqual(git("rev-parse", "HEAD"), base)
                self.assertEqual(git("show", ":selected"), "safe\n")
                file.write_text("safe\n")
            collision = root / "DELETED"
            collision.write_text("distinct")
            if not deleted.exists():
                self.assertNotEqual(commit("selected", "DELETED").returncode, 0)
                self.assertEqual(git("rev-parse", "HEAD"), base)
            collision.unlink()
            hooks = root / "custom hooks"
            hooks.mkdir()
            git("config", "core.hooksPath", str(hooks))
            hook = hooks / "pre-commit"
            hook.write_text("#!/bin/sh\ngit add -- other\n")
            hook.chmod(0o700)
            result = commit("selected", "DELETED")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Commit failed", result.stderr)
            self.assertEqual(git("rev-parse", "HEAD"), base)
            hook.write_text("#!/bin/sh\necho checked > hook-ran\n")
            transaction = hooks / "reference-transaction"
            transaction.write_text('#!/bin/sh\ncat >/dev/null\necho "$1" >> hook-states\n')
            transaction.chmod(0o700)
            result = commit("selected", "DELETED")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((root / "hook-ran").is_file())
            self.assertIn("committed", (root / "hook-states").read_text().splitlines())
            self.assertEqual(git("diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"), "deleted\nselected\n")
            self.assertEqual(git("diff", "--cached", "--name-only"), "")

    def test_explicit_case_rename_and_concurrent_branch_change(self):
        for scenario in ("rename", "recreated", "concurrent", "switch", "signature-display"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                def git(*args):
                    return subprocess.check_output(["git", *args], cwd=root, text=True).strip()
                git("init", "-q")
                git("config", "user.name", "Example")
                git("config", "user.email", "example@example.org")
                git("config", "core.ignorecase", "true")
                (root / "old.txt").write_text("old")
                (root / "other").write_text("original")
                git("add", "old.txt", "other")
                git("commit", "-qm", "Initial")
                base = git("rev-parse", "HEAD")
                scripts = root / "scripts"
                scripts.mkdir()
                checker = scripts / "check_publishable_privacy.py"
                checker.write_text("#!/usr/bin/env python3\n")
                if scenario == "concurrent":
                    (root / "other").write_text("concurrent")
                    (root / "selected").write_text("change")
                    checker.write_text(checker.read_text() + "import os, subprocess\n"
                        "env=dict(os.environ); env.pop('GIT_INDEX_FILE', None)\n"
                        "subprocess.run(['git','commit','-qm','Concurrent','--','other'],env=env,check=True)\n")
                    paths = ["selected"]
                elif scenario == "switch":
                    (root / "selected").write_text("change")
                    checker.write_text(checker.read_text() + "import subprocess\n"
                                       "subprocess.run(['git','switch','-qc','other-branch'],check=True)\n")
                    paths = ["selected"]
                elif scenario == "signature-display":
                    git("config", "log.showSignature", "true")
                    (root / "selected").write_text("new")
                    paths = ["selected"]
                else:
                    git("mv", "old.txt", "OLD.txt")
                    paths = ["old.txt", "OLD.txt"]
                    if scenario == "recreated":
                        if (root / "old.txt").exists():
                            continue
                        (root / "old.txt").write_text("new bytes")

                checker.chmod(0o700)
                def commit(named):
                    return subprocess.run([sys.executable, str(ROOT / "scripts/commit_paths.py"), "-m", "Example",
                                           "--", *named], cwd=root,
                                          capture_output=True, text=True)
                if scenario == "rename":
                    self.assertNotEqual(commit(paths[:1]).returncode, 0)
                    self.assertEqual(git("rev-parse", "HEAD"), base)
                    result = commit(paths)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(git("ls-tree", "--name-only", "HEAD").splitlines(), ["OLD.txt", "other"])
                elif scenario == "signature-display":
                    result = commit(paths)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(git("show", "HEAD:selected"), "new")
                elif scenario == "recreated":
                    self.assertNotEqual(commit(paths).returncode, 0)
                    self.assertEqual(git("rev-parse", "HEAD"), base)
                    self.assertEqual((root / "old.txt").read_text(), "new bytes")
                elif scenario == "switch":
                    self.assertNotEqual(commit(paths).returncode, 0)
                    self.assertEqual(git("rev-parse", "HEAD"), base)
                    self.assertEqual(git("branch", "--show-current"), "other-branch")
                else:
                    self.assertNotEqual(commit(paths).returncode, 0)
                    self.assertEqual(git("log", "-1", "--format=%s"), "Concurrent")
                    self.assertEqual(git("show", "HEAD:other"), "concurrent")
