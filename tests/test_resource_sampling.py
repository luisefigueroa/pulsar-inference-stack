"""Sampling has moved to Stack; node metrics never imply a matching workload."""
import json
import pathlib
import tempfile
import unittest
import os
import signal
import select
import subprocess
import sys
import time
from unittest.mock import patch
from types import SimpleNamespace
from scripts import resource_sample as monitor

def simulated_ranks(stack):
    """Keep the sampler, ownership checks and relay. Replace hosts and Docker."""
    rank = stack / 'scripts/resource-rank.sh'
    before, rest = rank.read_text().split('collect() {')
    relay = rest[rest.index('collect |'):]
    rank.write_text(before + 'collect() { python3 -u "$SERVICE_FIXTURE/collect.py" "${args[@]}"; }\n' + relay)
    (stack.parent / 'collect.py').write_text("""
import json,os,sys
from pathlib import Path
from types import SimpleNamespace
from functools import partial
root = Path(os.environ['SERVICE_FIXTURE'])
sys.path.insert(0, str(root/'stack'))
from scripts import resource_sample as sampler
plan = json.loads((root/'sample-plan.json').read_text())
label = sys.argv[sys.argv.index('--rank-label')+1]
row = plan['ranks'][0 if label == 'single' else int(label)]
(root/('sampler-started-'+label)).touch()
if os.environ.get('END_RANK') == label:
    sys.exit(1)

def inspect(command, **kwargs):
    assert command[1]=='inspect' and command[-1]==plan['container_name']
    labels = {'io.pulsar.gb10.managed':'true', 'io.pulsar.gb10.node-id':row['node_id'],
              'io.pulsar.gb10.rank':'single' if len(plan['ranks'])==1 else str(row['rank']),
              'io.pulsar.gb10.selected-spec-id':plan['selected_spec_id'],
              'io.pulsar.gb10.spec-id':plan['spec_id'], 'io.pulsar.gb10.topology':plan['topology_id']}
    return SimpleNamespace(returncode=0 if (root/'appeared').exists() else 1,
        stdout=json.dumps(dict(Config=dict(Labels=labels), State=dict(Pid=42,Running=True))))

sampler.subprocess.run = inspect
sampler.cgroup_for_container = partial(sampler.cgroup_for_container, proc_root=root, cgroup_root=root)
sampler.make_sample = partial(sampler.make_sample, meminfo_path=root/'meminfo', pressure_path=root/'pressure')
sampler.main()
""")
    root = stack.parent
    (root/'42').mkdir()
    (root/'42/cgroup').write_text('0::/owned\n')
    (root/'owned').mkdir()
    for name in ('current', 'peak'):
        (root/'owned'/('memory.'+name)).write_text('123\n')


