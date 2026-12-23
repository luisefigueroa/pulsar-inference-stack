"""What the SSH container harness decides before and after it uses Docker.

These run without Docker. The nodes themselves are tested in
tests/ssh_container_tests.py, which discovery leaves out.
"""
import ipaddress
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests.support import ssh_containers as harness

ROOT = Path(__file__).resolve().parents[1]


class WithoutDocker(unittest.TestCase):
    def run_tests(self, docker=None, **env):
        """The container tests where DOCKER, a script, is the only docker."""
        programs = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ('ip', 'ssh-keygen', 'git'):
            (programs / name).write_text('#!/bin/sh\nexit 97\n')
            (programs / name).chmod(0o755)
        if docker:
            (programs / 'docker').write_text(docker)
            (programs / 'docker').chmod(0o755)
        environment = {key: value for key, value in os.environ.items() if key != harness.REQUIRED}
        return subprocess.run([sys.executable, '-m', 'unittest', '-v', 'tests.ssh_container_tests'], cwd=ROOT,
                              env={**environment, 'PATH': str(programs), **env}, text=True, capture_output=True,
                              timeout=60)

    def test_they_are_skipped_with_the_reason(self):
        result = self.run_tests()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('need docker, which is not installed', result.stderr)
        self.assertIn('OK (skipped=1)', result.stderr)
        refused = '#!/bin/sh\necho "permission denied on the Docker socket" >&2\nexit 1\n'
        self.assertIn('its daemon cannot be used: permission denied on the Docker socket',
                      self.run_tests(refused).stderr)

    def test_they_fail_where_they_are_required(self):
        result = self.run_tests(**{harness.REQUIRED: '1'})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('need docker, which is not installed', result.stderr)
        self.assertNotIn('skipped', result.stderr)


class Network(unittest.TestCase):
    def test_a_subnet_that_overlaps_a_network_of_the_machine_is_not_used(self):
        self.assertEqual(harness.free_subnets([]), list(harness.SUBNETS))
        routes = [{'dst': 'default'}, {'dst': '192.0.2.7'}, {'dst': '192.0.2.32/27'}, {'dst': '198.51.100.0/24'}]
        free = harness.free_subnets(harness.host_networks(routes))
        self.assertEqual(set(harness.SUBNETS) - set(free),
                         {ipaddress.ip_network(f'192.0.2.{start}/28') for start in (0, 32, 48)})
        self.assertEqual(harness.free_subnets([ipaddress.ip_network('192.0.2.0/24')]), [])


class StackCopy(unittest.TestCase):
    def test_ignored_files_do_not_reach_a_node(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        subprocess.run(['git', 'init', '-q', str(root)], check=True)
        shutil.copy(ROOT / '.gitignore', root / '.gitignore')
        (root / '.env').write_text('API_KEY=fixture\n')
        (root / 'new-file').write_text('not committed yet')
        with mock.patch.object(harness, 'ROOT', root):
            self.assertEqual(set(harness.stack_files()),
                             {harness.STACK, f'{harness.STACK}/.gitignore', f'{harness.STACK}/new-file'})


class Cleanup(unittest.TestCase):
    def test_a_failed_start_removes_only_what_has_its_own_label_by_id(self):
        calls, removed = [], set()
        owned = {'ps': 'a' * 64, 'network': 'b' * 64, 'image': 'sha256:' + 'c' * 64}

        def docker(_, *args, check=True, **_kwargs):
            calls.append(args)
            if args[0] == 'create':
                raise RuntimeError('fixture: no space left')
            if args[0] == 'ps' or args[1] == 'ls':
                return '' if owned[args[0]] in removed else owned[args[0]]
            removed.add(args[-1])
            return subprocess.CompletedProcess(args, 0, '', '')

        with mock.patch.object(harness.SSHContainers, 'docker', docker), mock.patch.object(harness.time, 'sleep'):
            nodes = harness.SSHContainers()
            directory = Path(nodes.directory.name)
            with self.assertRaisesRegex(RuntimeError, 'no space left'), nodes:
                self.fail('the nodes did not start')
        self.assertEqual([args for args in calls if args[0] == 'rm' or args[1] == 'rm'],
                         [('rm', '-f', '-v', owned['ps']), ('network', 'rm', owned['network']),
                          ('image', 'rm', owned['image'])])
        for args in calls[1:]:
            if args[-1] not in owned.values():
                self.assertEqual(args[-2:], ('--filter', f'label={harness.RUN_LABEL}={nodes.run}'))
        self.assertFalse(directory.exists())


if __name__ == '__main__':
    unittest.main()
