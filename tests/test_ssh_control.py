"""Management SSH planning with synthetic identities and no SSH connection."""
import copy
import os
from pathlib import Path
import socket
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

from scripts import ssh_control as control
from tests.support.topology_fixture import Fixture

ROOT = Path(__file__).resolve().parents[1]


def option(args, key):
    return next(word.partition("=")[2] for word in args if word.startswith(key + "="))


class Management(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=control.benchmark_root())))
        self.fixture = Fixture(self.root, nodes=3)
        self.env = {control.BENCHMARK_DIR: str(self.root / "sockets")}
        self.node = self.fixture.topology["nodes"][1]
        self.key = self.root / "identity"
        self.key.touch()
        self.settings = f"user test\nport 22\nidentityfile {self.key}\n"
        self.agent_keys = b"fixture"
        self.program = str(self.root / "bin/ssh")
        self.system = self.enterContext(mock.patch.object(control, "_system_ssh", return_value=self.program))
        self.run = self.enterContext(mock.patch.object(control.subprocess, "run", side_effect=self.query))

    def query(self, argv, **kwargs):
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
        if argv[0].endswith("/ssh-add"):
            return mock.Mock(stdout=self.agent_keys)
        self.assertEqual(argv[:2], [self.program, "-G"])
        self.assertEqual(argv[-2], "--")
        node = next(node for node in self.fixture.topology["nodes"] if node["ssh_host"] == argv[-1])
        response = f"hostname {node['control']['ip']}\nhostkeyalias {node['ssh_host']}\n{self.settings}"
        return mock.Mock(stdout=response.encode())

    def command(self, rank=1, topology=None, endpoint=False, **kwargs):
        options = dict(topology_path=self.fixture.path, config_path=self.fixture.config, ssh_bin="ssh",
                       timeout=8, env=self.env, control_endpoint=endpoint)
        return control.management_argv(topology or self.fixture.topology, rank, **{**options, **kwargs})

    def path(self, **kwargs):
        return option(self.command(**kwargs), "ControlPath")

    def fresh(self, args):
        self.assertEqual(args[1:7], control.FRESH)
        self.assertNotIn("ControlMaster=auto", args)

    def test_confirmed_rank_reuses_only_its_private_socket(self):
        args = self.command()
        path = Path(option(args, "ControlPath"))
        self.assertEqual(args[-2:], ["--", self.node["ssh_host"]])
        self.assertEqual(option(args, "ControlMaster"), "auto")
        self.assertEqual(option(args, "ControlPersist"), "60s")
        self.assertEqual(option(args, "ForwardAgent"), "no")
        self.assertEqual(option(args, "StrictHostKeyChecking"), "yes")
        self.assertEqual(args[args.index("-F") + 1], str(self.fixture.config))
        self.assertRegex(path.name, r"^[0-9a-f]{40}$")
        self.assertLessEqual(len(os.fsencode(path)), control.MAX_PATH)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(path.parent.stat().st_uid, os.geteuid())
        listener = self.enterContext(socket.socket(socket.AF_UNIX))
        listener.bind(str(path))
        path.chmod(0o600)
        self.assertEqual(self.path(), str(path))
        self.assertNotEqual(self.path(rank=2), str(path))
        self.assertNotIn(str(self.key), args)

    def test_a_control_probe_pins_the_saved_address_before_the_config(self):
        args = self.command(endpoint=True)
        for value in ("HostName=" + self.node["control"]["ip"], "HostKeyAlias=" + self.node["ssh_host"],
                      "StrictHostKeyChecking=yes", "ProxyJump=none", "UpdateHostKeys=no"):
            self.assertLess(args.index(value), args.index("-F"))
        self.assertEqual(option(args, "ControlPath"), self.path())

    def test_benchmark_follows_only_the_system_temporary_root_alias(self):
        physical, alias = self.root / "t", self.root / "alias"
        physical.mkdir()
        alias.symlink_to(physical, target_is_directory=True)
        work = physical / "run"
        work.mkdir(mode=0o700)
        with mock.patch.object(control, "BENCHMARK_ROOT", alias):
            selected = {control.BENCHMARK_DIR: str(work / "ssh")}
            self.assertEqual(Path(self.path(env=selected)).parent, work / "ssh")
            # An override outside this run cannot select the operator's socket.
            self.fresh(self.command())
            (physical / "link").symlink_to(work, target_is_directory=True)
            (work / "link").symlink_to(work / "ssh", target_is_directory=True)
            for unsafe in (physical / "link/ssh", work / "link"):
                self.fresh(self.command(env={control.BENCHMARK_DIR: str(unsafe)}))
            work.chmod(0o755)
            self.fresh(self.command(env=selected))

    def test_trust_config_endpoint_and_identity_changes_do_not_reuse(self):
        original = self.path()
        changed = copy.deepcopy(self.fixture.topology)
        changed["topology_id"] = "a" * 64
        self.assertNotEqual(original, self.path(topology=changed))
        self.assertNotEqual(original, self.path(topology_path=self.root / "other"))
        self.assertNotEqual(original, self.path(config_path=self.root / "other"))
        settings = self.settings
        for change in ("user other", "port 2200", "bindaddress 192.0.2.4", "identitiesonly yes",
                       "identityfile another", "certificatefile another"):
            with self.subTest(change=change):
                self.settings = settings + change + "\n"
                self.assertNotEqual(original, self.path())
        self.settings = settings
        self.key.write_text("different fixture")
        self.assertNotEqual(original, self.path())
        second = self.path()
        self.fixture.config.chmod(0o600)
        self.assertNotEqual(second, self.path())

    def test_one_agent_with_new_keys_and_a_new_agent_select_new_sockets(self):
        self.env["SSH_AUTH_SOCK"] = str(self.root / "agent-one")
        (self.root / "agent-one").touch()
        (self.root / "agent-two").touch()
        first = self.path()
        self.agent_keys = b"second fixture"
        second = self.path()
        self.assertNotEqual(first, second)
        self.env["SSH_AUTH_SOCK"] = str(self.root / "agent-two")
        self.assertNotEqual(second, self.path())
        self.assertNotIn("second fixture", second)

    def test_missing_agent_uses_file_identities_until_an_agent_appears(self):
        path = self.root / "not-running"
        self.env["SSH_AUTH_SOCK"] = str(path)
        missing = self.path()
        self.assertNotEqual(missing, "none")
        self.assertEqual(self.run.call_count, 1)  # Only ssh -G. No agent exists to query.
        self.assertEqual(self.path(), missing)
        path.touch()
        self.assertNotEqual(self.path(), missing)
        self.assertTrue(self.run.call_args.args[0][0].endswith("/ssh-add"))

    def test_unreadable_active_agent_does_not_reuse_a_connection(self):
        agent = self.root / "agent"
        agent.touch()
        self.env["SSH_AUTH_SOCK"] = str(agent)

        def denied(argv, **kwargs):
            if argv[0].endswith("/ssh-add"):
                raise subprocess.CalledProcessError(2, argv)
            return self.query(argv, **kwargs)

        self.run.side_effect = denied
        self.fresh(self.command())

    def test_no_probe_for_local_legacy_disabled_or_custom_transport(self):
        for rank in (0, -1, 3):
            with self.assertRaises(ValueError):
                self.command(rank)
        self.fresh(self.command(topology={**self.fixture.topology, "schema_version": 1}))
        self.fresh(self.command(env={**self.env, "PULSAR_SSH_REUSE": "0"}))
        self.system.return_value = None
        self.fresh(self.command(ssh_bin=self.program))
        self.run.assert_not_called()

    def test_failed_config_query_or_unresolved_credentials_force_a_fresh_connection(self):
        self.settings = "identityfile %d/key\n"
        self.fresh(self.command())
        self.run.side_effect = subprocess.TimeoutExpired("local configuration", 1)
        self.fresh(self.command())

    def test_wrong_endpoint_cannot_attach_to_an_open_connection(self):
        self.run.side_effect = None
        self.run.return_value.stdout = b"hostname 192.0.2.77\nhostkeyalias alias-1\n"
        self.fresh(self.command())

    def test_never_repair_a_foreign_or_unsafe_directory_or_socket(self):
        path = Path(self.path())
        path.parent.chmod(0o755)
        self.fresh(self.command())
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o755)
        path.parent.chmod(0o700)
        path.touch()
        self.fresh(self.command())
        self.assertTrue(path.is_file())
        directory = self.root / "link"
        directory.symlink_to(path.parent)
        self.fresh(self.command(env={control.BENCHMARK_DIR: str(directory)}))
        self.fresh(self.command(env={control.BENCHMARK_DIR: str(self.root / ("x" * 70))}))
        for uid in (0, 1001):
            info = os.stat_result((stat.S_IFDIR | 0o700, 1, 1, 1, uid, 1, 0, 0, 0, 0))
            with mock.patch.object(Path, "lstat", return_value=info):
                self.assertTrue(control._private(path.parent, uid))
                self.assertFalse(control._private(path.parent, uid + 1))


