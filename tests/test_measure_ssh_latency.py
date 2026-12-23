"""The SSH latency script: only its own connection, no false warm run, no target in the output."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/measure-ssh-latency.sh"
TARGET = "someone@private-target"

# An ssh that keeps the shared connection as a socket file. SSH_LOSES_AFTER:
# the shared connection is gone after that many commands over it.
SSH = r'''#!%s
import json, os, socket, sys
args = sys.argv[1:]
root = os.environ["SSH_DOUBLE"]
with open(root + "/calls.jsonl", "a") as stream:
    stream.write(json.dumps(args) + "\n")
options = dict(args[i + 1].split("=", 1) for i, word in enumerate(args[:-1]) if word == "-o")
path = args[args.index("-S") + 1] if "-S" in args else options.get("ControlPath")
if args == ["-V"]:
    print("OpenSSH_9.0p1, LibreSSL 3.3.6", file=sys.stderr)
elif "-O" in args:
    os.unlink(path)
elif "-M" in args:
    socket.socket(socket.AF_UNIX).bind(path)
elif path == "none":
    if os.environ.get("SSH_REFUSES"):
        print("someone@private-target: Permission denied", file=sys.stderr)
        sys.exit(255)
    if "SSH_CONNECTION" in args[-1]:
        print("198.51.100.7 50000 " + os.environ["SSH_ADDRESS"] + " 22")
else:
    if not os.path.exists(path):
        sys.exit(255)
    used = root + "/used"
    count = int(open(used).read()) + 1 if os.path.exists(used) else 1
    open(used, "w").write(str(count))
    if count == int(os.environ.get("SSH_LOSES_AFTER", 0)):
        os.unlink(path)
'''


class Latency(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        double = self.root / "bin/ssh"
        double.parent.mkdir()
        double.write_text(SSH % sys.executable)
        double.chmod(0o755)

    def measure(self, *args, target=(TARGET,), **env):
        return subprocess.run(["bash", str(SCRIPT), *args, *target], capture_output=True, text=True, timeout=120,
                              env={**os.environ, "PATH": f"{self.root}/bin:{os.environ['PATH']}",
                                   "SSH_DOUBLE": str(self.root), "SSH_ADDRESS": "203.0.113.9", **env})

    def calls(self):
        path = self.root / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_cold_and_warm_are_measured_apart_over_its_own_socket(self):
        result = self.measure("--runs", "3", "--label", "lan")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r"cold, new connection +median [\d.]+ ms, .*3 runs, 0 failed")
        self.assertRegex(result.stdout, r"warm, shared connection +median [\d.]+ ms, .*3 runs, 0 failed")
        self.assertNotIn("warning", result.stdout)
        calls = [args for args in self.calls() if args != ["-V"]]
        opened, = [args for args in calls if "-M" in args]
        socket = opened[opened.index("-S") + 1]
        self.assertRegex(socket, r"\A/tmp/pulsar-ssh\.\w{6}/s\Z")
        for args in calls:
            words = " ".join(args)
            if args is opened or "-O" in args:
                self.assertEqual(args[args.index("-S") + 1], socket)
            else:
                # Never the operator's own shared connection.
                self.assertIn("ControlMaster=no", words)
                self.assertTrue("ControlPath=none" in words or f"ControlPath={socket}" in words, words)
            if "-O" not in args:
                self.assertIn("BatchMode=yes", words)
                self.assertIn("StrictHostKeyChecking=yes", words)
        closed = [args for args in calls if "-O" in args]
        self.assertEqual([args[args.index("-O") + 1] for args in closed], ["exit"])
        self.assertIs(calls[-1], closed[0])
        self.assertFalse(Path(socket).parent.exists())
        remote = {args[-1] for args in calls if args is not opened and "-O" not in args}
        self.assertEqual(remote, {"true", 'printf "%s\\n" "$SSH_CONNECTION"'})

    def test_a_lost_shared_connection_never_counts_as_warm(self):
        result = self.measure("--runs", "4", SSH_LOSES_AFTER="3")
        self.assertEqual(result.returncode, 1)
        # One of the three commands that ran only checked the connection.
        self.assertRegex(result.stdout, r"warm, shared connection .*2 runs, 2 failed")
        for args in self.calls():
            if any(word.startswith("ControlPath=/tmp/") for word in args):
                self.assertIn("ProxyCommand=false", args)

    def test_the_output_never_names_the_target(self):
        for env, status in (({}, 0), ({"SSH_REFUSES": "1"}, 2)):
            with self.subTest(env=env):
                result = self.measure("--runs", "1", **env)
                self.assertEqual(result.returncode, status)
                for value in ("someone", "private-target", "203.0.113.9", "198.51.100.7", os.uname().nodename):
                    self.assertNotIn(value, result.stdout + result.stderr)

    def test_the_path_comes_from_the_address_the_target_saw(self):
        tailscale = ".".join(("100", "101", "7", "9"))
        for address, label, path, warns in ((tailscale, "tailscale", "tailscale", False),
                                            (tailscale, "lan", "tailscale", True),
                                            ("203.0.113.9", "tailscale", "other", True),
                                            ("203.0.113.9", "lan", "other", False)):
            with self.subTest(address=address, label=label):
                output = self.measure("--runs", "1", "--label", label, SSH_ADDRESS=address).stdout
                self.assertIn(f"path: {label} (from the address the target saw: {path})", output)
                self.assertEqual("warning" in output, warns)

    def test_mistakes_connect_nowhere(self):
        for args, target in ((("--runs", "0"), (TARGET,)), (("--runs", "x"), (TARGET,)), (("--label", "x"), (TARGET,)),
                             (("--what",), (TARGET,)), ((), ()), ((), (TARGET, "other")), (("--runs",), ())):
            with self.subTest(args=args, target=target):
                result = self.measure(*args, target=target)
                self.assertEqual((result.returncode, result.stdout), (2, ""))
                self.assertNotIn(TARGET, result.stderr)
        self.assertEqual(self.calls(), [])

    def test_help_needs_no_target(self):
        result = self.measure("--help", target=())
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertTrue(result.stdout.startswith("Measure what one empty SSH command costs"))
        self.assertNotIn("set -u", result.stdout)

    def test_it_uses_nothing_newer_than_the_bash_of_macos(self):
        # Bash 3.2 has none of these; CI has no Bash 3.2 to run it with.
        body = "\n".join(line for line in SCRIPT.read_text().splitlines() if not line.lstrip().startswith("#"))
        for newer in (r"\bmapfile\b", r"\breadarray\b", r"declare -[An]", r"local -n", r"\$\{\w+(,,?|\^\^?)\}",
                      r"&>>", r"\|&", r"EPOCH", r"\bwait -n\b", r"\$\{\w+@", r"printf '%\(", r"exec \{\w+\}[<>]"):
            self.assertIsNone(re.search(newer, body), newer)
        for gnu in (r"date \+%s%N", r"\bsed -i\b", r"\bstat -c\b", r"\breadlink -f\b", r"\btimeout\b", r"\brealpath\b"):
            self.assertIsNone(re.search(gnu, body), gnu)



if __name__ == "__main__":
    unittest.main()
