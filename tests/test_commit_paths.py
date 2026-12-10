"""Verify the named-path commit boundary in an isolated Git repository."""
import os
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
            git("commit", "--allow-empty", "-qm", "Base")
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
            env = dict(os.environ, PULSAR_STACK_EXECUTABLE=str(checker))
            def commit(*paths):
                return subprocess.run([sys.executable, str(ROOT / "scripts/commit_paths.py"), "-m", "Example",
                                       "--", *paths], cwd=root, env=env, capture_output=True, text=True)
            file = root / "selected"
            file.write_text("sensitive\n")
            for invalid in ((), ("-A",), (".",)):
                self.assertNotEqual(commit(*invalid).returncode, 0)
            self.assertEqual(commit("selected").returncode, 1)
            self.assertEqual(git("diff", "--cached", "--name-only"), "selected\n")
            file.write_text("safe\n")
            flag = root / "usage-error"
            flag.touch()
            self.assertEqual(commit("selected").returncode, 2)
            flag.unlink()
            file.write_text("trailing  \n")
            self.assertNotEqual(commit("selected").returncode, 0)
            file.write_text("safe\n")
            (root / "other").write_text("other\n")
            git("add", "other")
            self.assertNotEqual(commit("selected").returncode, 0)
            self.assertEqual(git("rev-parse", "HEAD"), base)
            git("restore", "--staged", "--", "other")
            result = commit("selected")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(git("diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"), "selected\n")
            self.assertEqual(git("diff", "--cached", "--name-only"), "")