class BashAdapter(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.fixture = Fixture(self.root)

    def bash(self, script):
        result = subprocess.run(["bash", "-c", 'set -euo pipefail; . scripts/lib.sh; load_cluster_topology; ' + script],
                                env=self.fixture.env, cwd=ROOT, capture_output=True, text=True, timeout=20, check=True)
        return result.stdout.split("\0")[:-1]

    def test_bash_and_python_agree_with_an_injected_transport(self):
        for endpoint in (False, True):
            args = control.management_argv(self.fixture.topology, 1, topology_path=self.fixture.path,
                                           config_path=self.fixture.config, ssh_bin=self.fixture.env["PULSAR_SSH"],
                                           timeout=8, env=self.fixture.env, control_endpoint=endpoint)
            command = ('ssh_management_command "${CLUSTER_NODE_SSH_HOSTS[1]}" "$PULSAR_SSH" '
                       '"${CLUSTER_NODE_CONTROL_IPS[1]}"') if endpoint else "ssh_node_command 1"
            self.assertEqual(self.bash(command + r"""; printf '%s\0' "${SSH_NODE_COMMAND[@]}" """), args)
        self.assertFalse(self.fixture.log.exists() and "ssh" in self.fixture.log.read_text())

    def test_enrolled_transfer_and_arbitrary_address_checks_are_fresh(self):
        args = self.bash(r"""printf '%s\0' "${PULSAR_SSH_OPTS[@]}" """)
        self.assertEqual(args[:6], control.FRESH)
        self.assertEqual(option(args, "ForwardAgent"), "no")
        self.assertIn("StrictHostKeyChecking=yes", args)
        self.assertIn(str(self.fixture.config), args)
        self.bash('ssh_control_endpoint "${CLUSTER_NODE_SSH_HOSTS[1]}" "${CLUSTER_NODE_CONTROL_IPS[1]}" true || :')
        calls = [args for tool, args in self.fixture.calls() if tool == "ssh"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(option(calls[0], "ControlPath"), "none")


if __name__ == "__main__":
    unittest.main()
