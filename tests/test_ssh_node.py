"""ssh_node leaves the caller's standard input unread.

OpenSSH reads the remote command's standard input. A caller that still
needs those bytes loses them. Serve and Models previews did: the image
check's ssh read the rest of the preview list (9a2c64d).
PULSAR_SSH_NODE_STDIN=1 is the call that sends input on purpose.
"""
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SENDS_INPUT = re.compile(r"<\s*(?!/dev/null\b)")
PIPED = re.compile(r"\|\s*(?:PULSAR_SSH_NODE_STDIN=1\s+)?ssh_node\b")


class SshNodeStdin(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.record = Path(self.tmp.name) / "read"
        stub = Path(self.tmp.name) / "ssh"
        stub.write_text('#!/bin/bash\ncat > "$RECORD"\n')
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        self.stub = stub

    def run_call(self, call, payload):
        script = """
            set -euo pipefail
            . "$1/scripts/lib.sh"
            require_cluster_nodes() { return 0; }
            CLUSTER_NODE_SSH_HOSTS=(unused host)
            PULSAR_SSH=$2
            printf '%s' "$3" | { CALL; cat; }
        """.replace("CALL", call)
        return subprocess.run(
            ["bash", "-c", script, "ssh", str(ROOT), str(self.stub), payload],
            env={**os.environ, "RECORD": str(self.record), "PYTHONDONTWRITEBYTECODE": "1"},
            text=True, capture_output=True, timeout=30)

    def test_ssh_node_leaves_the_callers_input_for_the_caller(self):
        payload = "one\ntwo\nthree\n"
        result = self.run_call("ssh_node 1 true", payload)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, payload)
        self.assertEqual(self.record.read_text(), "")

    def test_ssh_node_sends_input_only_when_asked(self):
        payload = "script-body\n"
        result = self.run_call("PULSAR_SSH_NODE_STDIN=1 ssh_node 1 python3 -", payload)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.record.read_text(), payload)

    def test_a_caller_that_sends_input_asks_for_it(self):
        offenders = []
        sources = [*(ROOT / "scripts").glob("*.sh"), *(ROOT / "cluster").glob("*.sh"), ROOT / "serve.sh"]
        for path in sources:
            for number, line in enumerate(path.read_text().splitlines(), 1):
                if "ssh_node" not in line or "ssh_node_command" in line:
                    continue
                if (SENDS_INPUT.search(line) or PIPED.search(line)) and "PULSAR_SSH_NODE_STDIN=1" not in line:
                    offenders.append(f"{path.relative_to(ROOT)}:{number}: {line.strip()}")
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