class ReviewedStream(unittest.TestCase):
    def setUp(self):
        from tests.support.service_cluster import ServiceCluster
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name)
        self.cluster = ServiceCluster(self.root)
        self.path = self.root/'spec.json'
        self.settings = self.root/'settings.json'
        self.flags = ['--spec-file', str(self.path), '--settings-file', str(self.settings)]

    def preview(self, flare=True, **edits):
        from tests.test_flare_serving import install
        from tests.test_launch_settings import document
        if flare:
            spec = install(self.cluster)
        else:
            spec = self.cluster.spec(1)[0]
            self.cluster.write()
            self.path.write_text(json.dumps(spec))
        self.settings.write_text(json.dumps(document(spec, **edits)))
        plan = self.root/'sample-plan.json'
        dry = self.cluster.start(spec['spec_id'], *self.flags, '--dry-run', '--json',
                                 PULSAR_LAUNCH_PLAN_OUT=str(plan))
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.review = json.loads(dry.stdout)['result']
        self.flags += ['--settings-id', self.review['settings_id']]
        self.plan = json.loads(plan.read_text())
        self.setup_stream()

    def setup_stream(self):
        stack = self.cluster.install()
        simulated_ranks(stack)
        self.env = dict(self.cluster.env, SERVICE_STACK=str(stack), BASH_ENV=str(self.root/'start-env.sh'),
                        TMPDIR=str(self.root))
        self.command = [str(stack/'pulsar'), 'resources', '--interval', '0.1', '--jsonl']

    def verify_stream(self, *, edited=True, missing=False):
        process = subprocess.Popen(self.command+self.flags, cwd=self.root, env=self.env, bufsize=0,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        def read():
            self.assertTrue(select.select([process.stdout], [], [], 15)[0], 'stream timed out')
            line = process.stdout.readline()
            if not line:
                self.fail(process.stderr.read().decode())
            return json.loads(line)
        try:
            header = read()
            for key in ('service_id','spec_id'):
                self.assertEqual(header[key], self.plan[key])
            for key in ('settings_id','selected_spec_id'):
                if edited:
                    self.assertEqual(header[key], self.review[key])
                else:
                    self.assertNotIn(key, header)
            count = len(self.plan['ranks'])
            self.assertEqual(header['ranks'], ['single'] if count==1 else list(map(str,range(count))))
            if missing:
                for _ in range(100):
                    row = read()
                    if row['kind']=='pulsar-resource-error':
                        self.assertEqual((row['error'], row['rank']), ('sampler_ended','1'))
                        self.assertEqual(process.wait(timeout=8), 1)
                        return
                self.fail('missing rank did not stop stream')
            for attached in (False, True):
                if attached:
                    (self.root/'appeared').touch()
                wanted = set(header['ranks'])
                for _ in range(120):
                    row = read()
                    self.assertEqual(row['kind'], 'pulsar-model-serving-resource-sample')
                    if attached and row['workload'] is None:
                        continue
                    if attached:
                        self.assertEqual(row['workload']['memory_current_bytes'], 123)
                    else:
                        self.assertIsNone(row['workload'])
                    wanted.discard(row['rank'])
                    if not wanted:
                        break
                self.assertFalse(wanted)
        finally:
            if process.poll() is None:
                process.terminate()
            process.communicate(timeout=10)
            self.assertFalse(list(self.root.glob('pulsar-resources.*')))
        self.assertEqual(process.returncode,143)

    def test_recorded_service(self):
        spec, manifest = self.cluster.spec(1)
        self.plan = self.cluster.plan(spec, manifest, [0])
        from scripts.container_runtime import docker_argv
        container, = self.cluster.run(self.plan)
        container['argv'] = docker_argv(self.plan, 0, include_secrets=False)[1:]
        self.cluster.write()
        (self.root/'sample-plan.json').write_text(json.dumps(self.plan))
        self.flags = ['--service-id', self.plan['service_id']]
        self.setup_stream()
        self.verify_stream(edited=False)
        self.assertFalse(self.cluster.removed())

    def test_legacy_override(self):
        spec = self.cluster.spec(1)[0]
        self.cluster.write()
        self.path.write_text(json.dumps(spec))
        self.settings.write_text(json.dumps({'engine_args':spec['recipe']['engine_args']+['--max-num-seqs','7']}))
        self.flags = ['--spec-file',str(self.path),'--override-file',str(self.settings)]
        plan = self.root/'sample-plan.json'
        dry = self.cluster.start(spec['spec_id'], *self.flags, '--dry-run', '--json', PULSAR_LAUNCH_PLAN_OUT=str(plan))
        self.assertEqual(dry.returncode,0,dry.stderr)
        self.plan = json.loads(plan.read_text())
        self.assertNotEqual(spec['spec_id'],self.plan['spec_id'])
        self.setup_stream()
        self.verify_stream(edited=False)

    def test_flare_port(self):
        self.preview(api_port=8123)
        self.assertEqual(self.review['selected_spec_id'], self.review['spec_id'])
        self.verify_stream()

    def test_flare_concurrency(self):
        self.preview(max_concurrency=8)
        self.verify_stream()

    def test_flare_cache(self):
        self.preview(kv_cache={'mode':'shared_tokens','tokens':131072})
        self.verify_stream()

    def test_flare_combined(self):
        self.preview(api_port=8123,max_concurrency=8,kv_cache={'mode':'shared_tokens','tokens':131072})
        self.assertNotEqual(self.review['selected_spec_id'], self.review['spec_id'])
        self.verify_stream()

    def test_vllm_context(self):
        self.preview(False,context_tokens=512)
        self.verify_stream()

    def test_vllm_site(self):
        self.preview(False,api_port=8123)
        self.verify_stream()

    def test_interrupt_before_setsid(self):
        self.preview(False,context_tokens=512)
        wrapper = self.root/'bin/setsid'
        wrapper.write_text('#!/bin/bash\necho "$$" >"$SERVICE_FIXTURE/child"\nkill -TERM "$PPID"\nexec sleep 12\n')
        wrapper.chmod(0o700)
        result = subprocess.run(self.command+self.flags,cwd=self.root,env=self.env,capture_output=True,timeout=8)
        self.assertEqual(result.returncode,143)
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.root/'child').read_text()),0)
        self.assertFalse(list(self.root.glob('pulsar-resources.*')))

    def test_missing_rank(self):
        self.preview(max_concurrency=8)
        self.env['END_RANK']='1'
        self.verify_stream(missing=True)

    def test_reject_before_sampling(self):
        self.preview(api_port=8123)
        for flags in (self.flags[:-2], self.flags[:2]+self.flags[-2:], self.flags[:-1]+['bad'],
                      self.flags+['--override-file','legacy'], self.flags+['--service-id','a'*64],
                      self.flags+self.flags[-2:], self.flags+['--node','invalid'],
                      self.flags[:-1]+['a'*64], self.flags):
            with self.subTest(flags=flags):
                if flags == self.flags:
                    data = json.loads(self.settings.read_text())
                    data['settings']['api_port'] += 1
                    self.settings.write_text(json.dumps(data))
                result=subprocess.run(self.command+flags,cwd=self.root,env=self.env,capture_output=True,timeout=12)
                self.assertNotEqual(result.returncode,0)
                self.assertEqual(result.stdout,b'')
                self.assertFalse(list(self.root.glob('sampler-started-*')))


