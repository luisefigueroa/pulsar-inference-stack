"""Failures between four nodes that talk over real SSH, each in its own container.

Test discovery leaves this module out, because it starts containers and installs
packages. Run it by name:

    python3 -m unittest -v tests.ssh_container_tests

Without a usable Docker it is skipped with the reason. CI sets
PULSAR_REQUIRE_CONTAINER_TESTS=1, which turns that skip into a failure.
tests/support/ssh_containers.py says what a run creates and removes.
"""
import json
import re
from pathlib import Path
import shlex
import tempfile
import time
import unittest
from unittest import mock

from tests.support.ssh_containers import (
    ANSWERS, NODES, STACK, STATE, TIMED_OUT, NodeStateError, SSHContainers, require_containers)

nodes = None


def setUpModule():
    global nodes
    require_containers()
    nodes = unittest.enterModuleContext(SSHContainers())


def blank_local_memory(value):
    """Clear the memory readings that a command took on the machine it ran on."""
    if isinstance(value, dict) and value.get('mem_source') == 'proc_meminfo':
        value.update({key: None for key in value if key in ('mem_available_gib', 'mem_total_gib')})
    for child in value.values() if isinstance(value, dict) else value if isinstance(value, list) else ():
        blank_local_memory(child)


class Scenario(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        # Every test starts from four nodes that all answer each other.
        nodes.restore()
        self.cluster = nodes.cluster(Path(self.enterContext(tempfile.TemporaryDirectory())))

    def service(self, positions, variant=0):
        """A running service with rank r on saved position POSITIONS[r]."""
        plan = self.cluster.plan(*self.cluster.spec(len(positions), variant=variant), positions)
        self.cluster.run(plan)
        return plan

    def background(self, process):
        """PROCESS, which is killed when the test ends, so a failed test never waits for it."""
        self.addCleanup(process.communicate)
        self.addCleanup(process.kill)
        return process

    def wait_for_session(self, source, target, running):
        deadline = time.monotonic() + 30
        while not nodes.sessions(source, target, running):
            self.assertLess(time.monotonic(), deadline, f'no session from node-{source} on node-{target}')
            time.sleep(0.1)

    def shown(self, result):
        """RESULT with what differs between two correct runs taken out: the time
        of the reading, and the memory of the machine that runs the doubles."""
        text = result.stdout.replace(str(self.cluster.root), STATE)
        try:
            document = json.loads(text)
        except ValueError:
            return result.returncode, text
        document.pop('generated_at', None)
        blank_local_memory(document)
        return result.returncode, document

    def assert_reads_as_doubles(self, *command, **doubles):
        """COMMAND on the controller node gives what it gives on this machine
        with the SSH double, whose settings DOUBLES make the same failure."""
        real = nodes.pulsar(*command)
        self.assertEqual(self.shown(real), self.shown(self.cluster.pulsar(*command, **doubles)), real.stderr)
        return real


class Nodes(Scenario):
    def test_each_node_has_its_own_ssh_server_files_and_docker_double(self):
        pair, single = self.service([0, 1]), self.service([3], variant=1)
        nodes.load(self.cluster)
        self.assertEqual([[c['name'] for c in nodes.containers(number)] for number in NODES],
                         [[pair['container_name']], [pair['container_name']], [], [single['container_name']]])
        keys = {nodes.on(number, 'cat', '/etc/ssh/ssh_host_ed25519_key.pub').stdout for number in NODES}
        self.assertEqual(len(keys), 4)
        nodes.on(2, 'touch', f'{STATE}/only-here')
        for number in NODES:
            with self.subTest(node=number):
                self.assertEqual(nodes.on(number, 'test', '-e', f'{STATE}/only-here', check=False).returncode,
                                 0 if number == 2 else 1)
                found = nodes.on(number, 'sh', '-c', 'command -v docker; ls /run/docker.sock /var/run/docker.sock',
                                 check=False)
                self.assertEqual(found.stdout, '/usr/local/bin/docker\n')

    def test_a_node_is_limited_and_has_no_way_out(self):
        for number in NODES:
            with self.subTest(node=number):
                container, = json.loads(nodes.docker('inspect', nodes.ids[number]))
                host = container['HostConfig']
                self.assertEqual((host['Memory'], host['MemorySwap'], host['NanoCpus']), (2 ** 28, 2 ** 28, 10 ** 9))
                self.assertFalse(host['Privileged'] or host['PublishAllPorts'] or host['PortBindings'] or host['Binds'])
                self.assertEqual([(m['Destination'], m['RW']) for m in container['Mounts']], [('/proc/meminfo', False)])
                self.assertEqual(list(container['NetworkSettings']['Networks']), [f'{nodes.run}-network'])
                self.assertNotIn('CAP_NET_ADMIN', host['CapAdd'])
                routes = json.loads(nodes.on(number, 'ip', '-j', 'route').stdout)
                self.assertEqual([route['dst'] for route in routes], [str(nodes.subnet)])

    def test_a_host_key_that_is_not_the_recorded_one_is_refused(self):
        script = 'grep "^node-2," ~/.ssh/known_hosts | sed "s/^node-2,[^ ]*/node-3/" >/tmp/wrong; ' \
                 'ssh -o UserKnownHostsFile=%s node-3 hostname'
        for name, known in (('another key', '/tmp/wrong'), ('no key', '/dev/null')):
            with self.subTest(name):
                result = nodes.on(1, 'sh', '-c', script % known, check=False)
                self.assertEqual((result.returncode, result.stdout), (255, ''))
                self.assertIn('Host key verification failed', result.stderr)

    def test_read_commands_give_the_same_documents_as_the_doubles(self):
        plan = self.service([0, 1])
        self.service([3], variant=1)
        nodes.load(self.cluster)
        for command in (('inventory', '--json'), ('topology', 'show', '--json'), ('models', 'list', '--json'),
                        ('logs', plan['selected_spec_id'])):
            with self.subTest(command=command[:2]):
                self.assertEqual(self.assert_reads_as_doubles(*command).returncode, 0)


class Failures(Scenario):
    def test_a_node_without_power_is_unreachable_and_comes_back_with_its_disk(self):
        self.service([0, 1])
        self.service([3], variant=1)
        nodes.load(self.cluster)
        nodes.on(4, 'touch', f'{STATE}/written-before')
        process = self.background(nodes.start(4, 'sleep', '600'))
        seen = nodes.power_off(4)
        self.assertEqual({pair for pair, answer in seen.items() if answer == ANSWERS},
                         {(a, b) for a in (1, 2, 3) for b in (1, 2, 3) if a != b})
        self.assertNotEqual(process.wait(timeout=30), 0)
        inventory = self.assert_reads_as_doubles('inventory', '--json', SERVICE_UNREACHABLE=self.cluster.node_id(3))
        self.assertEqual({name: node['probe_status'] for name, node in json.loads(inventory.stdout)['nodes'].items()},
                         {'head': 'ok', 'worker': 'ok', 'rank-2': 'ok', 'rank-3': 'unreachable'})
        self.assertEqual(set(nodes.power_on(4).values()), {ANSWERS})
        nodes.on(4, 'test', '-e', f'{STATE}/written-before')
        self.assertEqual(nodes.on(4, 'pgrep', '-x', 'sleep', check=False).stdout, '')
        self.assert_reads_as_doubles('inventory', '--json')

    def test_a_split_leaves_two_sides_that_each_still_work(self):
        plan = self.service([0, 1, 2, 3])
        nodes.load(self.cluster)
        across = self.background(nodes.start(1, 'ssh', '-o', 'ServerAliveInterval=1', '-o', 'ServerAliveCountMax=3',
                                             'node-3', 'sleep 600'))
        beside = self.background(nodes.start(1, 'ssh', 'node-2', 'sleep 600'))
        for number in (2, 3):
            self.wait_for_session(1, number, 'sleep 600')
        seen = nodes.split((1, 2), (3, 4))
        same = {(1, 2), (2, 1), (3, 4), (4, 3)}
        self.assertEqual(seen, {(a, b): ANSWERS if (a, b) in same else TIMED_OUT
                                for a in NODES for b in NODES if a != b})
        # A connection that was open across the split is lost too; one beside it is not.
        self.assertEqual(across.wait(timeout=30), 255)
        self.assertIn('not responding', across.stderr.read())
        self.assertIsNone(beside.poll())
        far = ','.join(self.cluster.node_id(position) for position in (2, 3))
        inventory = self.assert_reads_as_doubles('inventory', '--json', SERVICE_UNREACHABLE=far)
        self.assertEqual({name: node['probe_status'] for name, node in json.loads(inventory.stdout)['nodes'].items()},
                         {'head': 'ok', 'worker': 'ok', 'rank-2': 'unreachable', 'rank-3': 'unreachable'})
        stop = self.assert_reads_as_doubles('stop', plan['selected_spec_id'], SERVICE_UNREACHABLE=far)
        self.assertEqual(stop.returncode, 1)
        self.assertEqual([len(nodes.containers(number)) for number in NODES], [1, 1, 1, 1])
        self.assertEqual(set(nodes.heal_split().values()), {ANSWERS})
        self.assert_reads_as_doubles('inventory', '--json')
        nodes.reconnect(nodes.kill_session(1, 2, 'sleep 600'))
        self.assertEqual(beside.wait(timeout=30), 255)

    def test_a_node_that_starts_during_a_split_stays_on_its_side(self):
        nodes.load(self.cluster)
        nodes.split((1, 2), (3, 4))
        nodes.power_off(2)
        seen = nodes.power_on(2)
        self.assertEqual([seen[2, other] for other in (1, 3, 4)], [ANSWERS, TIMED_OUT, TIMED_OUT])
        nodes.heal_split()

    def test_a_session_killed_during_stop_leaves_the_state_of_an_interrupted_stop(self):
        plan = self.service([0, 1, 2, 3])
        nodes.load(self.cluster)
        nodes.hold(3, 'rm')
        stop = self.background(nodes.start_pulsar('stop', plan['selected_spec_id']))
        nodes.wait_held(3, stop)
        session = nodes.kill_session(1, 3, 'docker rm')
        output, errors = stop.communicate(timeout=60)
        # The doubles make the same failure: the third node's `docker rm` ends with SSH's own status.
        doubles = self.cluster.pulsar('stop', plan['selected_spec_id'], SERVICE_FAIL_NODE=self.cluster.node_id(2),
                                      SERVICE_FAIL_AT='rm', SERVICE_FAIL_STATUS='255')
        self.assertEqual((stop.returncode, output), (doubles.returncode, doubles.stdout), errors)
        self.assertNotEqual(stop.returncode, 0)
        self.assertIn('closed by remote host', errors)
        remaining = {(c['node'], c['id']) for c in self.cluster.remaining()}
        self.assertEqual({(c['node'], c['id']) for number in NODES for c in nodes.containers(number)}, remaining)
        self.assertIn(self.cluster.node_id(2), {node for node, _ in remaining})
        self.assertTrue(self.cluster.recorded(plan))
        # Only separate machines show this: the command outlived its session.
        self.assertTrue(nodes.left_running(session))
        nodes.reconnect(session)
        nodes.release(3)
        self.assertEqual(nodes.left_running(session), [])
        retry = nodes.pulsar('stop', plan['selected_spec_id'])
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual([nodes.containers(number) for number in NODES], [[], [], [], []])


class SharedConnections(Scenario):
    """These checks need real OpenSSH channels and independent caller processes."""

    setup_command = f'set -euo pipefail; . {STACK}/scripts/lib.sh; load_cluster_topology; ssh_node_command 1; '
    connection = """ssh_node 1 'printf "%s\\n" "$SSH_CONNECTION"'"""
    check = 'ssh -O check "${SSH_NODE_COMMAND[@]:1}" 2>&1'

    def setUp(self):
        super().setUp()
        nodes.load(self.cluster)

    def command(self, body, **env):
        return nodes.on(1, 'bash', '-c', self.setup_command + body,
                        env={**nodes.environment, **env}).stdout.strip()

    def master(self):
        answer = self.command(self.check)
        self.assertRegex(answer, r'Master running \(pid=\d+\)')
        return int(re.search(r'pid=(\d+)', answer)[1])

    def test_reuse_fallback_lock_release_and_expiry(self):
        # Open a master while the controller owns a lock. The lock must be
        # available to another process as soon as this command returns.
        first = self.command(f'exec 9>{STATE}/lock; flock -x 9; ' + self.connection)
        self.assertEqual(len(first.split()), 4)
        nodes.on(1, 'flock', '-n', f'{STATE}/lock', 'true')
        master = self.master()
        self.assertEqual(self.command(self.connection), first)
        self.assertEqual(self.master(), master)
        path = self.command('for arg in "${SSH_NODE_COMMAND[@]}"; do '
                            'case "$arg" in ControlPath=*) echo "${arg#*=}" ;; esac; done')
        nodes.on(1, 'test', '-S', path)
        self.assertNotEqual(self.command(self.connection, PULSAR_SSH_REUSE='0'), first)
        self.assertEqual(self.command(self.connection), first)
        # Do not poll -O check: it would itself use the socket. Allow for
        # OpenSSH's one-second clock resolution and test runner scheduling.
        last = time.monotonic()
        time.sleep(55)
        self.assertEqual(nodes._alive(1, [master]), [master])
        while nodes._alive(1, [master]):
            self.assertLess(time.monotonic() - last, 65, 'master did not expire after 60 idle seconds')
            time.sleep(.2)
        nodes.on(1, 'test', '!', '-e', path)

    def test_cancel_or_kill_the_caller_leaves_its_peer_and_master_running(self):
        connection = self.command(self.connection)
        master = self.master()
        peer = self.background(nodes.start(1, 'bash', '-c', self.setup_command +
            f"""ssh_node 1 'while [ ! -f {STATE}/release-peer ]; do sleep .1; done; echo "$SSH_CONNECTION"'""",
            env=nodes.environment))
        self.wait_for_session(1, 2, 'release-peer')
        for sig in ('INT', 'KILL'):
            with self.subTest(sig=sig):
                # The regular verifier delivers a heartbeat on this channel.
                # Keep synthetic work running until interruption or lease loss.
                work = f"""import os, sys, time
from pathlib import Path
sys.path.insert(0, {STACK!r})
from model_library.verification_process import supervise_node
def work():
    Path('{STATE}/ready-{sig}').write_text(f'{{os.getpid()}} {{os.getppid()}} ' + os.environ['SSH_CONNECTION'])
    time.sleep(120)
    return 0
raise SystemExit(supervise_node(work, _pulsar_control.fileno(), _pulsar_token))
"""
                body = self.setup_command + f"""
bootstrap=$(python3 scripts/node-bundle.py --bootstrap)
# Keep a live owner inside the container. The docker exec shell can
# itself have a parent outside the container's PID namespace.
rc=0
(
echo "$BASHPID" >{STATE}/caller
exec python3 -m model_library.verification_process --owner "$$" -- "${{SSH_NODE_COMMAND[@]}}" \\
    "$(shell_join_q python3 -c "$bootstrap")" <<'WORK'
{work}
WORK
) || rc=$?
exit "$rc" """
                caller = self.background(nodes.start(1, 'bash', '-c', body, env=nodes.environment))
                deadline = time.monotonic() + 20
                while not (ready := nodes.on(2, 'cat', f'{STATE}/ready-{sig}', check=False).stdout.strip()):
                    self.assertIsNone(caller.poll())
                    self.assertLess(time.monotonic(), deadline, 'the remote verifier did not start')
                    time.sleep(.1)
                worker, supervisor, shared = ready.split(' ', 2)
                self.assertEqual(shared, connection)
                nodes.on(1, 'sh', '-c', f'kill -{sig} "$(cat {STATE}/caller)"')
                output, errors = caller.communicate(timeout=12)
                self.assertEqual(output, '')
                self.assertEqual(caller.returncode, 130 if sig == 'INT' else 137, errors)
                if sig == 'INT':
                    self.assertIn('worker cleanup confirmed', errors)
                nodes._wait_ended(2, [int(worker), int(supervisor)], 'a cancelled verifier is still running')
                self.assertIsNone(peer.poll())
                self.assertEqual(self.master(), master)
        nodes.on(2, 'touch', f'{STATE}/release-peer')
        output, errors = peer.communicate(timeout=10)
        self.assertEqual((peer.returncode, output.strip()), (0, connection), errors)


class ControlsCheckThemselves(Scenario):
    """Each control with its action taken out: it must say so, not pass."""

    def setUp(self):
        super().setUp()
        nodes.load(self.cluster)
        # A control whose action is missing never takes effect, so it need not wait long.
        self.enterContext(mock.patch.object(nodes, 'settle_seconds', 2))

    def without(self, action):
        return mock.patch.object(nodes, action, lambda *_: None)

    def test_power_off_that_did_not_happen(self):
        with self.without('_cut_power'), self.assertRaisesRegex(NodeStateError, 'node-3 still runs'):
            nodes.power_off(3)

    def test_power_on_that_did_not_happen(self):
        nodes.power_off(3)
        with self.without('_restore_power'), self.assertRaisesRegex(NodeStateError, 'node-3 did not start'):
            nodes.power_on(3)

    def test_split_that_did_not_happen_or_missed_one_node(self):
        with self.without('_lose_traffic'), \
                self.assertRaisesRegex(NodeStateError, 'not split.*node-1 to node-3: answers'):
            nodes.split()
        nodes.restore()
        lose = nodes._neighbours
        # Both nodes of one pair forget each other: the other pairs must not hide it.
        def all_but_one(number, commands):
            other = nodes.addresses[{1: 4, 4: 1}.get(number, number)]
            lose(number, [command for command in commands if f' {other} ' not in command] or ['true'])
        with mock.patch.object(nodes, '_neighbours', all_but_one), self.assertRaises(NodeStateError) as raised:
            nodes.split()
        self.assertEqual(str(raised.exception), 'the network is not split: node-1 to node-4: answers, expected timed '
                                                'out; node-4 to node-1: answers, expected timed out')

    def test_a_node_cut_off_from_its_own_side_is_not_a_split(self):
        with mock.patch.object(nodes, '_across', lambda number: [
                nodes.addresses[other] for other in NODES if other != number]), \
                self.assertRaisesRegex(NodeStateError, 'node-1 to node-2: timed out, expected answers'):
            nodes.split()

    def test_heal_that_did_not_happen(self):
        with mock.patch.object(nodes, 'settle_seconds', 60):
            nodes.split()
        with self.without('_restore_traffic'), self.assertRaisesRegex(NodeStateError, 'still split'):
            nodes.heal_split()
        with mock.patch.object(nodes, 'settle_seconds', 60):
            nodes.heal_split()

    def test_session_that_was_not_killed_or_never_existed(self):
        with self.assertRaisesRegex(NodeStateError, '0 SSH sessions from node-1'):
            nodes.kill_session(1, 2, 'sleep 601')
        self.background(nodes.start(1, 'ssh', 'node-2', 'sleep 601'))
        self.wait_for_session(1, 2, 'sleep 601')
        with self.without('_end_processes'), self.assertRaisesRegex(NodeStateError, 'still open'):
            nodes.kill_session(1, 2, 'sleep 601')
        session = nodes.kill_session(1, 2, 'sleep 601')
        with self.without('_end_processes'), self.assertRaisesRegex(NodeStateError, 'still runs on node-2'):
            nodes.reconnect(session)
        nodes.reconnect(session)

    def test_restore_does_not_rely_on_what_was_recorded(self):
        nodes.sides = (frozenset((1, 2)), frozenset((3, 4)))
        for number in NODES:
            nodes._lose_traffic(number)
        nodes.sides = None
        nodes._cut_power(4)
        nodes.hold(3, 'info')
        held = self.background(nodes.start(3, 'docker', 'info'))
        with mock.patch.object(nodes, 'settle_seconds', 60):
            nodes.wait_held(3, held)
        nodes.restore()
        self.assertEqual(set(nodes.observe_all().values()), {ANSWERS})
        self.assertNotEqual(held.wait(timeout=30), 0)
        self.assertEqual(nodes.on(3, 'pgrep', '-u', 'pulsar', '-f', 'docker info', check=False).stdout, '')


class ControllerJobs(Scenario):
    """Kill the client-to-controller session, independently of node transport."""

    def setUp(self):
        from scripts.job_store import request_id
        from tests.support.ssh_containers import UID, archive
        from tests.test_controller_jobs import COPY, LAUNCH, SPEC
        from tests.test_serving_guard import GuardTransport
        super().setUp()
        nodes.load(self.cluster)
        # Use the same real controller and supervised CPU-only guard as local
        # tests. The model, Docker operations and Start script stay synthetic.
        guard = GuardTransport()
        self.addCleanup(guard.doCleanups)
        guard.setUp()
        guard.select_ranks(1)
        self.site = f'{STATE}/job-site'
        self.key = request_id()
        self.spec = SPEC
        self.guarded = ['guarded', 'run', '--spec-id', guard.spec_id, '--spec-file', 'guard-spec.json',
                        '--output-dir', 'run', '--yes']
        entries = {self.site: (None, 0o700, UID)}
        for path in sorted(guard.root.rglob('*')):
            if '__pycache__' in path.parts:
                continue
            name = f'{self.site}/{path.relative_to(guard.root)}'
            entries[name] = (None if path.is_dir() else path.read_bytes(), 0o700, UID)
        entries[f'{self.site}/scripts/model-library.sh'] = (COPY, 0o700, UID)
        for helper in ('start_checks.py', 'start_blockers.py'):
            source = Path(__file__).resolve().parents[1] / 'scripts' / helper
            entries[f'{self.site}/scripts/{helper}'] = (source.read_bytes(), 0o600, UID)
        # Guarded preflight supplies a plan output. Ordinary Start receives
        # the held launch double, so a duplicate would leave a second marker.
        preflight = (guard.root/'scripts/up.sh').read_text()
        script = 'if [ -n "${PULSAR_LAUNCH_PLAN_OUT:-}" ]; then\n' + preflight + 'exit $?\nfi\n' + LAUNCH
        entries[f'{self.site}/scripts/up.sh'] = (script, 0o700, UID)
        nodes.docker('cp', '-', f'{nodes.ids[1]}:/', data=archive(entries))
        self.setup = (f'cd {self.site} && export PULSAR_TEST_DOCKER_STATE={self.site}/docker-state '
                      f'PULSAR_MODEL_LIBRARY_DIR={self.site}/state PULSAR_TEST_PLAN_SOURCE={self.site}/fixture-plan.json '
                      'HF_TOKEN=synthetic-private-value && ')

    def submit(self, args, *, bound=False):
        options = ['--bind-client'] if bound else []
        submit = shlex.join(['./pulsar', *args, '--detach', *options, '--request-id', self.key, '--json'])
        command = self.setup + submit
        if not bound:
            # Retain the SSH session while the client waits for the operation.
            command += f' && exec ./pulsar job follow {self.key} --json'
        return self.background(nodes.start(4, 'ssh', 'node-1', command))

    def client(self, *args, status=0):
        result = nodes.on(4, 'ssh', 'node-1', self.setup + shlex.join(['./pulsar', *args, '--json']),
                          check=False, timeout=60)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def wait_for_file(self, name, present=True):
        deadline = time.monotonic() + 30
        while (nodes.on(1, 'test', '-f', f'{self.site}/{name}', check=False).returncode == 0) != present:
            self.assertLess(time.monotonic(), deadline, name)
            time.sleep(.1)

    def drop(self, client):
        self.wait_for_session(4, 1, self.key)
        nodes.kill_session(4, 1, self.key)
        self.assertEqual(client.wait(timeout=20), 255)

    def test_killed_client_during_copy_can_reattach(self):
        args = ['model', 'prepare', self.spec, '--yes']
        client = self.submit(args)
        self.wait_for_file('staged')
        self.drop(client)
        self.assertEqual(self.client(*args, '--detach', '--request-id', self.key)['result']['job_id'], self.key)
        nodes.on(1, 'touch', f'{self.site}/release')
        self.assertTrue(self.client('job', 'follow', self.key)['result']['complete'])
        self.assertEqual(nodes.on(1, 'cat', f'{self.site}/requests').stdout, 'requested\n')
        self.assertEqual(nodes.on(1, 'cat', f'{self.site}/staged').stdout, 'firstsecond')
        log = nodes.on(1, 'cat', f'{self.site}/.pulsar/controller-jobs/changes.jsonl').stdout
        self.assertEqual(json.loads(log)['req_id'], self.key)
        self.assertNotIn('synthetic-private-value', log)

    def test_duplicate_start_and_cancel(self):
        args = ['start', self.spec, '--detach', '--request-id', self.key]
        self.client(*args)
        self.wait_for_file('starts')
        self.client(*args)
        self.assertEqual(nodes.on(1, 'cat', f'{self.site}/starts').stdout, 'started\n')
        self.client('job', 'cancel', self.key)
        self.assertEqual(self.client('job', 'follow', self.key, status=143)['error']['code'], 'cancelled')

    def test_guard_survives_client_loss_then_expires_on_owner_loss(self):
        client = self.submit(self.guarded)
        self.wait_for_file('docker-state/guard-0')
        self.drop(client)
        self.assertEqual(self.client('job', 'show', self.key)['result']['state'], 'running')
        script = ('import os,signal,sys; from pathlib import Path; from scripts.job_store import Store,alive; '
                  'owner = Store(Path.cwd()).inspect(sys.argv[1])["owner"]; assert alive(owner); '
                  'os.kill(owner[1], signal.SIGKILL)')
        nodes.on(1, 'sh', '-c', self.setup + shlex.join(['python3', '-c', script, self.key]))
        self.wait_for_file('docker-state/guard-0', False)
        self.assertEqual(self.client('job', 'follow', self.key, status=3)['error']['code'], 'check_incomplete')

    def test_bound_guard_stops_on_client_loss(self):
        client = self.submit(self.guarded, bound=True)
        self.wait_for_file('docker-state/guard-0')
        self.drop(client)
        self.wait_for_file('docker-state/guard-0', False)
        self.assertEqual(self.client('job', 'follow', self.key, status=143)['error']['code'], 'cancelled')
