"""Four containers that reach each other over real SSH, for failure tests.

Each container is one node of the saved four-node ring that
tests/support/service_cluster.py describes. It has its own sshd, its own
filesystem with its own copy of the Stack, and that module's Docker double, so
no command inside a node can reach the machine's Docker. node-1 is the
controller (saved rank 0).

Three controls make a failure happen: power_off, split and kill_session. Each
has a counterpart that ends it: power_on, heal_split and reconnect. Every one of
them checks its own effect and raises NodeStateError when that effect did not
appear, so a test cannot pass because a failure was never applied. For power and
network controls the check covers all twelve ordered pairs of nodes, including
the pairs that must still answer.

What a run creates on the machine: one image, one network and its containers.
All carry the label of that run, and only objects with that label are removed,
by ID. The nodes' network is internal and the host has no IPv4 address on it, so
the host gets no IPv4 route to it, no port is published and the nodes have no way
out. Building the image installs packages from the Ubuntu archive, in a container
on Docker's default network; no node is ever attached to that network.
"""
import atexit
import concurrent.futures
import contextlib
import io
import ipaddress
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest import mock

from tests.support import service_cluster

ROOT = Path(__file__).resolve().parents[2]
# Ubuntu 24.04, by the digest of its multi-platform index (amd64 and arm64).
BASE_IMAGE = 'ubuntu@sha256:561618e2c15bf2397621dd04f96926663a3b5616c189cf7e38db7e82f5c538ea'
PACKAGES = ('iproute2', 'openssh-client', 'openssh-server', 'procps', 'python3', 'rsync')
PREFIX = 'pulsar-ssh-test'
RUN_LABEL = 'io.pulsar.test.ssh-containers.run'
REQUIRED = 'PULSAR_REQUIRE_CONTAINER_TESTS'
NODES = (1, 2, 3, 4)
USER, UID = 'pulsar', 2000
HOME = f'/home/{USER}'
STACK = '/opt/pulsar-inference-stack'
# Where a node keeps the fixture files that ServiceCluster keeps in its root.
STATE = '/srv/pulsar-node'
DOUBLE = '/usr/local/lib/pulsar-test/docker'
LIMITS = ('--memory', '256m', '--memory-swap', '256m', '--cpus', '1', '--pids-limit', '256')
# A node ends by itself after this time, should its test process be killed outright.
LIFETIME_SECONDS = 3600
# Small parts of the documentation range, so that runs can exist side by side.
SUBNETS = tuple(ipaddress.ip_network('192.0.2.0/24').subnets(new_prefix=28))
ANSWERS, NO_ROUTE, TIMED_OUT = 'answers', 'no route', 'timed out'

SSHD_CONFIG = f'''Port 22
AddressFamily inet
HostKey /etc/ssh/ssh_host_ed25519_key
AllowUsers {USER}
PermitRootLogin no
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
UsePAM no
MaxStartups 100
SetEnv SERVICE_FIXTURE={STATE} SERVICE_NODE=%s
'''

# Runs before the Docker double: while the file `hold` names this operation, the
# command waits, so a test can end its SSH session in the middle of it.
HOLD_DOCKER = f'''#!/bin/sh
hold=$SERVICE_FIXTURE/hold
if [ -f "$hold" ] && [ "$(cat "$hold")" = "$1" ]; then
  : >"$SERVICE_FIXTURE/held"
  while [ -f "$hold" ]; do sleep 0.1; done
fi
exec {DOUBLE} "$@"
'''