class ResourceSampling(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.tmpdir=pathlib.Path(self.temp.name)

    def test_proc_and_cgroup_readers(self) -> None:
        meminfo = self.tmpdir / "meminfo"
        meminfo.write_text(
            "MemAvailable: 1024 kB\nSwapTotal: 512 kB\nSwapFree: 128 kB\n",
            encoding="utf-8",
        )
        pressure = self.tmpdir / "pressure"
        pressure.write_text(
            "some avg10=0.00 avg60=0.00 avg300=0.00 total=42\n",
            encoding="utf-8",
        )
        cgroup = self.tmpdir / "cgroup"
        cgroup.mkdir()
        (cgroup / "memory.current").write_text("100\n", encoding="utf-8")
        (cgroup / "memory.peak").write_text("150\n", encoding="utf-8")
        (cgroup / "memory.swap.current").write_text("3\n", encoding="utf-8")
        (cgroup / "memory.events").write_text(
            "low 0\nhigh 0\nmax 0\noom 2\noom_kill 1\n",
            encoding="utf-8",
        )
        self.assertEqual(
            monitor.read_meminfo(meminfo),
            {"mem_available_bytes": 1024 * 1024, "swap_used_bytes": 384 * 1024},
        )
        self.assertEqual(monitor.read_pressure_some_total(pressure), 42)
        self.assertEqual(
            monitor.read_cgroup(cgroup),
            {
                "memory_current_bytes": 100,
                "memory_peak_bytes": 150,
                "memory_swap_current_bytes": 3,
                "oom": 2,
                "oom_kill": 1,
            },
        )

    def test_sampler_attaches_only_after_matching_owned_container_appears(self):
        proc=self.tmpdir/'proc'/'42';proc.mkdir(parents=True)
        (proc/'cgroup').write_text('0::/owned\n')
        root=self.tmpdir/'cgroups';(root/'owned').mkdir(parents=True)
        labels={'io.pulsar.gb10.managed':'true','io.pulsar.gb10.spec-id':'a'*64,
                'io.pulsar.gb10.rank':'0','io.pulsar.gb10.selected-spec-id':'d'*64,
                'io.pulsar.gb10.node-id':'node-0','io.pulsar.gb10.topology':'b'*64}
        value={'Config':{'Labels':labels},'State':{'Pid':42,'Running':True}}
        with patch.multiple(monitor,EXPECTED_RANK='0',EXPECTED_SELECTED_SPEC_ID='d'*64,EXPECTED_SPEC_ID='a'*64,EXPECTED_NODE_ID='node-0',EXPECTED_TOPOLOGY_ID='b'*64):
            with patch.object(monitor.subprocess,'run',return_value=SimpleNamespace(returncode=1,stdout='')):
                self.assertIsNone(monitor.cgroup_for_container('vllm-example',proc_root=self.tmpdir/'proc',cgroup_root=root))
            for change in ('wrong-spec','wrong-selected','wrong-rank','wrong-node','wrong-topology','unowned','matching'):
                data=json.loads(json.dumps(value))
                if change=='wrong-spec':data['Config']['Labels']['io.pulsar.gb10.spec-id']='c'*64
                if change=='wrong-rank':data['Config']['Labels']['io.pulsar.gb10.rank']='1'
                if change=='wrong-selected':data['Config']['Labels']['io.pulsar.gb10.selected-spec-id']='e'*64
                if change=='wrong-node':data['Config']['Labels']['io.pulsar.gb10.node-id']='node-9'
                if change=='wrong-topology':data['Config']['Labels']['io.pulsar.gb10.topology']='c'*64
                if change=='unowned':data['Config']['Labels']['io.pulsar.gb10.managed']='false'
                with patch.object(monitor.subprocess,'run',return_value=SimpleNamespace(returncode=0,stdout=json.dumps(data))) as run:
                    actual=monitor.cgroup_for_container('vllm-example',proc_root=self.tmpdir/'proc',cgroup_root=root)
                    self.assertEqual(actual,root/'owned' if change=='matching' else None)
                    self.assertIn('inspect',run.call_args.args[0])

    def test_invalid_interval_never_probes_docker(self):
        for interval in (float('nan'),float('inf'),0.01):
            with patch.object(monitor,'cgroup_for_container') as lookup:
                with self.assertRaises(ValueError):
                    monitor.collect(rank='single',container_name='vllm-example',interval=interval,session_token='a'*32)
                lookup.assert_not_called()

    def test_public_prelaunch_stream_needs_no_model_files_or_service(self):
        root=pathlib.Path(__file__).resolve().parents[1]
        binaries=self.tmpdir/'bin';binaries.mkdir()
        python=binaries/'python3'
        python.write_text('#!'+sys.executable+'\n'+'''
import json,os,sys,time
if any(arg.endswith('/resource_sample.py') for arg in sys.argv[1:]):
 rank=sys.argv[sys.argv.index('--rank-label')+1]
 while True:
  print(json.dumps({'schema_version':1,'kind':'pulsar-model-serving-resource-sample','rank':rank,'workload':None,'node':{'mem_available_bytes':1024}}),flush=True)
  time.sleep(.1)
os.execv(sys.executable,[sys.executable,*sys.argv[1:]])
''');python.chmod(0o700)
        environment=self.tmpdir/'env.sh'
        environment.write_text(f'''
. '{root}/scripts/lib.sh'
load_cluster_topology() {{ CLUSTER_TOPOLOGY_ID={'b'*64}; CLUSTER_TOPOLOGY_COUNT=1; CLUSTER_TOPOLOGY_LOADED=1; CLUSTER_NODE_IDS=(node-0); CLUSTER_NODE_HOSTNAMES=(fixture); CLUSTER_NODE_SSH_HOSTS=(local); }}
resolve_single_node_placement() {{ load_cluster_topology; SINGLE_NODE_INDEX=0; SINGLE_NODE_REMOTE=0; SINGLE_NODE_ID=node-0; }}
''')
        process=subprocess.Popen([str(root/'pulsar'),'resources','--spec-file',str(root/'tests/fixtures/contracts/spec.json'),'--jsonl'],
            cwd=self.tmpdir,env={**os.environ,'PATH':str(binaries)+os.pathsep+os.environ['PATH'],'BASH_ENV':str(environment),
                'PULSAR_MODEL_LIBRARY_DIR':str(self.tmpdir/'state')},text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
        try:
            ready,_,_=select.select([process.stdout],[],[],8)
            self.assertTrue(ready,'resource header was not emitted')
            header=json.loads(process.stdout.readline())
            self.assertEqual(header['kind'],'pulsar-resource-stream')
            ready,_,_=select.select([process.stdout],[],[],8)
            self.assertTrue(ready,'resource sample was not emitted')
            sample=json.loads(process.stdout.readline())
            self.assertIsNone(sample['workload'])
            self.assertEqual(sample['node']['mem_available_bytes'],1024)
            self.assertFalse((self.tmpdir/'state'/'services').exists())
        finally:
            if process.poll() is None: os.killpg(process.pid,signal.SIGTERM)
            try: process.communicate(timeout=6)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid,signal.SIGKILL);process.communicate()

    def test_public_selected_prelaunch_stream_samples_only_the_ordered_remote_pair(self):
        from tests.test_container_runtime import fixture
        root=pathlib.Path(__file__).resolve().parents[1]
        spec=fixture(2)[0];path=self.tmpdir/'selected-spec.json';path.write_text(json.dumps(spec))
        environment=self.tmpdir/'selected-env.sh'
        environment.write_text(f'''
. '{root}/scripts/lib.sh'
load_cluster_topology() {{
 CLUSTER_TOPOLOGY_ID={'b'*64}; CLUSTER_TOPOLOGY_COUNT=3; CLUSTER_TOPOLOGY_LOADED=1
 CLUSTER_NODE_IDS=(node-0 node-1 node-2); CLUSTER_NODE_HOSTNAMES=(rank-0 rank-1 rank-2)
 CLUSTER_NODE_SSH_HOSTS=(local alias-1 alias-2); CLUSTER_NODE_CONTROL_IPS=(192.0.2.1 192.0.2.2 192.0.2.3)
 CLUSTER_NODE_CONTROL_IFS=(eth0 eth0 eth0)
}}
require_cluster_nodes() {{ load_cluster_topology; [ "$1" -le 3 ]; }}
require_profile_topology() {{ load_cluster_topology; }}
require_topology_ssh_trust() {{ return 0; }}
ssh_node() {{
 printf '%s\\n' "$1" >>'{self.tmpdir}/samplers'
 python3 -u - "$@" <<'PY_SAMPLE'
import json,sys,time
rank=sys.argv[sys.argv.index('--rank-label')+1]
while True:
 print(json.dumps({{'schema_version':1,'kind':'pulsar-model-serving-resource-sample','rank':rank,'workload':None,'node':{{'mem_available_bytes':1024}}}}),flush=True)
 time.sleep(.1)
PY_SAMPLE
}}
''')
        process=subprocess.Popen([str(root/'pulsar'),'resources','--spec-file',str(path),
            '--placement-nodes','node-2,node-1','--jsonl'],cwd=self.tmpdir,
            env={**os.environ,'BASH_ENV':str(environment),'PULSAR_MODEL_LIBRARY_DIR':str(self.tmpdir/'state')},
            text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
        try:
            self.assertTrue(select.select([process.stdout],[],[],8)[0])
            header=json.loads(process.stdout.readline());self.assertEqual(header['ranks'], ['0','1'])
            ranks=set()
            deadline=time.monotonic()+8
            while len(ranks)<2 and time.monotonic()<deadline:
                if select.select([process.stdout],[],[],1)[0]:
                    row=json.loads(process.stdout.readline())
                    if row.get('kind')=='pulsar-model-serving-resource-sample':ranks.add(row['rank'])
            self.assertEqual(ranks, {'0','1'})
            self.assertCountEqual((self.tmpdir/'samplers').read_text().splitlines(), ['2','1'])
            self.assertFalse((self.tmpdir/'state'/'services').exists())
        finally:
            if process.poll() is None:os.killpg(process.pid,signal.SIGTERM)
            try:process.communicate(timeout=6)
            except subprocess.TimeoutExpired:os.killpg(process.pid,signal.SIGKILL);process.communicate()

    def test_a_sampler_that_ends_names_its_rank_and_node_and_fails_the_stream(self):
        from tests.test_container_runtime import fixture
        root=pathlib.Path(__file__).resolve().parents[1]
        spec=fixture(2)[0];path=self.tmpdir/'selected-spec.json';path.write_text(json.dumps(spec))
        environment=self.tmpdir/'ending-env.sh'
        # The node-1 sampler (rank 1, hostname rank-1) ends after two samples, as a lost SSH session would.
        environment.write_text(f'''
. '{root}/scripts/lib.sh'
load_cluster_topology() {{
 CLUSTER_TOPOLOGY_ID={'b'*64}; CLUSTER_TOPOLOGY_COUNT=3; CLUSTER_TOPOLOGY_LOADED=1
 CLUSTER_NODE_IDS=(node-0 node-1 node-2); CLUSTER_NODE_HOSTNAMES=(rank-0 rank-1 rank-2)
 CLUSTER_NODE_SSH_HOSTS=(local alias-1 alias-2); CLUSTER_NODE_CONTROL_IPS=(192.0.2.1 192.0.2.2 192.0.2.3)
 CLUSTER_NODE_CONTROL_IFS=(eth0 eth0 eth0)
}}
require_cluster_nodes() {{ load_cluster_topology; [ "$1" -le 3 ]; }}
require_profile_topology() {{ load_cluster_topology; }}
require_topology_ssh_trust() {{ return 0; }}
ssh_node() {{
 python3 -u - "$1" "$@" <<'PY_SAMPLE'
import json,sys,time
rank=sys.argv[sys.argv.index('--rank-label')+1]
for count in range(2 if sys.argv[1]=='1' else 10**6):
 print(json.dumps({{'schema_version':1,'kind':'pulsar-model-serving-resource-sample','rank':rank,'workload':None,'node':{{'mem_available_bytes':1024}}}}),flush=True)
 time.sleep(.1)
PY_SAMPLE
}}
''')
        process=subprocess.run([str(root/'pulsar'),'resources','--spec-file',str(path),
            '--placement-nodes','node-2,node-1','--jsonl'],cwd=self.tmpdir,
            env={**os.environ,'BASH_ENV':str(environment),'PULSAR_MODEL_LIBRARY_DIR':str(self.tmpdir/'state')},
            text=True,capture_output=True,timeout=30)
        rows=[json.loads(line) for line in process.stdout.splitlines()]
        self.assertEqual(rows[-1],{'schema_version':1,'kind':'pulsar-resource-error','rank':'1','error':'sampler_ended'})
        # A failed stream exits 1; an interrupted one exits 128+signal.
        self.assertEqual(process.returncode,1,process.stderr)
        self.assertIn('error: the resource sampler for rank 1 on rank-1 ended; the stream stopped',process.stderr)

    def test_an_invalid_interval_is_a_usage_error(self):
        root=pathlib.Path(__file__).resolve().parents[1]
        for value in ('0.01','61','nan','fast'):
            with self.subTest(value=value):
                result=subprocess.run(['bash',str(root/'scripts/resources.sh'),'--service-id','a'*64,'--interval',value,'--jsonl'],
                                      text=True,capture_output=True,timeout=30)
                self.assertEqual((result.returncode,result.stderr.strip()),
                                 (2,'error: --interval must be a number of seconds from 0.1 to 60'))

if __name__=='__main__':unittest.main()
