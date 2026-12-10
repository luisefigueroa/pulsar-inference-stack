"""Scan branch history, including content removed before the branch tip."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCANNER = Path(__file__).resolve().parents[1] / "scripts/check_branch_privacy.py"


class BranchPrivacy(unittest.TestCase):
    def test_a_removed_credential_still_fails_without_disclosing_its_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=tmp, text=True, stderr=subprocess.PIPE).strip()

            git("init", "-q")
            git("config", "user.name", "Example")
            git("config", "user.email", "example@example.org")
            file = Path(tmp) / "example.txt"
            file.write_text("safe")
            git("add", "example.txt")
            git("commit", "-qm", "Initial")
            base = git("rev-parse", "HEAD")
            cmd = [sys.executable, str(SCANNER), "--base", base]
            clean = subprocess.run(cmd, cwd=tmp, text=True, capture_output=True)
            self.assertEqual(clean.returncode, 0, clean.stderr)
            fake = "gh" + "p_" + "A" * 36
            file.write_text(fake)
            git("commit", "-qam", "Intermediate")
            bad = git("rev-parse", "HEAD")
            file.write_text("safe")
            git("commit", "-qam", "Remove test value")
            result = subprocess.run(cmd, cwd=tmp, text=True, capture_output=True)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn(bad, result.stderr)
            self.assertIn("github-token", result.stderr)
            self.assertNotIn(fake, result.stdout + result.stderr)