# Lists this node's open SSH sessions from the address argv[1] that run a command
# containing argv[2], as [{"session": pid, "commands": [pid, ...]}].
FIND_SESSIONS = r'''
import json, os, sys
source, running = sys.argv[1:]
processes = {}
for name in filter(str.isdigit, os.listdir("/proc")):
    try:
        words = open(f"/proc/{name}/cmdline", "rb").read().replace(b"\0", b" ").decode(errors="replace").strip()
        fields = open(f"/proc/{name}/stat").read().rpartition(")")[2].split()
    except OSError:
        continue
    try:
        pairs = open(f"/proc/{name}/environ", "rb").read().decode(errors="replace").split("\0")
    except OSError:
        pairs = []  # sshd's own processes keep their environment closed; its commands do not.
    origin = dict(pair.split("=", 1) for pair in pairs if "=" in pair).get("SSH_CONNECTION", "").split(" ")[0]
    if fields[0] != "Z":
        processes[int(name)] = (int(fields[1]), words, origin)
def below(pid):
    children = [child for child, (parent, _, _) in processes.items() if parent == pid]
    return children + [other for child in children for other in below(child)]
found = []
for pid, (_, words, _) in sorted(processes.items()):
    if words.startswith(("sshd: ", "sshd-session: ")) and "@" in words:
        commands = below(pid)
        if (any(processes[c][2] == source for c in commands)
                and any(running in processes[c][1] for c in commands)):
            found.append({"session": pid, "commands": commands})
print(json.dumps(found))
'''


class NodeStateError(AssertionError):
    """A failure was not applied, or was not ended, as the test asked."""


def unavailable():
    """Why this machine cannot run the containers, or None when it can."""
    if not sys.platform.startswith('linux'):
        return 'the SSH container tests need Linux'
    for program in ('docker', 'ip', 'ssh-keygen', 'git'):
        if shutil.which(program) is None:
            return f'the SSH container tests need {program}, which is not installed'
    try:
        answer = subprocess.run(['docker', 'version', '--format', '{{.Server.Version}}'], text=True,
                                capture_output=True, timeout=30)
    except subprocess.TimeoutExpired:
        return 'the SSH container tests need Docker, and its daemon did not answer in 30 seconds'
    if answer.returncode:
        reason = (answer.stderr.strip().splitlines() or ['no reason given'])[-1]
        return f'the SSH container tests need Docker, and its daemon cannot be used: {reason}'
    return None


def require_containers():
    """Skip the tests where they cannot run. With PULSAR_REQUIRE_CONTAINER_TESTS=1,
    as CI sets it, fail instead: a skip there would hide that nothing was tested."""
    reason = unavailable()
    if reason and os.environ.get(REQUIRED) == '1':
        raise RuntimeError(f'{REQUIRED}=1, but {reason}')
    if reason:
        raise unittest.SkipTest(reason)


def free_subnets(taken):
    """The candidate subnets that overlap none of the networks TAKEN."""
    return [subnet for subnet in SUBNETS if not any(subnet.overlaps(other) for other in taken)]


def host_networks(routes):
    """The IPv4 networks in ROUTES (`ip -j -4 route show table all`), except the
    default route, which overlaps every network."""
    found = []
    for route in routes:
        destination = route.get('dst', 'default')
        if destination != 'default':
            network = ipaddress.ip_network(destination, strict=False)
            if network.prefixlen:
                found.append(network)
    return found


def archive(entries):
    """A tar of ENTRIES, {path: (content, mode, uid)}; content None is a directory."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w') as tar:
        for path, (content, mode, uid) in entries.items():
            info = tarfile.TarInfo(path.lstrip('/'))
            info.mode, info.uid, info.gid = mode, uid, uid
            if content is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                content = content.encode() if isinstance(content, str) else content
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
    return stream.getvalue()


def stack_files():
    """This checkout's files, without anything Git ignores (`.env`, saved state)."""
    listed = subprocess.run(['git', '-C', str(ROOT), 'ls-files', '-z', '--cached', '--others', '--exclude-standard'],
                            check=True, capture_output=True, text=True).stdout
    entries = {STACK: (None, 0o755, 0)}
    for name in sorted(set(filter(None, listed.split('\0')))):
        path = ROOT / name
        if path.is_file() and not path.is_symlink():
            entries[f'{STACK}/{name}'] = (path.read_bytes(), 0o755 if os.access(path, os.X_OK) else 0o644, 0)
    return entries


