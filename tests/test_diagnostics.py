"""Read-only diagnostics and explicit image staging over parameterized fake nodes."""
import copy
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT));sys.path.insert(0,str(ROOT/'tests'))
from test_runtime_binding import fixture
from support import hf_double
from support.contract_output import assert_document_kind


class Diagnostics(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)
        self.spec,self.path,self.prepared,self.facts,self.plan,self.containers,self.images=fixture(self.root,3)
        for rank in range(3):hf_double.install(self.root/f'hf-{rank}')
        (self.root/'releases').mkdir();(self.root/'homes').mkdir();(self.root/'views').mkdir()
        for image in self.images:image.update(Architecture='arm64',Os='linux')
        (self.root/'image.json').write_text(json.dumps(self.images[0]))
        tool=self.root/'docker.py';tool.write_text('''#!/usr/bin/env python3
import json,os,pathlib,sys
root=pathlib.Path(os.environ['DIAG_ROOT']);args=sys.argv[1:];rank=int(os.environ.get('DIAG_RANK','0'));mode=os.environ['DIAG_MODE']
if args[0]=='info':print('nvidia' if '-f' in args else 'Runtimes: nvidia');sys.exit(0)
if args[:2]==['image','inspect']:
 if (mode in ('missing-pull','missing-ref-after-load') and rank==1 and not (root/'pulled').exists()) or (mode=='lost-and-missing' and rank==2) or (mode=='missing-controller' and rank==0):sys.exit(1)
 if mode in ('named-success','export-tag-collision','export-tag-unobservable','export-tag-drift','export-ref-missing') and rank>0 and not (root/('loaded-'+str(rank))).exists():sys.exit(1)
 image=json.loads((root/'image.json').read_text())
 if '--format' in args and '.RepoTags' in args[args.index('--format')+1]:
  print('\\n'.join(image.get('RepoTags',[])));sys.exit(0)
 # other-name: rank 1 holds the pinned content only under a local name, found by its digest.
 if mode in ('other-name','other-name-controller') and rank==(1 if mode=='other-name' else 0) and not (root/'pulled').exists():
  if not args[-1].startswith('sha256:'):sys.exit(1)
  image.update(Id=args[-1],RepoTags=['pulsar-local/model:latest'],RepoDigests=[])
 # untagged-after-load: rank 1 lacks the image; a copy loads its content without any name (the containerd store).
 if mode=='untagged-after-load' and rank==1 and not (root/'pulled').exists():
  if not (root/'loaded-1').exists() or not args[-1].startswith('sha256:'):sys.exit(1)
  image.update(Id=args[-1],RepoTags=[],RepoDigests=[])
 if mode.startswith('remote-offline'):
  if rank==1 and not (root/'loaded-1').exists():sys.exit(1)
  if (rank==0 and mode=='remote-offline-unverified') or (rank==1 and mode=='remote-offline-lost-digest'):
   image['RepoDigests']=[]
 if mode=='wrong-image' and rank==1:image['RepoDigests']=['example/image@sha256:'+'f'*64]
 if mode=='legacy-image-id-only':image['RepoDigests']=[]
 if mode=='wrong-repository':image['RepoDigests']=['other/repository@'+image['RepoDigests'][0].split('@')[1]]
 if mode=='export-ref-missing' and rank>0:image['RepoDigests']=[]
 if len(args)==4 and '--format' not in args:
  if args[-1].endswith(':removed-tag'):sys.exit(1)
  tagged=dict(image)
  if mode=='export-tag-mismatch' or (mode=='export-tag-drift' and (root/'loaded-1').exists()):tagged['Id']='sha256:'+'f'*64
  print(json.dumps([image,tagged]));sys.exit(0)
 print(json.dumps(image));sys.exit(0)
if args[:2]==['image','ls']:
 if mode=='export-tag-unobservable':sys.exit(1)
 if mode=='export-tag-collision':print('sha256:'+'f'*64)
 sys.exit(0)
if args[0] in ('pull','save','load'):
 with (root/'mutations').open('a') as f:f.write(args[0]+' '+str(rank)+'\\n')
 if args[0]=='pull':(root/'pulled').touch()
 if args[0]=='save':
  with (root/'saved-references').open('a') as f:f.write(args[1]+'\\n')
  sys.stdout.write('image-fixture')
 if args[0]=='load':sys.stdin.read();(root/('loaded-'+str(rank))).touch()
 sys.exit(0)
if args[0]=='ps':sys.exit(0)
sys.exit(2)
''');tool.chmod(0o755)
        gpu=self.root/'gpu';gpu.write_text('#!/usr/bin/env bash\nif [ "$DIAG_MODE" = gpu-wrong ]; then echo Other; else echo "NVIDIA GB10"; fi\n');gpu.chmod(0o755)
        envfile=self.root/'env.sh';envfile.write_text(f'''
. {shlex.quote(str(ROOT/'scripts/lib.sh'))}
uname() {{ echo aarch64; }}
ss() {{ :; }}
curl() {{ return 1; }}
load_cluster_topology() {{
 [ "$DIAG_MODE" != no-topology ] || return 1
 CLUSTER_TOPOLOGY_LOADED=1; CLUSTER_TOPOLOGY_ID={'c'*64}; CLUSTER_TOPOLOGY_COUNT=3; CLUSTER_TOPOLOGY_SSH_TRUSTED=1
 CLUSTER_NODE_IDS=(node-0 node-1 node-2); CLUSTER_NODE_HOSTNAMES=(rank-0 rank-1 rank-2)
 CLUSTER_NODE_SSH_HOSTS=(local alias-1 alias-2); CLUSTER_NODE_CONTROL_IPS=(192.0.2.1 192.0.2.2 192.0.2.3)
 CLUSTER_NODE_CONTROL_IFS=(eth0 eth0 eth0); CLUSTER_PROFILE_HCAS=(mlx5_0 mlx5_0 mlx5_0)
}}
require_profile_topology() {{ load_cluster_topology; }}
require_cluster_nodes() {{ load_cluster_topology; [ "$1" -le "$CLUSTER_TOPOLOGY_COUNT" ]; }}
require_topology_ssh_trust() {{ load_cluster_topology; }}
mem_available_gib_local() {{ if [ "$DIAG_MODE" = memory-low ]; then echo 0; else echo 120; fi; }}
mem_available_gib_remote() {{ [ "$DIAG_MODE" != remote-memory-unreadable ] || return 1; echo 120; }}
mem_total_gib_local() {{ echo 100; }}
mem_total_gib_remote() {{ echo 100; }}
profile_service_is_proven_running() {{ return 1; }}
probe_node_json_for_rank() {{
 if [ "${{2:-}}" = --prerequisites-only ]; then
  # The real probe, in a node's synthetic environment: only the hf double's
  # PATH and HOME, so this machine's hf, login and the Hub are never reached.
  local canned="DIAG_PREREQ_JSON_$1" mode="DIAG_HF_MODE_$1" hf="$DIAG_ROOT/hf-$1"
  [ "$DIAG_MODE" != remote-prerequisites-fail ] || [ "$1" = 0 ] || return 255
  if [ -n "${{!canned:-}}" ]; then printf '%s\\n' "${{!canned}}"; return 0; fi
  env -i PATH="$hf/bin" HOME="$hf/node-home" PULSAR_TEST_HF_ROOT="$hf" PULSAR_TEST_HF_MODE="${{!mode:-accepted}}" \\
   LANG=C.UTF-8 PYTHONDONTWRITEBYTECODE=1 {shlex.quote(sys.executable)} {shlex.quote(str(ROOT/'scripts/probe-node.py'))} \\
   --local --ssh-host local --prerequisites-only
  return
 fi
 [ "$DIAG_MODE" != remote-probe-fail ] || return 1
 if [ "$DIAG_MODE" = remote-probe-unreadable ] && [ "$1" != 0 ]; then echo '[]'; return 0; fi
 local docker=true; [ "$DIAG_MODE" != remote-docker-down ] || [ "$1" = 0 ] || docker=false
 local qualified=true node="node-$1"
 if [ "$DIAG_MODE" = remote-unqualified ] && [ "$1" != 0 ]; then qualified=false; node=other; fi
 printf '{{"gpu":"NVIDIA GB10","arch":"aarch64","docker_ok":%s,"docker_nvidia":%s,"qualified":%s,"node_id":"%s"}}\\n' "$docker" "$docker" "$qualified" "$node"
}}
ssh_node() {{
 local rank="$1" cmd="$2"
 if [ "$DIAG_MODE" = remote-offline-unreachable ] && [ -e "$DIAG_ROOT/loaded-1" ]; then return 255; fi
 if [ "$DIAG_MODE" = lost-and-missing ] && [ "$rank" = 1 ]; then return 255; fi
 [ "$cmd" != true ] || return 0
 case "$cmd" in
  'docker info'*) DIAG_RANK="$rank" "$PULSAR_DOCKER" info >/dev/null ;;
  # The command is shell-quoted; eval passes the inspected reference through.
  'docker image inspect'*) eval "DIAG_RANK=$rank $PULSAR_DOCKER ${{cmd#docker }}" ;;
  'docker image ls'*) DIAG_RANK="$rank" "$PULSAR_DOCKER" image ls ;;
  'docker pull'*) DIAG_RANK="$rank" "$PULSAR_DOCKER" pull ;;
  'docker load'*) DIAG_RANK="$rank" "$PULSAR_DOCKER" load ;;
  *) return 2 ;;
 esac
}}
''')
        # Settings exported by the shell that runs the tests (state files, topology,
        # libraries) must not reach the scripts under test; keep only the rest.
        inherited={key:value for key,value in os.environ.items()
                   if not key.startswith(('PULSAR_','CLUSTER_','DETECT_FABRIC_','_PULSAR_'))
                   and key not in ('BASH_ENV','ENV','PYTHONPATH','GUM_BIN')}
        self.env={**inherited,'BASH_ENV':str(envfile),'DIAG_ROOT':str(self.root),'DIAG_MODE':'ok','PULSAR_DOCKER':str(tool),'PULSAR_NVIDIA_SMI':str(gpu),'PULSAR_SPEC_FILE':str(self.path),'PULSAR_RELEASES_ROOT':str(self.root/'releases'),'PULSAR_OVERLAY_PATH':str(self.root/'absent'),'VLLM_IMAGE_MAINLINE':'example/image','PULSAR_HOME_ROOT':str(self.root/'homes'),'PULSAR_HOT_ROOT':str(self.root/'views'),'PULSAR_COLD_ROOT':'','VLLM_EXTRA_ARGS':'','EXTRA_ENV':'','COLUMNS':'48','NO_COLOR':'1'}

        # Start and weight checks must use only this test's library and locks.
        self.env['PULSAR_SELFTEST'] = '1'
        self.env['PULSAR_JOB_TEST_ROOT'] = str(self.root)
        self.env['PULSAR_COLD_STORAGE_TEST_DOTENV'] = str(self.root / 'absent-env')
        self.env['PULSAR_MODEL_LIBRARY_DIR'] = str(self.root / 'diagnostic-library')
        self.env.pop('PULSAR_MODEL_LIBRARY_LOCK_FILE', None)
        self.env.pop('PULSAR_MODEL_LIBRARY_HOT_LOCK_FILE', None)

    def run_tool(self,name,args=(),mode='ok',extra=None):
        return subprocess.run(['bash',str(ROOT/'scripts'/name),*args],env={**self.env,'DIAG_MODE':mode,**(extra or {})},cwd=ROOT,text=True,capture_output=True)

    def test_doctor_empty_catalog_is_not_missing_library_health(self):
        result=self.run_tool('doctor.sh',['--json'])
        self.assertEqual(result.returncode,0,result.stderr)
        doc=json.loads(result.stdout);self.assertEqual(doc['kind'],'pulsar-doctor')
        assert_document_kind(self,'doctor',doc)
        self.assertNotEqual(doc['result'],'fail')
        self.assertTrue(any(c['id']=='catalog' and '0 catalog' in c['message'] for c in doc['checks']))
        self.assertFalse((self.root/'mutations').exists())

    def test_doctor_hardware_topology_and_memory_failures_are_visible(self):
        for mode in ('gpu-wrong','remote-probe-fail','no-topology','memory-low'):
            result=self.run_tool('doctor.sh',['--json'],mode)
            with self.subTest(mode=mode):
                self.assertNotEqual(result.returncode,0,result.stdout)
                self.assertEqual(json.loads(result.stdout)['result'],'fail')
                # A doctor that found a blocking issue still prints its document, and exits 1.
                self.assertEqual(result.returncode,1,result.stderr)
                assert_document_kind(self,'doctor',json.loads(result.stdout))
                # Every failed row says what to do next, not only what is wrong.
                failed=[c['message'] for c in json.loads(result.stdout)['checks'] if c['level']=='fail']
                self.assertTrue(failed)
                for message in failed:
                    self.assertRegex(message,r'; (run|install|fix|free|inspect|start|this (host|node))|scripts/check-catalog',message)
                self.assertFalse((self.root/'mutations').exists())

    def test_remote_docker_down_leaves_its_nvidia_runtime_unobserved(self):
        result=self.run_tool('doctor.sh',['--json'],'remote-docker-down')
        rows={c['id']:c for c in json.loads(result.stdout)['checks']}
        self.assertEqual(rows['rank_1_docker_ok']['level'],'fail')
        self.assertIn('start or install Docker',rows['rank_1_docker_ok']['message'])
        # The runtime query needs Docker; its absence is not reported as a missing toolkit.
        self.assertEqual(rows['rank_1_docker_nvidia']['level'],'warn')
        self.assertNotIn('install the NVIDIA Container Toolkit',rows['rank_1_docker_nvidia']['message'])

    def test_ready_is_green_only_where_a_terminal_shows_it(self):
        # PULSAR_COLOR=always: the menu's pager shows this captured output on a terminal.
        terminal = {'NO_COLOR': '', 'TERM': 'xterm-256color'}
        for extra, colored in (({**terminal, 'PULSAR_COLOR': 'always'}, True), (terminal, False),
                               ({**terminal, 'PULSAR_COLOR': 'always', 'NO_COLOR': '1'}, False),
                               ({**terminal, 'PULSAR_COLOR': 'never'}, False)):
            with self.subTest(extra=extra):
                result = self.run_tool('doctor.sh', extra=extra)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('READY — host checks passed', re.sub(r'\x1b\[[0-9;]*m', '', result.stdout))
                self.assertEqual('\x1b[1;32mREADY\x1b[0m — ' in result.stdout, colored, result.stdout)
                # NO_COLOR keeps READY bold; never prints no escape codes.
                self.assertEqual('\x1b' in result.stdout, extra.get('PULSAR_COLOR') == 'always', result.stdout)

    def test_doctor_groups_checks_under_each_node(self):
        result = self.run_tool('doctor.sh', mode='remote-docker-down')
        self.assertEqual(result.returncode, 1, result.stderr)
        lines = result.stdout.splitlines()
        self.assertTrue(all(len(line) <= 48 for line in lines), result.stdout)
        headings = [line for line in lines if line and not line.startswith(' ') and ' — ' not in line]
        self.assertEqual(headings[1:], ['Cluster membership', 'rank-1', 'rank-2', 'Catalog'])
        self.assertTrue(headings[0].endswith(' (this node)'), headings[0])
        # Rows sit under their node: the hostname prefix stays in JSON only.
        self.assertNotIn('rank-1:', result.stdout)
        section = result.stdout.split('\nrank-1\n')[1].split('\n\n')[0]
        self.assertIn('  FAIL  Docker unavailable; start or install', section)
        self.assertIn('  warn  Docker NVIDIA runtime not observed', section)
        self.assertIn('  ok    120 GiB memory available', section)
        self.assertTrue(lines[-2].startswith('NOT READY — 2 blocking issues above'), lines[-2:])
        rows = {c['id']: c for c in json.loads(self.run_tool('doctor.sh', ['--json'], 'remote-docker-down').stdout)['checks']}
        self.assertEqual(rows['rank_1_memory']['message'], 'rank-1: MemAvailable 120 GiB')
        self.assertNotIn('`', json.dumps(rows))

    def test_a_path_with_a_backtick_is_reported_exactly(self):
        # Marks are added to what people read, never removed from a value.
        home = self.root / 'ho`mes'
        home.mkdir()
        rows = [c for c in json.loads(self.run_tool('doctor.sh', ['--json'], extra={'PULSAR_HOME_ROOT': str(home)})
                                      .stdout)['checks'] if c['id'] == 'model_storage']
        self.assertEqual(rows[0]['message'], f'Managed storage directory accessible: {home}')
        styled = self.run_tool('doctor.sh', extra={'PULSAR_HOME_ROOT': str(home), 'PULSAR_COLOR': 'always',
                                                   'NO_COLOR': '', 'COLUMNS': '400'}).stdout
        self.assertIn(f'Managed storage directory accessible: {home}\n', styled)

    def test_a_remote_value_with_a_backtick_is_reported_exactly(self):
        # A node's own words reach JSON unchanged; only the template loses its marks.
        canned = {'prerequisites': {'python': {'ok': True, 'version': '3.12`x'}, 'flock': False, 'rsync': True,
                                    'hf': {'state': 'ok', 'version': '1.0', 'login': 'missing'}}}
        rows = {c['id']: c for c in json.loads(self.run_tool('doctor.sh', ['--json'], extra={
            'DIAG_PREREQ_JSON_1': json.dumps(canned)}).stdout)['checks']}
        self.assertEqual(rows['rank_1_python']['message'], 'rank-1: Python 3.12`x')
        self.assertEqual(rows['rank_1_flock']['message'], 'rank-1: flock not found; install util-linux on this node '
                                                          '(docs/OPERATIONS.md#installation-prerequisites)')
        self.assertTrue(rows['rank_1_hf_login']['message'].endswith('To add one, run hf auth login on this node'))
        human = self.run_tool('doctor.sh', extra={'DIAG_PREREQ_JSON_1': json.dumps(canned), 'COLUMNS': '400'}).stdout
        self.assertIn('ok    Python 3.12`x\n', human)

    def test_remote_rows_mark_commands_for_people_and_not_in_json(self):
        rows = {c['id']: c for c in json.loads(self.run_tool('doctor.sh', ['--json'], 'remote-unqualified').stdout)['checks']}
        self.assertEqual(rows['rank_1_qualified']['message'],
                         'rank-1: platform or RDMA prerequisites not verified; run ./pulsar topology check')
        self.assertEqual(rows['rank_2_node_id']['message'],
                         'rank-2: node identity differs from saved membership; run ./pulsar topology check')
        styled = self.run_tool('doctor.sh', mode='remote-unqualified',
                               extra={'PULSAR_COLOR': 'always', 'NO_COLOR': '', 'COLUMNS': '100'}).stdout
        self.assertIn('node identity differs from saved membership; run \x1b[36m./pulsar topology check\x1b[0m', styled)
        # A probe answer that is not an object becomes one row, worded the same way.
        unreadable = {c['id']: c for c in json.loads(self.run_tool('doctor.sh', ['--json'],
                                                                   'remote-probe-unreadable').stdout)['checks']}
        self.assertEqual(unreadable['rank_1_probe']['message'],
                         'rank-1: Unreadable remote hardware probe; run ./pulsar topology check')
        self.assertNotIn('`', json.dumps(rows) + json.dumps(unreadable))
        human = self.run_tool('doctor.sh', mode='remote-probe-unreadable', extra={'COLUMNS': '100'}).stdout
        self.assertIn('FAIL  Unreadable remote hardware probe; run ./pulsar topology check', human)

    def test_doctor_marks_commands_and_counts_warnings(self):
        result = self.run_tool('doctor.sh', mode='memory-low', extra={'PULSAR_COLOR': 'always', 'NO_COLOR': '',
                                                                     'COLUMNS': '100'})
        self.assertIn('\x1b[1;31mFAIL\x1b[0m  ', result.stdout)
        self.assertIn('\x1b[36m./pulsar inventory\x1b[0m', result.stdout)
        self.assertIn('\x1b[33mwarn\x1b[0m  API key authentication is not configured', result.stdout)
        self.assertIn('\x1b[1;31mNOT READY\x1b[0m — 1 blocking issue above', result.stdout)
        self.assertNotIn('\x1b[32mok', result.stdout)
        # JSON keeps its message, without the marks.
        rows = {c['id']: c for c in json.loads(self.run_tool('doctor.sh', ['--json'], 'memory-low').stdout)['checks']}
        self.assertRegex(rows['memory']['message'], r'^MemAvailable 0 GiB < hard floor \d+ GiB; free memory or '
                                                    r'stop other GPU work \(\./pulsar inventory\)$')

    def test_narrow_doctor_and_image_output(self):
        result=self.run_tool('doctor.sh');self.assertEqual(result.returncode,0,result.stderr)
        self.assertIn('catalog is empty',result.stdout)
        result=self.run_tool('check-image.sh',[self.spec['spec_id']]);self.assertEqual(result.returncode,0,result.stderr)
        self.assertTrue(all(len(line)<=48 for line in result.stdout.splitlines()))

    def test_images_all_ranks_and_failure_priority(self):
        result=self.run_tool('check-image.sh',[self.spec['spec_id'],'--json'])
        self.assertEqual(result.returncode,0,result.stderr);self.assertEqual(len(json.loads(result.stdout)['ranks']),3)
        for mode,state in [('lost-and-missing','rank-unreachable'),('wrong-image','rank-docker-error')]:
            result=self.run_tool('check-image.sh',[self.spec['spec_id'],'--json'],mode)
            self.assertNotEqual(result.returncode,0);self.assertEqual(json.loads(result.stdout)['state'],state)
        self.assertFalse((self.root/'mutations').exists())

    def test_memory_json_and_low_memory(self):
        result=self.run_tool('check-memory.sh',[self.spec['spec_id'],'--json'])
        self.assertEqual(result.returncode,0,result.stderr);self.assertEqual(len(json.loads(result.stdout)['rank_available_gib']),3)
        result=self.run_tool('check-memory.sh',[self.spec['spec_id'],'--json'],'memory-low')
        self.assertEqual(result.returncode,1,result.stderr);self.assertEqual(json.loads(result.stdout)['result'],'fail')

    def test_a_check_that_could_not_run_exits_3(self):
        # 0 pass, 1 the condition failed, 2 memory warning, 3 the check could not run.
        spec_id,wrong=self.spec['spec_id'],'f'*64
        for name,args in (('check-image.sh',[wrong]),('check-memory.sh',[wrong]),('check-weights.sh',[wrong]),
                          ('check-memory.sh',[spec_id,'--bogus']),('check-weights.sh',[spec_id,'--node'])):
            with self.subTest(name=name,args=args):
                result=self.run_tool(name,args)
                self.assertEqual(result.returncode,3,result.stderr)
        # pulsar image check runs check-image.sh directly: a usage mistake there exits 2.
        for args in ([],['--json'],[spec_id,'--bogus'],[spec_id,'--node'],[spec_id,'--node','--json']):
            with self.subTest(name='check-image.sh',args=args):
                result=self.run_tool('check-image.sh',args)
                self.assertEqual(result.returncode,2,result.stderr)
                self.assertTrue(result.stderr.startswith('error: '),result.stderr)
        # An unreadable node is a check that could not run, never a node with 0 GiB available.
        result=self.run_tool('check-memory.sh',[spec_id,'--json'],'remote-memory-unreadable')
        self.assertEqual(result.returncode,3,result.stderr)
        self.assertIn('cannot read available memory on alias-1',result.stderr)
        result=self.run_tool('doctor.sh',['--json'],'remote-memory-unreadable')
        rows={c['id']:c for c in json.loads(result.stdout)['checks']}
        self.assertEqual(rows['rank_1_memory']['level'],'fail')
        self.assertIn('memory unavailable',rows['rank_1_memory']['message'])

    def test_the_check_convention_keeps_interrupts_and_usage_mistakes(self):
        # 3 is a check that could not run; an interrupt stays 128+signal even when a
        # child caught the signal and exited with it, and keep-usage keeps usage_die's 2.
        for body,status in (('exit 130',130),('exit 143',143),('exit 1',3),('exit 255',3),
                            ('usage_die "bad flag"',2),('check_result 1',1)):
            with self.subTest(body=body):
                result=subprocess.run(['bash','-c',f". {shlex.quote(str(ROOT/'scripts/lib.sh'))}; "
                                       f"check_exit_convention keep-usage; {body}"],text=True,capture_output=True)
                self.assertEqual(result.returncode,status,result.stderr)

    def test_image_preview_and_confirmation(self):
        spec_id=self.spec['spec_id']
        for flags in (['--plan'],[]):
            result=self.run_tool('sync-image.sh',[spec_id,*flags],'missing-pull')
            # Without --yes, staging refuses after looking (1), like every approval gate; 2 means nothing ran.
            self.assertEqual(result.returncode,0 if flags else 1,result.stderr)
            self.assertFalse((self.root/'mutations').exists())
        self.assertEqual(result.stderr.strip(),
                         f'error: the pinned image is missing on rank-1 (rank 1); nothing was staged. '
                         f'Next: ./pulsar image stage {spec_id} --plan, then rerun it with --yes')
        # The suggestion repeats the operator's selection and mode.
        result=self.run_tool('sync-image.sh',[spec_id,'--pull','--placement-nodes','rank-0,rank-1,rank-2'],'missing-pull')
        self.assertIn(f'Next: ./pulsar image stage {spec_id} --pull --placement-nodes rank-0,rank-1,rank-2 --plan',
                      result.stderr)
        # Following it keeps the registry fallback the operator already granted.
        result=self.run_tool('sync-image.sh',[spec_id,'--pull-if-stream-incomplete'],'missing-pull')
        self.assertIn(f'Next: ./pulsar image stage {spec_id} --pull-if-stream-incomplete --plan',result.stderr)
        # An image already present needs no approval.
        result=self.run_tool('sync-image.sh',[spec_id])
        self.assertEqual(result.returncode,0,result.stderr)
        # Staging copies from this node; when it lacks the image too, the next step pulls.
        result=self.run_tool('sync-image.sh',[spec_id],'missing-controller')
        self.assertEqual(result.returncode,1,result.stderr)
        self.assertIn('missing on rank-0 (rank 0); nothing was staged. This node lacks it too, so staging must pull '
                      f'the exact digest from its registry. Next: ./pulsar image stage {spec_id} --pull --plan',
                      ' '.join(result.stderr.split()))

    def test_image_check_names_the_nodes_and_one_next_step(self):
        spec_id=self.spec['spec_id']
        for mode,text,next_step in (
                ('missing-pull',f'the pinned image is missing on rank-1 (rank 1)',f'./pulsar image stage {spec_id} --plan'),
                ('missing-controller',f'the pinned image is missing on rank-0 (rank 0)',f'./pulsar image stage {spec_id} --pull --plan'),
                ('lost-and-missing','rank-1 (rank 1) could not be reached, so the image there is unknown; the pinned '
                                    'image is missing on rank-2 (rank 2)','./pulsar topology check')):
            with self.subTest(mode=mode):
                result=self.run_tool('check-image.sh',[spec_id],mode)
                self.assertEqual(result.returncode,1,result.stderr)
                *problem,last=result.stdout.splitlines()
                self.assertEqual(' '.join(' '.join(problem).split()),'FAIL image '+text)
                # The next command is never wrapped, so it can be copied whole.
                self.assertEqual(last.strip(),'Next: '+next_step)
        # Start runs the same check and gives its own next step.
        result=self.run_tool('check-image.sh',[spec_id],'missing-pull',{'PULSAR_RUN_BY_START':'1'})
        self.assertEqual(' '.join(result.stdout.split()),'FAIL image the pinned image is missing on rank-1 (rank 1)')
        result=self.run_tool('sync-image.sh',[self.spec['spec_id'],'--pull','--yes'],'missing-pull')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual((self.root/'mutations').read_text(),'pull 1\n')

    def test_stream_failure_never_silently_pulls(self):
        result=self.run_tool('sync-image.sh',[self.spec['spec_id'],'--yes'],'missing-ref-after-load')
        self.assertNotEqual(result.returncode,0)
        self.assertNotIn('pull',(self.root/'mutations').read_text())
        self.assertIn('rerun with --pull to pull the exact digest',result.stderr)

    def test_a_copy_that_lost_the_pinned_name_says_what_arrived_and_what_adds_the_name(self):
        spec_id=self.spec['spec_id']
        selection=['--placement-nodes','rank-0,rank-1,rank-2']
        # The preview warns, on stderr, that a copy can leave the name unrecorded.
        result=self.run_tool('sync-image.sh',[spec_id,*selection,'--plan'],'untagged-after-load')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout)['mode'],'stream-from-controller')
        self.assertIn('warning: a copy from this machine can arrive without the pinned name, on a node whose Docker '
                      'uses the containerd image store; staging then ends with the content there and the name '
                      f'missing, and ./pulsar image stage {spec_id} --placement-nodes rank-0,rank-1,rank-2 --pull '
                      '--yes adds the name: it contacts the registry and reuses the content already there',
                      ' '.join(result.stderr.split()))
        result=self.run_tool('sync-image.sh',[spec_id,*selection,'--pull','--plan'],'untagged-after-load')
        self.assertNotIn('warning',result.stderr)
        # The copy brings the content; Docker keeps no name; staging says so and exits 1.
        result=self.run_tool('sync-image.sh',[spec_id,*selection,'--yes'],'untagged-after-load')
        self.assertEqual(result.returncode,1)
        self.assertEqual(' '.join(result.stderr.split()),
                         'error: the image content arrived on rank-1 (rank 1), but Docker there did not record the '
                         'pinned name, so the pinned image is not established yet. Next: ./pulsar image stage '
                         f'{spec_id} --placement-nodes rank-0,rank-1,rank-2 --pull --yes, which contacts the registry '
                         'to add the pinned name and reuses the content already there')
        self.assertNotIn('pull',(self.root/'mutations').read_text())
        # Following it pulls on that node only, and the check passes.
        (self.root/'mutations').unlink()
        result=self.run_tool('sync-image.sh',[spec_id,*selection,'--pull','--yes'],'untagged-after-load')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual((self.root/'mutations').read_text(),'pull 1\n')

    def test_staging_recommends_a_verified_full_local_tag(self):
        tag = self.spec['source']['image_repository'] + ':staging-test'
        image_path = self.root/'image.json'
        image = json.loads(image_path.read_text())
        image['RepoTags'] = ['other/image:no', self.spec['source']['image_repository'] + ':removed-tag', tag]
        image_path.write_text(json.dumps(image))
        for mode, flags in [('untagged-after-load', ['--yes']), ('untagged-after-load', ['--plan']),
                            ('ok', ['--export-tag', 'staging-test', '--plan'])]:
            with self.subTest(flags=flags):
                result = self.run_tool('sync-image.sh', [self.spec['spec_id'], *flags], mode)
                self.assertIn('--export-tag ' + tag, ' '.join(result.stderr.split()))
                self.assertNotIn('--pull --yes', result.stderr)
                if 'staging-test' in flags:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('repository:tag', result.stderr)
        gated = self.run_tool('sync-image.sh', [self.spec['spec_id'], '--pull-if-stream-incomplete'], 'other-name')
        command = ' '.join(gated.stderr.split()).split('Next: ')[1].split(', then')[0]
        self.assertNotIn('--pull-if-stream-incomplete', command)
        next_plan = self.run_tool('sync-image.sh', shlex.split(command)[3:], 'other-name')
        self.assertEqual(next_plan.returncode, 0, next_plan.stderr)
        self.assertEqual(json.loads(next_plan.stdout)['export_reference'], tag)
        help_result = self.run_tool('sync-image.sh', ['--help'])
        self.assertIn('repository:tag', help_result.stdout)
        help_result = subprocess.run([str(ROOT/'pulsar'), 'image', 'stage', '--help'],
                                     env=self.env, text=True, capture_output=True)
        self.assertIn('repository:tag', help_result.stdout)

    def test_start_pull_permission_pulls_the_digest_a_stream_lost(self):
        result=self.run_tool('sync-image.sh',[self.spec['spec_id'],'--yes','--pull-if-stream-incomplete'],'missing-ref-after-load')
        self.assertEqual(result.returncode,0,result.stderr)
        mutations=(self.root/'mutations').read_text().splitlines()
        # save and load run concurrently in one pipeline; the exact-digest pull follows them.
        self.assertEqual((sorted(mutations[:2]),mutations[2:]),(['load 1','save 0'],['pull 1']))

    def test_named_export_preview_and_exact_reference_readback(self):
        tag=self.spec['source']['image_repository']+':staging-test'
        flags=[self.spec['spec_id'],'--export-tag',tag,'--json']
        result=self.run_tool('sync-image.sh',[*flags,'--plan'],'named-success')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout)['export_reference'],tag)
        self.assertFalse((self.root/'mutations').exists())
        result=subprocess.run([str(ROOT/'pulsar'),'image','stage',*flags,'--yes'],
            env={**self.env,'DIAG_MODE':'named-success'},cwd=ROOT,text=True,capture_output=True)
        self.assertEqual(result.returncode,0,result.stderr)
        value=json.loads(result.stdout)
        self.assertTrue(value['ok'])
        self.assertEqual(value['result']['state'],'ok')
        self.assertEqual(len(value['result']['ranks']),3)
        mutations=(self.root/'mutations').read_text().splitlines()
        self.assertCountEqual(mutations,['save 0','load 1','save 0','load 2'])
        self.assertEqual([item for item in mutations if item.startswith('load')],['load 1','load 2'])
        self.assertEqual((self.root/'saved-references').read_text().splitlines(), [tag, tag])

    def test_named_export_stages_only_two_selected_ranks_of_three_members(self):
        self.spec, self.path, *_ = fixture(self.root, 2)
        tag = self.spec['source']['image_repository']+':staging-test'
        before = (self.root/'env.sh').read_bytes()
        result = subprocess.run([str(ROOT/'pulsar'), 'image', 'stage', self.spec['spec_id'],
            '--spec-file', str(self.path), '--export-tag', tag, '--yes', '--json'],
            env={**self.env, 'DIAG_MODE': 'named-success'}, cwd=ROOT, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        value = json.loads(result.stdout)['result']
        self.assertEqual([row['topology_index'] for row in value['ranks']], [0, 1])
        self.assertEqual(value['image'], self.spec['source']['image_repository']+'@'+self.spec['recipe']['image_digest'])
        self.assertCountEqual((self.root/'mutations').read_text().splitlines(), ['save 0', 'load 1'])
        self.assertEqual((self.root/'env.sh').read_bytes(), before)

    def test_public_image_staging_and_memory_checks_use_ordered_remote_pair(self):
        self.spec, self.path, *_ = fixture(self.root, 2)
        tag = self.spec['source']['image_repository']+':staging-test'
        selected = 'node-2,node-1'
        result = subprocess.run([str(ROOT/'pulsar'), 'image', 'stage', self.spec['spec_id'],
            '--export-tag', tag, '--placement-nodes', selected, '--yes', '--json'],
            env={**self.env, 'DIAG_MODE': 'named-success'}, cwd=ROOT, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([row['topology_index'] for row in json.loads(result.stdout)['result']['ranks']], [2, 1])
        self.assertEqual([row for row in (self.root/'mutations').read_text().splitlines() if row.startswith('load')], ['load 2', 'load 1'])
        # Only the desktop/controller memory double is low; the selected pair is healthy.
        checked = self.run_tool('check-memory.sh', [self.spec['spec_id'], '--placement-nodes', selected, '--cold-start', '--json'], 'memory-low')
        self.assertEqual(checked.returncode, 0, checked.stderr+checked.stdout)
        self.assertEqual([row['available_gib'] for row in json.loads(checked.stdout)['rank_available_gib']], [120.0, 120.0])

    def test_ordinary_start_takes_a_pair_off_the_default_order_of_a_full_mesh(self):
        # This scenario was refused, first because ordinary start could not
        # launch a remote first node, then because Start named nodes only on a
        # ring.
        self.spec, self.path, *_ = fixture(self.root, 2)
        topology = self.root/'mesh-topology.json'
        topology.write_text(json.dumps({'validation': {'class': 'roce-full-mesh'}, 'links': [
            {'ranks': [a, b]} for a, b in ((0, 1), (0, 2), (1, 2))], 'nodes': [
            {'rank': rank, 'node_id': f'node-{rank}', 'hostname': f'rank-{rank}'} for rank in range(3)]}))
        result = self.run_tool('up.sh', [self.spec['spec_id'], '--placement-nodes', 'node-2,node-1', '--yes'],
                               extra={'CLUSTER_TOPOLOGY_FILE': str(topology)})
        # Inverted on purpose: Start now runs a recipe on the nodes it names when they are cabled as it
        # needs, so it goes on to its checks on node-2 and node-1. This harness's Docker double cannot
        # list containers, so Start stops there; the same placement starts end to end in
        # tests/test_start_any_named_nodes.py (FullMeshOfThree).
        self.assertNotIn('start does not run this recipe', result.stderr)
        self.assertIn('PASS image Pinned arm64 image verified on all 2 serving ranks.', ' '.join(result.stdout.split()))
        self.assertIn('BLOCKED docker_unavailable: rank-2:', result.stdout)
        self.assertIn('BLOCKED docker_unavailable: rank-1:', result.stdout)
        self.assertNotIn('rank-0', result.stdout)
        self.assertFalse((self.root/'mutations').exists())

    def test_named_export_refuses_missing_peer_reference_without_pulling(self):
        tag = self.spec['source']['image_repository']+':staging-test'
        result = subprocess.run([str(ROOT/'pulsar'), 'image', 'stage', self.spec['spec_id'],
            '--export-tag', tag, '--yes', '--json'],
            env={**self.env, 'DIAG_MODE': 'export-ref-missing'}, cwd=ROOT, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(json.loads(result.stdout)['ok'])
        self.assertIn('rank-1 (rank 1): docker-error', result.stdout + result.stderr)
        self.assertIn('--pull --yes', result.stdout + result.stderr)
        self.assertNotIn('pull', (self.root/'mutations').read_text())

    def test_guarded_dry_plan_admits_the_remote_head_and_checks_its_ports(self):
        from tests.test_serving_guard import guarded_fixture
        from scripts.container_runtime import validate_plan
        spec, _, prepared, _, _, _ = guarded_fixture(nodes=2)
        self.spec = spec; self.path.write_text(json.dumps(spec))
        for slot, physical in enumerate((2, 1)):
            prepared['ranks'][slot]['node_id'] = f'node-{physical}'
        (self.root/'prepared.json').write_text(json.dumps(prepared))
        with (self.root/'env.sh').open('a') as stream:
            stream.write('''
container_ownership_inspect_remote() { return 3; }
container_ownership_inspect_local() { return 3; }
library_hot_info_for_profile() { cat "$DIAG_ROOT/prepared.json"; }
port_free() { printf '%s %s\n' "$1" "${2:-local}" >>"$DIAG_ROOT/checked-ports"; return 0; }
''')
        plan_file = self.root/'dry-plan.json'
        result = subprocess.run([str(ROOT/'pulsar'), 'start', spec['spec_id'], '--spec-file', str(self.path),
            '--placement-nodes', 'node-2,node-1', '--dry-run'],
            env={**self.env, 'PULSAR_LAUNCH_PLAN_OUT':str(plan_file), 'PULSAR_MODEL_LIBRARY_DIR':str(self.root/'library')},
            cwd=ROOT, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr+result.stdout)
        plan = validate_plan(json.loads(plan_file.read_text()))
        self.assertEqual([row['node_id'] for row in plan['ranks']], ['node-2','node-1'])
        self.assertEqual(plan['home_node_id'], 'node-0')
        self.assertEqual(plan['topology_id'], 'c'*64)
        self.assertEqual(plan['lifecycle_action'], 'dry-run')
        self.assertTrue(all(line.endswith('alias-2') for line in (self.root/'checked-ports').read_text().splitlines()))
        self.assertFalse((self.root/'mutations').exists())

    def test_image_id_or_another_repository_does_not_establish_pinned_reference(self):
        for mode in ('legacy-image-id-only', 'wrong-repository'):
            with self.subTest(mode=mode):
                result = subprocess.run([str(ROOT/'pulsar'), 'image', 'check', self.spec['spec_id'], '--json'],
                    env={**self.env, 'DIAG_MODE': mode}, cwd=ROOT, text=True, capture_output=True)
                report = json.loads(result.stdout)['result']
                self.assertNotEqual(report['state'], 'ok')
                self.assertFalse(any(rank['ok'] for rank in report['ranks']))
                self.assertFalse((self.root/'mutations').exists())

    # TUI-81: the pinned content under another name is named, and still fails until the pinned name exists.
    def test_pinned_content_under_another_name_is_named_and_still_fails(self):
        spec_id=self.spec['spec_id']
        result=subprocess.run([str(ROOT/'pulsar'),'image','check',spec_id,'--json'],
                              env={**self.env,'DIAG_MODE':'other-name'},cwd=ROOT,text=True,capture_output=True)
        self.assertEqual(result.returncode,0,result.stderr)
        report=json.loads(result.stdout)['result']
        self.assertEqual(report['state'],'missing-on-rank')
        self.assertEqual([rank['state'] for rank in report['ranks']],['ok','other-name','ok'])
        self.assertEqual((report['ranks'][1]['ok'],report['ranks'][1]['present_as']),(False,'pulsar-local/model:latest'))
        self.assertNotIn('present_as',report['ranks'][0])
        result=self.run_tool('check-image.sh',[spec_id],'other-name')
        self.assertEqual(result.returncode,1,result.stderr)
        *problem,last=result.stdout.splitlines()
        self.assertEqual(' '.join(' '.join(problem).split()),
                         'FAIL image the pinned content is present on rank-1 (rank 1) as pulsar-local/model:latest, '
                         'but the pinned name is not recorded; staging with --pull adds the pinned name, and the '
                         'content is already here')
        self.assertEqual(last.strip(),f'Next: ./pulsar image stage {spec_id} --pull --plan')
        self.assertFalse((self.root/'mutations').exists())
        # Staging without --pull suggests it; with --pull it pulls on that node only, and the check passes.
        result=self.run_tool('sync-image.sh',[spec_id],'other-name')
        self.assertIn('rank-1 (rank 1) holds the pinned content only under another name; nothing was staged. A '
                      'pull adds the pinned name and reuses the content already there. Next: ./pulsar image stage '
                      f'{spec_id} --pull --plan',' '.join(result.stderr.split()))
        self.assertNotIn('missing on',result.stderr)
        # On this node too: a pull, not "this node lacks it".
        result=self.run_tool('sync-image.sh',[spec_id],'other-name-controller')
        self.assertIn('rank-0 (rank 0) holds the pinned content only under another name; nothing was staged. A '
                      f'pull adds the pinned name',' '.join(result.stderr.split()))
        self.assertIn(f'Next: ./pulsar image stage {spec_id} --pull --plan',' '.join(result.stderr.split()))
        self.assertNotIn('lacks it too',result.stderr)
        self.assertFalse((self.root/'mutations').exists())
        result=self.run_tool('sync-image.sh',[spec_id,'--pull','--yes'],'other-name')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual((self.root/'mutations').read_text(),'pull 1\n')

    def test_start_staging_copies_nothing_to_a_node_that_holds_the_content(self):
        # start --pull-image stages with --pull-if-stream-incomplete when this
        # machine holds the image: a node with the content under another name
        # gets only the pull that adds the pinned name, not a second copy.
        result=self.run_tool('sync-image.sh',[self.spec['spec_id'],'--yes','--pull-if-stream-incomplete'],'other-name')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual((self.root/'mutations').read_text(),'pull 1\n')

    def test_image_check_json_returns_its_report_whatever_it_found(self):
        spec_id=self.spec['spec_id']
        for mode,state,ranks in (('missing-pull','missing-on-rank',['ok','missing','ok']),
                                 ('lost-and-missing','rank-unreachable',['ok','unreachable','missing'])):
            with self.subTest(mode=mode):
                result=subprocess.run([str(ROOT/'pulsar'),'image','check',spec_id,'--json'],
                                      env={**self.env,'DIAG_MODE':mode},cwd=ROOT,text=True,capture_output=True)
                # The check ran: its report is the result, and nothing is copied to stderr.
                self.assertEqual((result.returncode,result.stderr),(0,''))
                report=json.loads(result.stdout)['result']
                self.assertEqual((report['state'],[rank['state'] for rank in report['ranks']]),(state,ranks))
                # People and shell chains keep the check convention: 1 when the condition failed.
                human=subprocess.run([str(ROOT/'pulsar'),'image','check',spec_id],
                                     env={**self.env,'DIAG_MODE':mode},cwd=ROOT,text=True,capture_output=True)
                self.assertEqual(human.returncode,1,human.stderr)
        # A check that could not run printed no report: 3 in both modes, check_incomplete under --json.
        result=subprocess.run([str(ROOT/'pulsar'),'image','check','f'*64,'--json'],
                              env=self.env,cwd=ROOT,text=True,capture_output=True)
        self.assertEqual((result.returncode,json.loads(result.stdout)['error']['code']),(3,'check_incomplete'))
        human=subprocess.run([str(ROOT/'pulsar'),'image','check','f'*64],env=self.env,cwd=ROOT,text=True,capture_output=True)
        self.assertEqual(human.returncode,3,human.stderr)

    def test_image_usage_mistakes_are_usage_errors(self):
        spec_id=self.spec['spec_id']
        for args in (['image','stage'],['image','stage','--plan'],['image','stage',spec_id,'--plan','--yes'],
                     ['image','stage',spec_id,'--node'],['image','stage',spec_id,'--bogus'],
                     ['image','check'],['image','check',spec_id,'--bogus']):
            with self.subTest(args=args):
                result=subprocess.run([str(ROOT/'pulsar'),*args,'--json'],env=self.env,cwd=ROOT,text=True,capture_output=True)
                self.assertEqual((result.returncode,json.loads(result.stdout)['error']['code']),(2,'usage_error'))
                human=subprocess.run([str(ROOT/'pulsar'),*args],env=self.env,cwd=ROOT,text=True,capture_output=True)
                self.assertEqual(human.returncode,2,human.stderr)
        self.assertFalse((self.root/'mutations').exists())

    def test_named_export_forbids_explicit_registry_fallback(self):
        tag = self.spec['source']['image_repository']+':staging-test'
        for flag in ('--pull', '--pull-if-stream-incomplete'):
            result = self.run_tool('sync-image.sh', [self.spec['spec_id'], '--export-tag', tag, flag, '--yes'])
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((self.root/'mutations').exists())

    def test_named_export_rejects_mismatch_collision_and_unknown_before_transfer(self):
        tag=self.spec['source']['image_repository']+':staging-test'
        for mode in ('export-tag-mismatch','export-tag-collision','export-tag-unobservable'):
            result=self.run_tool('sync-image.sh',[self.spec['spec_id'],'--export-tag',tag,'--yes'],mode)
            with self.subTest(mode=mode):
                self.assertNotEqual(result.returncode,0)
                self.assertFalse((self.root/'mutations').exists())
        for tag in ('another/repository:tag',tag.split(':')[0],tag+'@sha256:'+'a'*64):
            result=self.run_tool('sync-image.sh',[self.spec['spec_id'],'--export-tag',tag,'--yes'])
            self.assertNotEqual(result.returncode,0)
            self.assertFalse((self.root/'mutations').exists())

    def test_named_export_source_drift_stops_before_next_worker(self):
        tag=self.spec['source']['image_repository']+':staging-test'
        result=self.run_tool('sync-image.sh',[self.spec['spec_id'],'--export-tag',tag,'--yes'],'export-tag-drift')
        self.assertNotEqual(result.returncode,0)
        self.assertCountEqual((self.root/'mutations').read_text().splitlines(),['save 0','load 1'])

    def test_offline_stream_from_controller_to_a_remote_single_node(self):
        self.spec, self.path, *_ = fixture(self.root, 1)
        args = [self.spec['spec_id'], '--node', 'node-1', '--yes', '--json']
        for mode, expected in [('remote-offline', 0), ('remote-offline-unverified', 1),
                               ('remote-offline-lost-digest', 1), ('missing-ref-after-load', 1), ('remote-offline-unreachable', 1)]:
            with self.subTest(mode=mode):
                for name in ('mutations', 'loaded-1'):
                    (self.root/name).unlink(missing_ok=True)
                result = self.run_tool('sync-image.sh', args, mode)
                self.assertEqual(result.returncode, expected, result.stderr)
                if mode == 'remote-offline-unverified':
                    self.assertIn('controller', result.stderr)
                    self.assertFalse((self.root/'mutations').exists())
                else:
                    self.assertCountEqual((self.root/'mutations').read_text().splitlines(), ['save 0', 'load 1'])
                if expected == 0:
                    self.assertEqual(json.loads(result.stdout)['ranks'][0]['topology_index'], 1)
                if mode == 'missing-ref-after-load':
                    self.assertIn('missing after staging', result.stderr)
                if mode == 'remote-offline-lost-digest':
                    self.assertIn('could not verify the pinned image', result.stderr)
                if mode == 'remote-offline-unreachable':
                    self.assertIn('unreachable', result.stderr)
                    self.assertNotIn('destination store', result.stderr)

    def test_named_export_to_a_remote_single_node_names_the_rank_and_the_pull_retry(self):
        # The one-node messages after an offline copy are for a plain stream; a
        # named export still reports each failed rank and the explicit pull.
        self.spec, self.path, *_ = fixture(self.root, 1)
        tag = self.spec['source']['image_repository']+':staging-test'
        args = [self.spec['spec_id'], '--node', 'node-1', '--export-tag', tag, '--yes']
        retry = f"./pulsar image stage {self.spec['spec_id']} --node node-1 --pull --yes"
        for mode, state in [('export-ref-missing', 'docker-error'), ('missing-ref-after-load', 'missing'),
                            ('remote-offline-unreachable', 'unreachable')]:
            with self.subTest(mode=mode):
                for name in ('mutations', 'loaded-1', 'saved-references'):
                    (self.root/name).unlink(missing_ok=True)
                result = self.run_tool('sync-image.sh', args, mode)
                self.assertEqual(result.returncode, 1, result.stderr)
                # One serving rank, 0, on the node whose hostname is rank-1.
                self.assertIn(f'rank-1 (rank 0): {state}\n', result.stderr)
                self.assertIn('named export could not verify the pinned image. No pull was attempted.', result.stderr)
                self.assertIn(retry, result.stderr)
                self.assertNotIn('after staging', result.stderr)
                self.assertCountEqual((self.root/'mutations').read_text().splitlines(), ['save 0', 'load 1'])
                self.assertEqual((self.root/'saved-references').read_text().splitlines(), [tag])

    def test_public_image_check_help_and_already_present_json(self):
        for args in (['image','check',self.spec['spec_id'],'--json'],
                     ['image','stage',self.spec['spec_id'],'--plan','--json'],
                     ['image','stage',self.spec['spec_id'],'--yes','--json']):
            result=subprocess.run([str(ROOT/'pulsar'),*args],env=self.env,cwd=ROOT,text=True,capture_output=True)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual(json.loads(result.stdout)['result']['state'],'ok')
        for action in ('check','stage'):
            result=subprocess.run([str(ROOT/'pulsar'),'image',action,'--help'],env=self.env,cwd=ROOT,text=True,capture_output=True)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertIn('Usage:',result.stdout)
        self.assertFalse((self.root/'mutations').exists())

    def raw_inventory(self):
        names=['head','worker','rank-2']
        nodes={name:dict(node_id=f'node-{i}',confirmed=True,probe_status='ok',mem_available_gib=120,mem_total_gib=128,mem_status='ok',topology_index=i) for i,name in enumerate(names)}
        containers=[]
        for i,c in enumerate(self.containers):
            containers.append(dict(node=names[i],id=c['Id'],name='vllm-cluster-'+self.spec['spec_id'],image=c['Config']['Image'],labels=c['Config']['Labels'],cmd=c['Config']['Cmd'],running=True,status='running',pids=[]))
        return dict(profiles={},containers=containers,nodes=nodes,topology_id=self.plan['topology_id'],worker_status='ok',gpu_processes=[])

    def inventory(self,raw):
        path=self.root/'inventory-raw.json';path.write_text(json.dumps(raw))
        return self.run_tool('inventory.sh',['--from-fixture',str(path),'--json'])

    def test_per_node_container_list_preserves_service_actions_and_gpu_ownership(self):
        raw = self.raw_inventory()
        row = dict(id='b' * 64, name='builder', image='build-image', status='exited')
        raw['other_containers'] = [dict(row, node='head')]
        original = json.loads(self.inventory(dict(raw, other_containers=[])).stdout)
        result = json.loads(self.inventory(raw).stdout)
        self.assertEqual(result['services'], original['services'])
        self.assertEqual(result['unmanaged_gpu_processes'], original['unmanaged_gpu_processes'])
        managed, other = sorted(result['nodes']['head']['containers'], key=lambda item: item['service'], reverse=True)
        self.assertTrue(managed['managed'])
        self.assertEqual(other, dict(row, managed=False, service=False))
        flags = ['--from-fixture', str(self.root/'inventory-raw.json')]
        brief = self.run_tool('inventory.sh', flags).stdout
        self.assertIn('1 outside the service inventory', ' '.join(brief.split()))
        self.assertNotIn('builder', brief)
        details = self.run_tool('inventory.sh', [*flags, '--verbose']).stdout
        self.assertIn('builder', details)
        self.assertIn('b' * 12, details)
        self.assertNotIn('b' * 13, details)
        raw['nodes']['head']['probe_status'] = 'docker-error'
        partial = json.loads(self.inventory(raw).stdout)
        self.assertIsNone(partial['nodes']['head']['containers'])

    def test_uncatalogued_candidate_is_owned_without_claiming_recipe_verification(self):
        result=self.inventory(self.raw_inventory());self.assertEqual(result.returncode,0,result.stderr)
        service=json.loads(result.stdout)['services'][0]
        self.assertTrue(service['safe_to_stop']);self.assertTrue(service['complete'])
        self.assertFalse(service['recipe_verified'])
        self.assertNotIn('model_seal_id',service)
        # Each rank reports the port its container runs with, apart from today's configuration.
        self.assertEqual({rank['observed_api_port'] for rank in service['ranks']},{8000})

    def test_inventory_saves_its_observation_without_changing_its_output(self):
        # A fixture run saves only where the override points, never into the checkout.
        checkout=ROOT/'.pulsar'/'service-inventory.json'
        def state():
            return (checkout.stat().st_mtime_ns,checkout.stat().st_size) if checkout.exists() else None
        before=state()
        self.env.pop('PULSAR_SERVICE_INVENTORY_FILE',None)
        plain=self.inventory(self.raw_inventory());self.assertEqual(plain.returncode,0,plain.stderr)
        self.assertEqual(state(),before)
        saved=self.root/'saved'/'service-inventory.json'
        self.env['PULSAR_SERVICE_INVENTORY_FILE']=str(saved)
        result=self.inventory(self.raw_inventory());self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(result.stderr,'')
        self.assertEqual(json.loads(saved.read_text()),json.loads(result.stdout))
        # Only the generation time can differ between the two runs.
        first,second=json.loads(plain.stdout),json.loads(result.stdout)
        first.pop('generated_at');second.pop('generated_at')
        self.assertEqual(first,second)
        self.assertEqual(state(),before)

    def test_inventory_wrong_physical_identity_and_unknown_rank(self):
        for mode in ('wrong-node','unknown-node'):
            raw=self.raw_inventory()
            if mode=='wrong-node':raw['containers'][1]['labels']['io.pulsar.gb10.node-id']='node-0'
            else:raw['nodes']['worker']['probe_status']='unreachable'
            result=self.inventory(raw);self.assertEqual(result.returncode,0,result.stderr)
            service=json.loads(result.stdout)['services'][0]
            self.assertFalse(service['safe_to_stop']);self.assertFalse(service['complete'])

    def test_status_and_inventory_report_unknown_gpu_ownership(self):
        raw = self.raw_inventory()
        raw['containers'][0]['host_pids'] = None
        raw['gpu_processes'] = [dict(node='head', pid=41, process_name='worker', used_memory_mib=20)]
        inventory = self.inventory(raw)
        self.assertEqual(inventory.returncode, 0, inventory.stderr)
        report = self.run_tool('inventory.sh', ['--from-fixture', str(self.root/'inventory-raw.json')])
        self.assertEqual(report.returncode, 0, report.stderr)
        self.assertIn('GPU OWNERSHIP UNKNOWN', report.stdout)
        self.assertIn('PID 41', report.stdout)
        path = self.root / 'inventory.json'
        path.write_text(inventory.stdout)
        api = self.root / 'api.json'
        api.write_text('{"data":[]}')
        env = {'QUICK_STATUS_INVENTORY_JSON': str(path), 'QUICK_STATUS_API_JSON': str(api)}
        for flags in (['--json'], []):
            result = self.run_tool('quick-status.sh', flags, extra=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            if flags:
                status = json.loads(result.stdout)
                self.assertEqual(status['unknown_gpu_process_count'], 1)
                self.assertEqual(status['unmanaged_gpu']['count'], 0)
            else:
                self.assertIn('GPU ownership unknown for 1', ' '.join(result.stdout.split()))
                self.assertNotIn('no unmanaged GPU', result.stdout)

    def test_quick_status_does_not_call_stopped_containers_nonblocking(self):
        raw=self.raw_inventory()
        for c in raw['containers']:c['running']=False;c['status']='exited'
        inv=self.inventory(raw);self.assertEqual(inv.returncode,0,inv.stderr)
        path=self.root/'inventory.json';path.write_text(inv.stdout)
        api=self.root/'api.json';api.write_text('{"data":[]}')
        result=self.run_tool('quick-status.sh',['--json'],extra={'QUICK_STATUS_INVENTORY_JSON':str(path),'QUICK_STATUS_API_JSON':str(api)})
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertFalse(json.loads(result.stdout)['stale_managed']['nonblocking'])
        self.assertFalse((self.root/'mutations').exists())

    # Phase 1.1: every node's operator prerequisites, with the hf double.
    def doctor_rows(self, extra=None, mode='ok'):
        result=self.run_tool('doctor.sh',['--json'],mode,extra)
        self.assert_no_secret(result)
        return result,{c['id']:c for c in json.loads(result.stdout)['checks']}

    def assert_no_secret(self,result):
        for text in (result.stdout,result.stderr):
            self.assertNotIn(hf_double.TOKEN,text);self.assertNotIn(hf_double.ACCOUNT,text)
        for rank in range(3):
            # The fake hf is only read for its interpreter, never run.
            self.assertFalse(any(call.startswith('executed') for call in hf_double.calls(self.root/f'hf-{rank}')))

    def test_doctor_checks_prerequisites_on_this_node_and_every_other_node(self):
        result,rows=self.doctor_rows()
        self.assertEqual(result.returncode,0,result.stderr)
        for prefix in ('','rank_1_','rank_2_'):
            for check in ('python','flock','rsync','hf_cli','hf_login'):
                with self.subTest(check=prefix+check):
                    self.assertEqual(rows[prefix+check]['level'],'ok',rows[prefix+check])
        self.assertEqual(rows['hf_cli']['message'],'hf CLI 9.9.0-fixture')
        self.assertEqual(rows['rank_2_hf_login']['message'],'rank-2: hf logged in to the Hub')
        # One whoami per node, with that node's own login.
        for rank in range(3):
            self.assertEqual(hf_double.calls(self.root/f'hf-{rank}'),['"get_token"','"whoami"'])
        human=self.run_tool('doctor.sh');self.assert_no_secret(human)
        section=human.stdout.split('\nrank-1\n')[1].split('\n\n')[0]
        self.assertIn('  ok    hf logged in to the Hub',section)
        self.assertTrue(all(len(line)<=48 for line in human.stdout.splitlines()),human.stdout)

    def test_each_hf_login_outcome_is_a_warning_worded_by_what_it_affects(self):
        # hf matters only on a node that receives a download; none blocks.
        for mode,words in (('missing','hf is not logged in to the Hub on this node; public models download without '
                                      'a login. To add one, run hf auth login on this node'),
                           ('rejected','the Hub rejected the hf login saved on this node; downloads to this node may '
                                       'fail until you run hf auth login there again'),
                           ('unreachable','hf login not checked: the Hub could not be reached from this node'),
                           ('server-error','hf login not checked: the Hub could not be reached from this node')):
            with self.subTest(mode=mode):
                result,rows=self.doctor_rows({'DIAG_HF_MODE_1':mode})
                self.assertEqual(rows['rank_1_hf_login']['level'],'warn')
                self.assertEqual(rows['rank_1_hf_login']['message'],'rank-1: '+words)
                self.assertEqual(rows['hf_login']['level'],'ok')
                self.assertEqual(result.returncode,0,result.stdout)
                self.assertEqual(json.loads(result.stdout)['result'],'pass_with_warnings')
        # The local login is classified the same way, in this node's section,
        # and the verdict counts it as a warning, never as blocking serving.
        human=self.run_tool('doctor.sh',extra={'DIAG_HF_MODE_0':'rejected'})
        self.assert_no_secret(human)
        self.assertEqual(human.returncode,0,human.stdout)
        local=human.stdout.split('\n\n')[0]
        self.assertIn('warn  the Hub rejected the hf login',local)
        self.assertIn('READY — host checks passed',' '.join(human.stdout.split()))
        self.assertNotIn('NOT READY',human.stdout)

    def test_hf_cli_missing_unusable_or_too_old_is_a_warning_that_names_its_fix(self):
        (self.root/'hf-2/bin/hf').unlink()
        result,rows=self.doctor_rows({'DIAG_HF_MODE_1':'broken','DIAG_HF_MODE_0':'too-old'})
        self.assertEqual(result.returncode,0,result.stdout)
        self.assertEqual(json.loads(result.stdout)['result'],'pass_with_warnings')
        affects='so models cannot be downloaded to this node; it can still serve. To download here, '
        self.assertEqual(rows['rank_2_hf_cli']['level'],'warn')
        self.assertIn('hf CLI not found, '+affects+'install the Hugging Face hf CLI on this node',
                      rows['rank_2_hf_cli']['message'])
        self.assertIn('(docs/OPERATIONS.md#installation-prerequisites)',rows['rank_2_hf_cli']['message'])
        # Without hf the login cannot be checked: not observed, never failed.
        self.assertEqual(rows['rank_2_hf_login']['level'],'warn')
        self.assertEqual(rows['rank_2_hf_login']['message'],'rank-2: hf login not checked because the hf CLI is not usable')
        self.assertEqual(rows['rank_1_hf_cli']['level'],'warn')
        self.assertIn('its Python cannot load the Hugging Face library, '+affects+'install the hf CLI again',
                      rows['rank_1_hf_cli']['message'])
        self.assertEqual(rows['hf_cli']['level'],'warn')
        self.assertIn('hf CLI 9.9.0-fixture lacks what Download uses, '+affects+'install a newer hf CLI',
                      rows['hf_cli']['message'])
        self.assertEqual(hf_double.calls(self.root/'hf-2'),[])
        human=self.run_tool('doctor.sh',extra={'DIAG_HF_MODE_1':'broken'})
        self.assertNotIn('before serving',human.stdout)
        self.assertTrue(all(len(line)<=48 for line in human.stdout.splitlines()),human.stdout)
        # Only the older huggingface-cli: named, with the same fix.
        (self.root/'hf-2/bin/huggingface-cli').write_text('#!/bin/sh\n');(self.root/'hf-2/bin/huggingface-cli').chmod(0o755)
        _,rows=self.doctor_rows()
        self.assertIn('hf CLI not found, only the older huggingface-cli, '+affects+'install the current hf CLI',
                      rows['rank_2_hf_cli']['message'])

    def test_hf_is_found_where_download_finds_it(self):
        # Not on PATH: the $HOME/.hf-cli installation Download falls back to.
        hf=self.root/'hf-1/bin/hf';fallback=self.root/'hf-1/node-home/.hf-cli/venv/bin/hf'
        fallback.parent.mkdir(parents=True);hf.rename(fallback)
        _,rows=self.doctor_rows()
        self.assertEqual(rows['rank_1_hf_cli']['level'],'ok');self.assertEqual(rows['rank_1_hf_login']['level'],'ok')
        # A first line naming no Python is not guessed at.
        fallback.write_text('#!/bin/sh\necho executed\n')
        _,rows=self.doctor_rows()
        self.assertEqual(rows['rank_1_hf_cli']['level'],'warn')
        self.assertIn('its Python cannot load',rows['rank_1_hf_cli']['message'])

    def test_python_flock_and_rsync_are_checked_on_every_node(self):
        for tool in ('flock','rsync'):(self.root/f'hf-1/bin/{tool}').unlink()
        old=json.dumps({'kind':'pulsar-node-prerequisites','prerequisites':{
            'python':{'version':'3.10.12','ok':False},'flock':True,'rsync':True,
            'hf':{'state':'ok','version':'1.0.0','login':'accepted','legacy_cli':False}}})
        result,rows=self.doctor_rows({'DIAG_PREREQ_JSON_2':old})
        self.assertEqual(result.returncode,1)
        self.assertIn('flock not found; install util-linux on this node',rows['rank_1_flock']['message'])
        self.assertIn('rsync not found; install rsync on this node',rows['rank_1_rsync']['message'])
        self.assertIn('Python 3.10.12 is older than 3.11; install Python 3.11 or newer',rows['rank_2_python']['message'])
        self.assertEqual(rows['python']['message'],'Python '+'.'.join(map(str,sys.version_info[:3])))
        for message in (rows[key]['message'] for key in ('rank_1_flock','rank_1_rsync','rank_2_python')):
            self.assertRegex(message,r'; (run|install|fix|free|inspect|start|this (host|node))')

    def test_a_node_that_does_not_answer_the_prerequisite_check_is_not_observed(self):
        result,rows=self.doctor_rows(mode='remote-prerequisites-fail')
        self.assertEqual(result.returncode,0,result.stdout)
        for rank in (1,2):
            self.assertEqual(rows[f'rank_{rank}_prerequisites']['level'],'warn')
            self.assertIn('prerequisites not checked',rows[f'rank_{rank}_prerequisites']['message'])
            self.assertNotIn(f'rank_{rank}_hf_cli',rows)
        self.assertEqual(rows['hf_cli']['level'],'ok')

    def test_settings_exported_by_the_shell_do_not_reach_the_scripts(self):
        outside={'PULSAR_SERVICE_INVENTORY_FILE':str(self.root/'outside-inventory.json'),
                 'PULSAR_MODEL_LIBRARY_LOCK_FILE':str(self.root/'outside.lock'),
                 'CLUSTER_TOPOLOGY_FILE':str(self.root/'outside-topology.json')}
        with unittest.mock.patch.dict(os.environ,outside):
            self.setUp()
        for key,value in outside.items():
            self.assertNotEqual(self.env.get(key),value,key)
        result=self.run_tool('doctor.sh',['--json'])
        self.assertEqual(result.returncode,0,result.stderr)
        for value in outside.values():
            self.assertFalse(Path(value).exists(),value)

    def test_hub_request_has_a_short_timeout_and_never_prints_the_login(self):
        import importlib.util
        spec=importlib.util.spec_from_file_location('probe_node_under_test',ROOT/'scripts/probe-node.py')
        probe=importlib.util.module_from_spec(spec);spec.loader.exec_module(probe)
        for mode,login in (('timeout','not-reached'),('accepted','accepted')):
            with self.subTest(mode=mode):
                env=hf_double.install(self.root/f'direct-{mode}',mode)
                saved=dict(os.environ)
                try:
                    os.environ.clear();os.environ.update(env)
                    import time;started=time.monotonic()
                    fact=probe.hf_prerequisite(timeout=1)
                    self.assertLess(time.monotonic()-started,15)
                finally:
                    os.environ.clear();os.environ.update(saved)
                self.assertEqual(fact['login'],login)
                self.assertNotIn(hf_double.TOKEN,json.dumps(fact));self.assertNotIn(hf_double.ACCOUNT,json.dumps(fact))

    def test_prerequisites_never_decide_membership(self):
        # The platform probe, run where no platform tool exists (PATH holds only
        # the hf double), answers the same with or without hf, and never lists it.
        answers=[]
        for tools in (('hf','flock','rsync'),()):
            env=hf_double.probe_environment(self.root/f'membership-{len(tools)}',tools=tools)
            result=subprocess.run([sys.executable,str(ROOT/'scripts/probe-node.py'),'--local'],env=env,
                                  text=True,capture_output=True,timeout=60)
            self.assertEqual(result.returncode,0,result.stderr)
            answer=json.loads(result.stdout)
            self.assertNotIn('prerequisites',answer)
            answers.append((answer['qualified'],answer['reject_reasons']))
        self.assertEqual(answers[0],answers[1])
        self.assertFalse(any('hf' in reason or 'rsync' in reason or 'flock' in reason for reason in answers[0][1]))
        # The prerequisite answer carries no membership facts.
        env=hf_double.probe_environment(self.root/'membership-only')
        answer=json.loads(subprocess.run([sys.executable,str(ROOT/'scripts/probe-node.py'),'--local','--prerequisites-only'],
                                         env=env,text=True,capture_output=True,timeout=60).stdout)
        self.assertEqual(answer['kind'],'pulsar-node-prerequisites')
        for field in ('qualified','reject_reasons','node_id','rdma','control'):self.assertNotIn(field,answer)


if __name__=='__main__':unittest.main()
