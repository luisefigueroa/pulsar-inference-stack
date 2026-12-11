"""Scan branch history, including content removed before the branch tip."""
import os
import subprocess
import textwrap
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

    def test_default_branch_without_previous_tip_scans_reachable_history(self):
        workflow = SCANNER.parents[1] / ".github/workflows/branch-privacy.yml"
        run_step = textwrap.dedent(workflow.read_text().split("        run: |\n")[1])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)

            git("init", "-q", "-b", "main")
            git("config", "user.name", "Example")
            git("config", "user.email", "example@example.org")
            git("commit", "--allow-empty", "-qm", "Base")
            git("update-ref", "refs/remotes/origin/main", "HEAD")
            file = root / "example"
            file.write_text("gh" + "p_" + "A" * 36)
            git("add", "example")
            git("commit", "-qm", "Initial")
            file.write_text("safe")
            git("commit", "-qam", "Update")
            (root / "scripts").mkdir()
            (root / "scripts/check_branch_privacy.py").symlink_to(SCANNER)
            for before, branch in (("0" * 40, "main"), ("1" * 40, "main"), ("HEAD^", "topic")):
                with self.subTest(before=before):
                    result = subprocess.run(["bash", "-e", "-c", run_step], cwd=root,
                        env={**os.environ, "BEFORE": before, "AFTER": "HEAD", "DEFAULT_BRANCH": "main",
                             "GITHUB_REF_NAME": branch}, text=True, capture_output=True)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn("github-token", result.stderr)