class SSHContainers:
    """The four running nodes. Use it as a context manager, or call remove()."""

    settle_seconds = 60

    def __init__(self):
        self.run = f'{PREFIX}-{secrets.token_hex(6)}'
        self.label = f'{RUN_LABEL}={self.run}'
        self.ids, self.addresses, self.hostnames = {}, {}, {}
        self.off, self.sides = set(), None
        # A made-up, locally administered hardware address that no interface has:
        # frames sent to it are lost without an answer.
        self.nowhere = ':'.join(f'{byte:02x}' for byte in b'\x02' + secrets.token_bytes(5))
        self.owner = os.getpid()
        self.handlers = {}
        self.directory = tempfile.TemporaryDirectory(prefix=self.run + '-')
        self.keys = Path(self.directory.name) / 'keys'
        self.keys.mkdir(mode=0o700)
        atexit.register(self.remove)

    def __enter__(self):
        # unittest passes KeyboardInterrupt on, so that the exit handler removes everything.
        if threading.current_thread() is threading.main_thread():
            for number in (signal.SIGTERM, signal.SIGHUP):
                self.handlers[number] = signal.signal(number, self._interrupted)
        try:
            self._create()
        except BaseException:
            self.remove()
            raise
        return self

    def __exit__(self, *_):
        self.remove()

    @staticmethod
    def _interrupted(number, _frame):
        raise KeyboardInterrupt(f'signal {number}')

    # -- Docker on this machine -------------------------------------------------

    def docker(self, *args, data=None, check=True, timeout=120):
        result = subprocess.run(['docker', *args], input=data, capture_output=True, timeout=timeout,
                                start_new_session=True)
        output = result.stdout.decode(errors='replace')
        if check and result.returncode:
            raise RuntimeError(f'docker {args[0]} failed ({result.returncode}): '
                               f'{result.stderr.decode(errors="replace").strip()[-2000:]}')
        return output if check else subprocess.CompletedProcess(
            result.args, result.returncode, output, result.stderr.decode(errors='replace'))

    def _create(self):
        image = self._image()
        network = self._network()
        with mock.patch.object(service_cluster, 'ring_probes', self._probes(network)), \
                tempfile.TemporaryDirectory() as root:
            nodes = service_cluster.ServiceCluster(root).nodes
        if [node['node_id'] for node in nodes] != list(self._node_ids().values()):
            raise RuntimeError('the ring fixture no longer saves its nodes in the order the containers use')
        for number, node in zip(NODES, nodes):
            self.addresses[number], self.hostnames[number] = node['control']['ip'], node['hostname']
        stack = archive(stack_files())
        for number, node in zip(NODES, nodes):
            # The node reports this memory, as the doubles do, and not the machine's.
            meminfo = Path(self.directory.name) / f'meminfo-{number}'
            meminfo.write_text('MemTotal: 104857600 kB\nMemAvailable: 104857600 kB\n')
            self.ids[number] = self.docker(
                'create', '--name', f'{self.run}-node-{number}', '--hostname', node['hostname'],
                '--label', self.label, *LIMITS, '--init', '--restart', 'no',
                '--network', f'{self.run}-network', '--ip', self.addresses[number],
                '--sysctl', 'net.ipv6.conf.all.disable_ipv6=1',
                '--cap-drop', 'ALL', '--cap-add', 'SETUID', '--cap-add', 'SETGID', '--cap-add', 'SYS_CHROOT',
                '--security-opt', 'no-new-privileges',
                '--mount', f'type=bind,src={meminfo},dst=/proc/meminfo,readonly',
                image, 'timeout', str(LIFETIME_SECONDS), '/usr/sbin/sshd', '-D', '-e').strip()
            self.docker('cp', '-', f'{self.ids[number]}:/', data=stack)
            self.docker('cp', '-', f'{self.ids[number]}:/', data=archive(self._node_files(number, node['node_id'])))
            self.docker('start', self.ids[number])
        self._settle('the four nodes did not all answer each other over SSH after they started')

    def _image(self):
        """An image of BASE_IMAGE with PACKAGES. It is committed from a labelled
        and limited container, so a run leaves nothing in the build cache."""
        script = ('export DEBIAN_FRONTEND=noninteractive; apt-get -o Acquire::Retries=3 update -qq'
                  f' && apt-get -o Acquire::Retries=3 install -y -qq --no-install-recommends {" ".join(PACKAGES)}'
                  ' && rm -rf /var/lib/apt/lists/* /etc/ssh/ssh_host_* && mkdir -p /run/sshd'
                  f" && useradd --uid {UID} --user-group --create-home --shell /bin/bash --password '*' {USER}")
        builder = self.docker('create', '--name', f'{self.run}-image', '--label', self.label, *LIMITS,
                              BASE_IMAGE, 'sh', '-c', script, timeout=600).strip()
        self.docker('start', builder)
        status = self.docker('wait', builder, timeout=900).strip()
        if status != '0':
            log = self.docker('logs', '--tail', '30', builder, check=False)
            raise RuntimeError(f'the node image could not be built ({status}): {log.stdout}{log.stderr}')
        image = self.docker('commit', builder, f'{self.run}:nodes', timeout=600).strip()
        self.docker('rm', builder)
        return image

    def _network(self):
        routes = json.loads(subprocess.run(['ip', '-j', '-4', 'route', 'show', 'table', 'all'], check=True,
                                           capture_output=True, text=True).stdout)
        taken = host_networks(routes)
        existing = self.docker('network', 'ls', '-q', '--no-trunc').split()
        for network in json.loads(self.docker('network', 'inspect', *existing)):
            taken += [subnet for subnet in (ipaddress.ip_network(entry['Subnet'], strict=False)
                                            for entry in (network['IPAM'].get('Config') or []) if entry.get('Subnet'))
                      if subnet.version == 4]
        for subnet in free_subnets(taken):
            made = self.docker('network', 'create', '--driver', 'bridge', '--internal', '--label', self.label,
                               '--subnet', str(subnet), '--opt', 'com.docker.network.bridge.gateway_mode_ipv4=isolated',
                               f'{self.run}-network', check=False)
            if made.returncode == 0:
                return subnet
            # Another run can take the subnet between the reading and the creation.
            if 'overlap' not in made.stderr.lower():
                raise RuntimeError(f'the test network could not be created: {made.stderr.strip()}')
        raise RuntimeError(f'every subnet of {SUBNETS[0].supernet(new_prefix=24)} overlaps a network of this machine')

    def _probes(self, network):
        """ring_probes with each node's address on NETWORK and its real host key."""
        original = service_cluster.ring_probes

        def probes(count):
            answers = original(count)
            for index, probe in enumerate(answers):
                probe['control'] = dict(interface='eth0', ip=str(network.network_address + 2 + index))
                algorithm, key = self._key(f"host-{probe['node_id']}").split()[:2]
                probe['ssh_host_keys'] = [dict(algorithm=algorithm, public_key=key)]
            return answers
        self.subnet = network
        return probes

    def _key(self, name):
        """The public key of this run's key pair NAME, generated on first use."""
        path = self.keys / name
        if not path.exists():
            subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', '', '-f', str(path)], check=True)
        return path.with_suffix('.pub').read_text()

    def _node_files(self, number, node_id):
        """The files that make a container node NUMBER: its own keys, the public
        keys of the others, and the Docker double behind HOLD_DOCKER."""
        aliases = ''.join(f'Host node-{other}\n  HostName {self.addresses[other]}\n' for other in NODES)
        host_keys = {other: self._key(f'host-{self._node_ids()[other]}') for other in NODES}
        known = ''.join(f'node-{other},{self.addresses[other]} {" ".join(host_keys[other].split()[:2])}\n'
                        for other in NODES)
        for other in NODES:
            self._key(f'user-{other}')
        return {
            '/etc/ssh/sshd_config': (SSHD_CONFIG % node_id, 0o644, 0),
            '/etc/ssh/ssh_host_ed25519_key': ((self.keys / f'host-{node_id}').read_bytes(), 0o600, 0),
            '/etc/ssh/ssh_host_ed25519_key.pub': (host_keys[number], 0o644, 0),
            f'{HOME}/.ssh': (None, 0o700, UID),
            f'{HOME}/.ssh/authorized_keys': (''.join(self._key(f'user-{other}') for other in NODES), 0o600, UID),
            f'{HOME}/.ssh/id_ed25519': ((self.keys / f'user-{number}').read_bytes(), 0o600, UID),
            f'{HOME}/.ssh/known_hosts': (known, 0o600, UID),
            f'{HOME}/.ssh/config': (
                f'{aliases}Host *\n  User {USER}\n  IdentityFile ~/.ssh/id_ed25519\n  IdentitiesOnly yes\n'
                '  BatchMode yes\n  StrictHostKeyChecking yes\n  UpdateHostKeys no\n', 0o600, UID),
            STATE: (None, 0o755, UID),
            str(Path(DOUBLE).parent): (None, 0o755, 0),
            DOUBLE: (service_cluster.DOCKER, 0o755, 0),
            '/usr/local/bin/docker': (HOLD_DOCKER, 0o755, 0),
            '/usr/local/bin/nvidia-smi': (service_cluster.NVIDIA_SMI, 0o755, 0),
        }

    def _node_ids(self):
        # Saved rank order, as the ring fixture always assembles it.
        return {number: f'fixture-ring-node-{number - 1}' for number in NODES}

    # -- a saved cluster on the nodes -------------------------------------------

    def cluster(self, root):
        """A ServiceCluster in ROOT whose nodes are these containers: the same
        fixture serves the doubles on this machine and, after load(), the nodes."""
        with mock.patch.object(service_cluster, 'ring_probes', self._probes(self.subnet)):
            return service_cluster.ServiceCluster(root)

    def load(self, cluster):
        """Replace every node's state with CLUSTER's: its saved records on the
        controller, and on each node only the containers of that node."""
        from scripts import topology_manifest
        config = topology_manifest.render_ssh_config_text(
            cluster.topology, topology_path=f'{STATE}/topology.json',
            tool_path=f'{STACK}/scripts/topology_manifest.py')
        for number in NODES:
            here = [c for c in cluster.containers if c['node'] == cluster.node_id(number - 1)]
            entries = {f'{STATE}/containers.json': (json.dumps(here), 0o644, UID)}
            if number == 1:
                for name in ('model-library', 'releases'):
                    top = cluster.root / name
                    for path in [top, *sorted(top.rglob('*'))] if top.exists() else ():
                        relative = f'{STATE}/{path.relative_to(cluster.root)}'
                        entries[relative] = ((None, 0o755, UID) if path.is_dir()
                                             else (path.read_bytes(), 0o644, UID))
                entries[f'{STATE}/topology.json'] = (cluster.fixture.path.read_bytes(), 0o644, UID)
                entries[f'{STATE}/ssh-config'] = (config, 0o644, UID)
            self.on(number, 'sh', '-c', f'find {STATE} -mindepth 1 -delete')
            self.docker('cp', '-', f'{self.ids[number]}:/', data=archive(entries))
        # The fixture's own settings, with its paths on the node and without the
        # SSH and Docker doubles it names: a node runs ssh and docker from PATH.
        self.environment = {
            key: value.replace(str(cluster.root), STATE) for key, value in cluster.env.items()
            if key.startswith(('PULSAR_', 'CLUSTER_', 'SERVICE_', 'INVENTORY_', 'PYTHONDONT'))
            or key in ('COLUMNS', 'NO_COLOR', 'TERM')}
        for name in ('PULSAR_SSH', 'PULSAR_DOCKER', 'INVENTORY_NVIDIA_SMI'):
            self.environment.pop(name, None)

    def containers(self, number):
        """The containers that the Docker double of node NUMBER holds."""
        return json.loads(self.on(number, 'cat', f'{STATE}/containers.json').stdout)

    def _exec(self, number, args, env):
        settings = {'HOME': HOME, 'USER': USER, 'SERVICE_FIXTURE': STATE,
                    'SERVICE_NODE': self._node_ids()[number], **env}
        return ['exec', '-i', '-u', USER, '-w', HOME,
                *(word for key, value in settings.items() for word in ('-e', f'{key}={value}')),
                self.ids[number], *args]

    def on(self, number, *args, env=None, check=True, timeout=120):
        """Run ARGS on node NUMBER directly, not over SSH."""
        result = self.docker(*self._exec(number, args, env or {}), check=False, timeout=timeout)
        if check and result.returncode:
            raise RuntimeError(f'{args[0]} failed on node-{number} ({result.returncode}): {result.stderr.strip()}')
        return result

    def pulsar(self, *args, number=1, env=None, timeout=180):
        """`./pulsar ARGS` on a node, the controller unless NUMBER names another."""
        return self.on(number, f'{STACK}/pulsar', *args, env={**self.environment, **(env or {})}, check=False,
                       timeout=timeout)

    def start(self, number, *args, env=None):
        """Start ARGS on node NUMBER and return the process without waiting for it."""
        return subprocess.Popen(['docker', *self._exec(number, args, env or {})], text=True, start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def start_pulsar(self, *args, number=1):
        return self.start(number, f'{STACK}/pulsar', *args, env=self.environment)

    # -- what the nodes see -----------------------------------------------------

    def observe(self, source, target):
        """What a new SSH connection from SOURCE to TARGET gives: ANSWERS,
        TIMED_OUT (nothing came back), NO_ROUTE (no such machine on the network), or
        SSH's own message for anything else, such as a refused key."""
        result = self.on(source, 'ssh', '-o', 'ConnectTimeout=3', '-o', 'ConnectionAttempts=1', f'node-{target}',
                         'hostname', check=False)
        if result.returncode == 0:
            name = result.stdout.strip()
            return ANSWERS if name == self.hostnames[target] else f'answered as {name}'
        message = (result.stderr.strip().splitlines() or [f'exit status {result.returncode}'])[-1]
        if message.endswith('Connection timed out'):
            return TIMED_OUT
        return NO_ROUTE if message.endswith('No route to host') else message

    def observe_all(self):
        """observe() for every ordered pair of nodes whose source is powered on."""
        pairs = [(a, b) for a in NODES for b in NODES if a != b and a not in self.off]
        with concurrent.futures.ThreadPoolExecutor(len(pairs)) as pool:
            return dict(zip(pairs, pool.map(lambda pair: self.observe(*pair), pairs)))

    def _expected(self, source, target):
        """The answers of observe() that fit the failures applied now."""
        apart = self.sides and (source in self.sides[0]) != (target in self.sides[0])
        if target in self.off:
            # The neighbour lookup and the connection both give up after 3 seconds.
            return (TIMED_OUT,) if apart else (NO_ROUTE, TIMED_OUT)
        return (TIMED_OUT,) if apart else (ANSWERS,)

    def _settle(self, problem, seconds=None):
        """Wait until every pair of nodes answers as the applied failures say."""
        deadline = time.monotonic() + (self.settle_seconds if seconds is None else seconds)
        while True:
            seen = self.observe_all()
            wrong = {pair: answer for pair, answer in seen.items() if answer not in self._expected(*pair)}
            if not wrong:
                return seen
            if time.monotonic() >= deadline:
                raise NodeStateError(problem + ': ' + '; '.join(
                    f'node-{a} to node-{b}: {answer}, expected {" or ".join(self._expected(a, b))}'
                    for (a, b), answer in sorted(wrong.items())))

    def _running(self, number):
        state = json.loads(self.docker('inspect', '--type', 'container', '--format', '{{json .State}}',
                                       self.ids[number]))
        return state['Running'], state['StartedAt']

    # -- the controls -----------------------------------------------------------

    def power_off(self, number):
        """Cut the power of a node: every process on it ends at once, its disk stays."""
        self._cut_power(number)
        if self._running(number)[0]:
            raise NodeStateError(f'node-{number} still runs after its power was cut')
        self.off.add(number)
        return self._settle(f'node-{number} is not off')

    def _cut_power(self, number):
        self.docker('kill', '--signal', 'KILL', self.ids[number])

    def power_on(self, number):
        """Start a node again with the disk it had. A network split stays applied."""
        before = self._running(number)[1]
        self._restore_power(number)
        running, started = self._running(number)
        if not running or started == before:
            raise NodeStateError(f'node-{number} did not start again')
        self.off.discard(number)
        if self.sides:
            # Until this is done, the other side already drops what it would answer.
            self._lose_traffic(number)
        return self._settle(f'node-{number} is not back')

    def _restore_power(self, number):
        self.docker('start', self.ids[number])

    def split(self, first=(1, 2), second=(3, 4)):
        """Lose all traffic between the nodes FIRST and the nodes SECOND, in both
        directions and for open connections too. Nodes on one side still reach
        each other. Returns what every pair of nodes saw."""
        if sorted([*first, *second]) != sorted(NODES) or not first or not second:
            raise ValueError('a split puts each of the four nodes on exactly one of two sides')
        if self.sides:
            raise ValueError('the network is already split')
        self.sides = (frozenset(first), frozenset(second))
        for number in NODES:
            if number not in self.off:
                self._lose_traffic(number)
        return self._settle('the network is not split')

    def heal_split(self):
        """End the split. Returns what every pair of nodes saw."""
        if not self.sides:
            raise ValueError('the network is not split')
        for number in NODES:
            if number not in self.off:
                self._restore_traffic(number)
        sides, self.sides = self.sides, None
        try:
            return self._settle('the network is still split')
        except NodeStateError:
            self.sides = sides
            raise

    def _across(self, number):
        here = self.sides[0] if number in self.sides[0] else self.sides[1]
        return [self.addresses[other] for other in NODES if other not in here]

    def _lose_traffic(self, number):
        self._neighbours(number, [f'ip neigh replace {address} lladdr {self.nowhere} nud permanent dev eth0'
                                  for address in self._across(number)])

    def _restore_traffic(self, number):
        # An entry can be gone already; _settle() decides whether traffic passes again.
        self._neighbours(number, [f'ip neigh del {address} dev eth0 2>/dev/null || :'
                                  for address in self._across(number)])

    def _neighbours(self, number, commands):
        """Change the neighbour table inside node NUMBER's own network namespace.
        A helper container does it, so that no node holds the right to undo it."""
        self.docker('run', '--rm', '--label', self.label, *LIMITS, '--network', f'container:{self.ids[number]}',
                    '--cap-drop', 'ALL', '--cap-add', 'NET_ADMIN', '--security-opt', 'no-new-privileges',
                    f'{self.run}:nodes', 'sh', '-ec', '\n'.join(commands))

    def hold(self, number, operation):
        """Make the next `docker OPERATION` on a node wait until release()."""
        self.on(number, 'sh', '-c', f'rm -f {STATE}/held; printf %s "$1" >{STATE}/hold', 'sh', operation)

    def wait_held(self, number, process):
        """Wait until the held operation started, while PROCESS that causes it runs."""
        deadline = time.monotonic() + self.settle_seconds
        while self.on(number, 'test', '-e', f'{STATE}/held', check=False).returncode:
            if process.poll() is not None or time.monotonic() >= deadline:
                raise NodeStateError(f'no command reached the held operation on node-{number}')
            time.sleep(0.1)

    def release(self, number):
        self.on(number, 'rm', '-f', f'{STATE}/hold')

    def sessions(self, source, target, running):
        """The open SSH sessions from SOURCE on TARGET whose command contains RUNNING."""
        return json.loads(self.on(target, 'python3', '-c', FIND_SESSIONS, self.addresses[source], running).stdout)

    def kill_session(self, source, target, running):
        """Kill the one SSH session from SOURCE to TARGET that runs a command
        containing RUNNING, while it runs. As on a real node, the command itself
        may live on. Returns the session, for reconnect()."""
        found = self.sessions(source, target, running)
        if len(found) != 1:
            raise NodeStateError(f'{len(found)} SSH sessions from node-{source} run {running!r} on node-{target}, '
                                 'expected 1, so none was killed')
        session = dict(found[0], source=source, target=target)
        self._end_processes(target, [session['session']])
        self._wait_ended(target, [session['session']], f'the SSH session from node-{source} to node-{target} is '
                                                       'still open')
        return session

    def reconnect(self, session):
        """End what a killed session left running and open a new one between the same nodes."""
        target = session['target']
        self._end_processes(target, session['commands'])
        self._wait_ended(target, session['commands'], f'a command of the killed session still runs on node-{target}')
        self._settle('SSH did not recover after the killed session')

    def left_running(self, session):
        """The commands of a killed session that still run on its target."""
        return self._alive(session['target'], session['commands'])

    def _end_processes(self, number, pids):
        self.on(number, 'sh', '-c', 'kill -KILL "$@" 2>/dev/null; :', 'sh', *map(str, pids))

    def _alive(self, number, pids):
        script = ('import sys\nfor pid in sys.argv[1:]:\n try: state = open(f"/proc/{pid}/stat").read()'
                  '.rpartition(")")[2].split()[0]\n except OSError: continue\n if state != "Z": print(pid)')
        return [int(pid) for pid in self.on(number, 'python3', '-c', script, *map(str, pids)).stdout.split()]

    def _wait_ended(self, number, pids, problem):
        deadline = time.monotonic() + self.settle_seconds
        while alive := self._alive(number, pids):
            if time.monotonic() >= deadline:
                raise NodeStateError(f'{problem} (process {", ".join(map(str, alive))})')
            time.sleep(0.1)

    def restore(self):
        """Bring back four nodes that all answer, whatever a failed test left.
        This looks at the nodes, not at which failures were recorded as applied."""
        for number in NODES:
            if not self._running(number)[0]:
                self._restore_power(number)
            self._neighbours(number, [f'ip neigh del {self.addresses[other]} dev eth0 2>/dev/null || :'
                                      for other in NODES if other != number])
            # Everything the tests run there, such as a held command, runs as USER.
            self.on(number, 'sh', '-c', f'kill -KILL -1; rm -f {STATE}/hold {STATE}/held')
        self.off, self.sides = set(), None
        self._settle('the four nodes could not be restored', seconds=60)

    # -- cleanup ----------------------------------------------------------------

    def _owned(self, kind):
        listing = {'container': ('ps', '-aq'), 'network': ('network', 'ls', '-q'), 'image': ('image', 'ls', '-q')}[kind]
        listed = self.docker(*listing, '--no-trunc', '--filter', f'label={self.label}').split()
        return sorted(set(listed))

    def remove(self):
        """Remove what carries this run's label, by ID, and check that nothing is left."""
        if os.getpid() != self.owner or self.directory is None:
            return
        ignored = {}
        if threading.current_thread() is threading.main_thread():
            ignored = {number: signal.signal(number, signal.SIG_IGN)
                       for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        try:
            left = []
            # An interrupted `docker create` can still finish after the first listing.
            for _ in range(5):
                for identity in self._owned('container'):
                    self.docker('rm', '-f', '-v', identity, check=False)
                for identity in self._owned('network'):
                    self.docker('network', 'rm', identity, check=False)
                for identity in self._owned('image'):
                    self.docker('image', 'rm', identity, check=False)
                time.sleep(0.5)
                left = [f'{kind} {identity}' for kind in ('container', 'network', 'image')
                        for identity in self._owned(kind)]
                if not left:
                    break
            if left:
                raise RuntimeError(f'these objects of {self.run} could not be removed: ' + ', '.join(left))
            self.directory.cleanup()
            self.directory = None
            atexit.unregister(self.remove)
        finally:
            for number, handler in {**ignored, **self.handlers}.items():
                with contextlib.suppress(TypeError):
                    signal.signal(number, handler)
            self.handlers = {}
