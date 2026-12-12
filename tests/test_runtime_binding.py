"""Synthetic runtime contract and all-rank observation integration tests."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from tests.support.launcher_session import launcher_session
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from release_spec import pretty_json_bytes


def fixture(root,nodes=2,speculative=False):
    # Shared current-contract fixture. Legacy profile/commit-label unit checks
    # are replaced by test_serving_spec and test_container_runtime.
    from tests.test_container_runtime import fixture as current_fixture
    from scripts.service_state import save
    from model_library.state import Store
    spec,facts,doc,plan,containers,images=current_fixture(nodes,speculative=speculative)
    path=root/'spec.json';path.write_bytes(pretty_json_bytes(spec))
    save(Store(root/'library'),plan)
    return spec,path,doc,facts,plan,containers,images


class ObservationShell(unittest.TestCase):
    def run_scenario(self,nodes,mode='ok',launcher=False,public=False,replacing=False,speculative=False,full=False,verification_jobs=None,node=None,topology_nodes=None,topology_ids=('node-0','node-1'),topology_hostnames=('rank-0','rank-1'),selection=None,head_ip=None,interrupt=None,signum=2):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);spec,path,prepared,facts,plan,containers,images=fixture(root,nodes,speculative=speculative)
            if selection is not None:
                from scripts import container_runtime
                from scripts.service_state import save
                from model_library.state import Store
                topology_nodes = 3
                topology_ids = ('node-0', 'node-1', 'node-2')
                topology_hostnames = ('rank-0', 'rank-1', 'rank-2')
                members = prepared['snapshots'].values() if spec['schema_version'] == 3 else [prepared]
                for slot, index in enumerate(selection):
                    facts['ranks'][slot].update(node_id=f'node-{index}', hostname=f'rank-{index}',
                        ssh_host=f'rank-{index}', control_ip=head_ip if slot==0 and head_ip else f'192.0.2.{index+1}')
                    for member in members:
                        row = member['ranks'][slot]
                        row['node_id'] = f'node-{index}'
                        row['hub_path'] = f'/var/tmp/selected-node-{index}'
                        row['path'] = row['hub_path']+'/snapshots/'+member['revision']
                plan = container_runtime.build_plan(spec, spec['spec_id'], facts, prepared)
                # The service runs on the selection, not on the fixture's default
                # nodes: a spec is recorded as one service.
                library = Store(root/'library')
                for row in library.records('services'):
                    library.remove('services', row['service_id'])
                save(library, plan)
                for slot in range(nodes):
                    expected = container_runtime.rank_spec(plan, slot)
                    ref = spec['source']['image_repository']+'@'+spec['recipe']['image_digest']
                    args = container_runtime.docker_argv(plan, slot, include_secrets=False)
                    containers[slot]['Config'].update(Labels=expected['labels'], Cmd=args[args.index(ref)+1:],
                        Env=images[slot]['Config']['Env']+[key+'='+value for key,value in container_runtime.environment(plan, slot).items()])
                    containers[slot]['Mounts'] = [{'Source':mount['source'], 'Destination':mount['target'], 'RW':False} for mount in expected['mounts']]
                (root/'physical-to-logical.json').write_text(json.dumps({str(index):slot for slot,index in enumerate(selection)}))
            for rank in range(nodes):
                (root/f'container-{rank}.json').write_text(json.dumps(containers[rank]));(root/f'image-{rank}.json').write_text(json.dumps(images[rank]))
            if mode=='missing-draft': del prepared['snapshots']['draft']
            (root/'prepared.json').write_text(json.dumps(prepared))
            (root/'overlay.json').write_text(json.dumps(dict(schema_version=1,kind='pulsar-deployment-overlay',defaults=dict(port=8000,served_name='example',cache_root=None,placement=None),specs={})))
            if mode=='changed-overlay':
                overlay=json.loads((root/'overlay.json').read_text())
                overlay['defaults'].update(port=9000,served_name='future-service',placement={'node_id':'node-1'})
                (root/'overlay.json').write_text(json.dumps(overlay))
            tool=root/'docker.py';tool.write_text('''#!/usr/bin/env python3
import json,os,pathlib,sys
root=pathlib.Path(os.environ['FIXTURE_ROOT']);rank=int(os.environ.get('FIXTURE_RANK','0'));mode=os.environ.get('FIXTURE_MODE','ok')
if (root/'physical-to-logical.json').exists():rank=json.loads((root/'physical-to-logical.json').read_text())[str(rank)]
if mode=='rank-loss' and rank==1:sys.exit(255)
kind='image' if sys.argv[1]=='image' else 'container'
doc=json.loads((root/f'{kind}-{rank}.json').read_text())
if kind=='container':
 counter=root/f'calls-{rank}';n=int(counter.read_text()) if counter.exists() else 0;counter.write_text(str(n+1))
 if mode=='restart' and n:doc['State']['StartedAt']='2026-09-05T00:01:00Z'
 if mode=='unowned':doc['Config']['Labels']['io.pulsar.gb10.managed']='false'
print(json.dumps(doc))
''');tool.chmod(0o755)
            # Fixture names rank roles; the shared double consumes rank indexes,
            # never hostname branches. Actual Bash observation loop is exercised.
            # A --node selector runs the real placement resolver over the fixture topology.
            placement_double='resolve_single_node_placement() { load_cluster_topology || return; SINGLE_NODE_INDEX=0; SINGLE_NODE_ID=node-0; SINGLE_NODE_HOSTNAME=rank-0; SINGLE_NODE_SSH_HOST=local; SINGLE_NODE_CONTROL_IP=192.0.2.1; SINGLE_NODE_REMOTE=0; SINGLE_NODE_TOPOLOGY_ID="$CLUSTER_TOPOLOGY_ID"; }'
            envfile=root/'env.sh';envfile.write_text(f'''
. '{ROOT}/scripts/lib.sh'
load_cluster_topology() {{
  [ "$FIXTURE_MODE" != no-topology ] || return 1
  CLUSTER_TOPOLOGY_COUNT={topology_nodes or nodes}; CLUSTER_TOPOLOGY_ID={'c'*64}; CLUSTER_TOPOLOGY_LOADED=1
  CLUSTER_NODE_IDS=({' '.join(topology_ids)})
  CLUSTER_NODE_HOSTNAMES=({' '.join(topology_hostnames)})
  CLUSTER_NODE_SSH_HOSTS=(local rank-1 rank-2)
  CLUSTER_NODE_CONTROL_IPS=(192.0.2.1 192.0.2.2 {head_ip or '192.0.2.3'})
  CLUSTER_NODE_CONTROL_IFS=(eth0 eth0 eth0)
  CLUSTER_PROFILE_HCAS=('mlx5_0,mlx5_1' 'mlx5_0,mlx5_1' 'mlx5_0,mlx5_1')
}}
require_profile_topology() {{ load_cluster_topology; }}
runtime_context_for_rank() {{ printf '{{"architecture":"fixture","kernel_release":"fixture","gpu_driver":null,"container_runtime_version":null}}\n'; }}
{'' if node or nodes>1 else placement_double}
library_hot_info_for_profile() {{ printf '%s\\n' "${{PULSAR_OBSERVE_FULL:-0}}" >>"$FIXTURE_ROOT/verification-modes"; printf '%s\\n' "${{PULSAR_OBSERVE_VERIFICATION_JOBS:-}}" >>"$FIXTURE_ROOT/verification-jobs"; [ "$FIXTURE_MODE" != corrupt-files ] || return 2; [ "$FIXTURE_MODE" != missing-files ] || return 1; cat "$FIXTURE_ROOT/prepared.json"; }}
ssh_node() {{ local rank="$1"; shift; FIXTURE_RANK="$rank" python3 "$FIXTURE_ROOT/docker.py" $([ "${{1#docker image}}" != "$1" ] && echo image || echo inspect); }}
''')
            env={**os.environ,'BASH_ENV':str(envfile),'FIXTURE_ROOT':str(root),'FIXTURE_MODE':mode,'PULSAR_DOCKER':str(tool),'PULSAR_MODEL_LIBRARY_DIR':str(root/'library'),'PULSAR_SPEC_FILE':str(path),'PULSAR_OVERLAY_PATH':str(root/'overlay.json'),'VLLM_IMAGE_MAINLINE':'example/image','VLLM_EXTRA_ARGS':'','EXTRA_ENV':''}
            if replacing:
                env['PULSAR_LAUNCH_RESULT_FILE']=str(root/'launch-result.json')
                with envfile.open('a') as stream:
                    stream.write('''
require_launch_image_check() { :; }
require_launch_memory_check() { :; }
container_ownership_inspect_local() { return 0; }
container_ownership_inspect_remote() { return 0; }
verify_replacement_plan() {
  python3 - "$PLAN_FILE" "$PULSAR_LAUNCH_RESULT_FILE" <<'PY'
import json,sys
plan,result=[json.load(open(path)) for path in sys.argv[1:]]
assert plan['lifecycle_action']==result['lifecycle_action']=='replace'
assert plan['service_id']==result['service_id']
print('replacement-plan-verified')
PY
  exit 78
}
remove_stack_owned_single_at_resolved_node() { verify_replacement_plan; }
remove_stack_owned_cluster() { verify_replacement_plan; }
''')
            if mode=='changed-overlay':
                with envfile.open('a') as stream:
                    stream.write('''
library_hot_info_for_profile() {
  # Check the overlay that the real verification subprocess would inherit.
  bash -c 'load_conf "$1"; spec_overlay_node_selector node-0 >/dev/null' _ "$1" || return
  cat "$FIXTURE_ROOT/prepared.json"
}
''')
            if interrupt:
                return self.interrupted_launch(root,envfile,env,spec,interrupt,signum)
            script=ROOT/('serve.sh' if nodes==1 else 'cluster/start-cluster.sh') if launcher else ROOT/'scripts/observe-serving.sh'
            flags=['--replace'] if replacing else ['--dry-run'] if launcher else ['--json']
            if launcher and nodes>1:flags += ['--skip-preflight']
            command=['bash',str(script),spec['spec_id'],*flags]
            if public: command=[str(ROOT/'pulsar'),'observe','--service-id',plan['service_id'],'--json']
            if full: command += ['--full']
            if verification_jobs is not None: command += ['--verification-jobs',str(verification_jobs)]
            if node: command += ['--node',node]
            result=subprocess.run(command,cwd=root if public else ROOT,env=env,text=True,capture_output=True)
            trace=root/'verification-modes'
            result.verification_modes=trace.read_text().splitlines() if trace.exists() else []
            trace=root/'verification-jobs'
            result.verification_jobs=trace.read_text().splitlines() if trace.exists() else []
            return result

    def test_fixture_cleanup_reaches_a_nested_session(self):
        import time
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "worker"
            script = 'import subprocess,sys; from pathlib import Path; p=subprocess.Popen(["sleep","30"],start_new_session=True); Path(sys.argv[1]).write_text(str(p.pid)); p.wait()'
            with launcher_session([sys.executable, "-c", script, str(marker)]):
                for _ in range(100):
                    if marker.exists() and marker.read_text():
                        break
                    time.sleep(.02)
                pid = int(marker.read_text())
            state = Path(f"/proc/{pid}/stat")
            # Signal delivery can finish after the driver has been reaped.
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                try:
                    if state.read_text().split(") ")[1].startswith("Z "):
                        break
                except (FileNotFoundError, ProcessLookupError):
                    break
                time.sleep(.01)
            else:
                self.fail("nested worker remained alive after session cleanup")

    def interrupted_launch(self,root,envfile,env,spec,phase,signum):
        """Run the real cluster launcher, send SIGNUM in PHASE, and return what it reported.

        Doubles stand in for Docker, SSH, the health endpoint and the wait
        between two health checks. The double of the phase sets a marker and
        then becomes the real sleep, so the signal finds the launcher waiting
        for one command that the signal ends. The marker is a redirection and
        the sleep is exec'd: a double that starts a child after its marker can
        lose the signal for that child, or take the child's normal exit as the
        answer to the signal, and sleep on."""
        import shutil,signal,time
        from scripts import start_blockers
        with envfile.open('a') as stream:
            stream.write('''
require_launch_image_check() { :; }
require_launch_memory_check() { :; }
container_ownership_inspect_local() { return 3; }
container_ownership_inspect_remote() { return 3; }
port_free() { return 0; }
container_state_exact() { echo running; }
''')
        binaries=root/'bin';binaries.mkdir()
        real_sleep=shutil.which('sleep')
        if phase == 'probing':
            with envfile.open('a') as stream:
                stream.write(f'container_state_exact() {{ : >"$FIXTURE_ROOT/probe-running"; exec {real_sleep} 30; }}\n')
        doubles={
            # A remote docker run that hangs in the launching phase.
            'ssh':f'#!/usr/bin/env bash\n: >{root}/ssh-running\n'
                  + (f'exec {real_sleep} 30\n' if phase=='launching' else 'echo '+'a'*64+'\n'),
            'docker-run':f'#!/usr/bin/env bash\nif [ "$1" = run ]; then echo {"b"*64}; else exec python3 {root}/docker.py "$@"; fi\n',
            'curl':f'#!/usr/bin/env bash\n: >{root}/polled-once\nexit 7\n',
            # The wait that follows a health check: its marker comes after the
            # first check's progress line. The signal is sent here and not just
            # after a check, where the launcher runs command substitutions:
            # measured with bash 5.2.21, a SIGINT sent then is sometimes not
            # answered by the trap, and the launcher goes on checking.
            'sleep':f'#!/usr/bin/env bash\n[ ! -e {root}/polled-once ] || : >{root}/health-waiting\n'
                    f'exec {real_sleep} "$@"\n'}
        if phase == 'probe-failure':
            doubles['curl'] = '#!/usr/bin/env bash\npgid=$(ps -o pgid= -p "$$"); kill -KILL -- "-${pgid// /}"\n'
        for name,body in doubles.items():
            (binaries/name).write_text(body);(binaries/name).chmod(0o755)
        blockers=root/'blockers.jsonl'
        # The wait is long, so a signal sent late still finds the launcher in it.
        env={**env,'PATH':f"{binaries}:{env['PATH']}",'PULSAR_SSH':str(binaries/'ssh'),
             'PULSAR_DOCKER':str(binaries/'docker-run'),'PULSAR_START_BLOCKERS_FILE':str(blockers),
             'WAIT_ATTEMPTS':'100','WAIT_SECONDS':'10','LOAD_PROGRESS_LOG_SECONDS':'0'}
        with launcher_session(['bash',str(ROOT/'cluster/start-cluster.sh'),spec['spec_id'],'--skip-preflight'],
                                 cwd=ROOT,env=env,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE) as process:
            if phase == 'probe-failure':
                stdout, stderr = process.communicate(timeout=15)
                return process.returncode, stdout, stderr, start_blockers.read(blockers)
            marker=root/{'launching':'ssh-running', 'loading':'health-waiting', 'probing':'probe-running'}[phase]
            deadline=time.monotonic()+30
            while not marker.exists() and process.poll() is None and time.monotonic()<deadline:
                time.sleep(.05)
            self.assertTrue(marker.exists(), f'launcher failed to reach {phase}')
            # A terminal's Ctrl-C, and --json cancellation's SIGTERM, reach the whole process group.
            os.killpg(process.pid,signum)
            stdout,stderr=process.communicate(timeout=30)
            return process.returncode,stdout,stderr,start_blockers.read(blockers)

    def test_an_interrupted_cluster_launch_says_what_it_left_and_removes_nothing(self):
        for phase,signum,node,rank,detail in (
                ('launching',2,'rank-1',1,'while this rank was starting; the cluster is incomplete and cannot serve'),
                ('loading',2,'rank-0',None,'while the service was loading; it keeps loading on all 2 ranks'),
                ('loading',15,'rank-0',None,'while the service was loading; it keeps loading on all 2 ranks')):
            with self.subTest(phase=phase,signum=signum):
                status,stdout,stderr,records=self.run_scenario(2,launcher=True,interrupt=phase,signum=signum)
                self.assertEqual(status,128+signum,stderr+stdout)
                (record,)=records
                self.assertEqual((record['blocker'],record['stage'],record['node'],record['rank']),
                                 ('start_interrupted','launch',node,rank))
                self.assertTrue(record['message'].endswith('start was interrupted '+detail),record['message'])
                self.assertRegex(record['service_id'],r'^[0-9a-f]{64}$')
                self.assertTrue(record['fix'].startswith('./pulsar status '),record['fix'])
                self.assertIn('Nothing was removed. To remove it: ./pulsar stop ',record['note'])
                self.assertIn('INTERRUPTED start_interrupted: ',stdout)
                # Nothing is removed on an interrupt; that is stop's job.
                self.assertNotIn('removing launch-tracked IDs',stderr)
                if phase=='loading':
                    # TUI-31: the wait reports each rank's container state.
                    self.assertIn('health check 1 of 100 · all 2 ranks running\n',stderr)
                    self.assertIn('up to 100 health checks, 10 s apart',stdout)

    def test_cancel_health_wait_reaps_a_stopped_probe_group(self):
        import signal
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "pid"
            command = """
. scripts/lib.sh
set -m
sleep 30 &
HEALTH_WAIT_PID=$!
echo "$HEALTH_WAIT_PID" > "$1"
kill -STOP -- "-$HEALTH_WAIT_PID"
while ! grep -q "^State:.*T" "/proc/$HEALTH_WAIT_PID/status"; do sleep .01; done
set +m
worker=$HEALTH_WAIT_PID
cancel_health_wait
! kill -0 "$worker" 2>/dev/null
"""
            with subprocess.Popen(["bash", "-c", command, "_", str(marker)], cwd=ROOT,
                                  start_new_session=True) as process:
                try:
                    self.assertEqual(process.wait(timeout=3), 0)
                finally:
                    if marker.exists():
                        try:
                            os.killpg(int(marker.read_text()), signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    if process.poll() is None:
                        process.kill()

    def test_suspension_pauses_health_checks_until_continue(self):
        import signal
        import time
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "polls"
            command = """
. scripts/lib.sh
poll_start_health() {
  for ((i=0; i<15; i++)); do echo poll >> "$1"; sleep .05; done
  echo 'healthy 0 running'
}
wait_for_start_health "$1"
"""
            with subprocess.Popen(["bash", "-c", command, "_", str(marker)], cwd=ROOT,
                                  start_new_session=True) as process:
                try:
                    for _ in range(100):
                        if marker.exists():
                            break
                        time.sleep(.02)
                    self.assertTrue(marker.exists())
                    os.kill(process.pid, signal.SIGTSTP)
                    # Observe a stopped parent before measuring worker progress.
                    for _ in range(100):
                        if Path(f"/proc/{process.pid}/stat").read_text().split(") ")[1].startswith("T "):
                            break
                        time.sleep(.01)
                    before = marker.read_bytes()
                    time.sleep(.2)
                    self.assertEqual(before, marker.read_bytes())
                    os.kill(process.pid, signal.SIGCONT)
                    self.assertEqual(process.wait(timeout=5), 0)
                finally:
                    if process.poll() is None:
                        process.kill()

    def test_launcher_death_stops_a_blocked_health_probe(self):
        import signal
        import time
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            command = """
. scripts/lib.sh
poll_start_health() {
  echo "$BASHPID" > "$TMPDIR/worker"
  sleep 30
}
wait_for_start_health
"""
            with subprocess.Popen(['bash', '-c', command], cwd=ROOT, env={**os.environ, 'TMPDIR': tmp},
                                  start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as parent:
                worker = None
                try:
                    for _ in range(100):
                        marker = root / 'worker'
                        if marker.exists() and marker.read_text().strip():
                            worker = int(marker.read_text())
                            break
                        time.sleep(.03)
                    self.assertIsNotNone(worker)
                    parent.kill()
                    parent.communicate(timeout=5)  # The blocked probe must also close stderr.
                    worker = None
                    self.assertFalse(list(root.glob('pulsar-health.*')))
                finally:
                    if worker:
                        try:
                            os.killpg(worker, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    if parent.poll() is None:
                        parent.kill()

    def test_background_health_progress_with_terminal_tostop(self):
        import pty
        import signal
        import termios
        primary, terminal = pty.openpty()
        self.addCleanup(os.close, primary)
        self.addCleanup(os.close, terminal)
        settings = termios.tcgetattr(terminal)
        settings[3] |= termios.TOSTOP
        termios.tcsetattr(terminal, termios.TCSANOW, settings)
        command = """
. scripts/lib.sh
curl() { return 1; }
container_state_exact() { echo running; }
CONTAINER=fixture
wait_for_start_health fixture 1 0 single local
[[ $HEALTH_OUTCOME == timeout ]]
"""
        # Give the launcher its own controlling terminal and foreground group.
        with subprocess.Popen(['bash', '-c', command], cwd=ROOT, env={**os.environ, 'TERM': 'xterm'},
                              pass_fds=(terminal,), preexec_fn=lambda: os.login_tty(terminal)) as parent:
            try:
                self.assertEqual(parent.wait(timeout=5), 0)
            finally:
                if parent.poll() is None:
                    os.kill(parent.pid, signal.SIGKILL)
        self.assertIn(b'health check 1 of 1', os.read(primary, 65536))

    def test_killed_cluster_probe_reports_cleanup(self):
        status, stdout, stderr, records = self.run_scenario(2, launcher=True, interrupt='probe-failure')
        self.assertEqual(status, 1, stdout + stderr)
        record, = records
        self.assertEqual((record['blocker'], record['stage'], record['cleanup']),
                         ('health_probe_failed', 'launch', 'unconfirmed'))
        self.assertIn('137', record['message'])
        self.assertTrue(record['fix'].startswith('./pulsar stop '))

    def test_background_health_probes_cannot_consume_the_launchers_input(self):
        # A remote SSH probe must see EOF. The caller keeps its own input.
        command = """
. scripts/lib.sh
poll_start_health() {
  if read -r unexpected; then return 17; fi
  printf 'healthy 0 running\n'
}
wait_for_start_health || exit $?
read -r value && printf '%s' "$value"
"""
        result = subprocess.run(['bash', '-c', command], cwd=ROOT, input='operator input\n',
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, 'operator input')

    def test_interrupt_during_container_probe_reports_the_running_service(self):
        import signal
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=signum.name):
                status, _, stderr, records = self.run_scenario(2, launcher=True, interrupt='probing', signum=signum)
                self.assertEqual(status, 128 + signum, stderr)
                record, = records
                self.assertEqual(record['blocker'], 'start_interrupted')
                self.assertIn('loading on all 2 ranks', record['message'])
                self.assertIn('Nothing was removed', record['note'])
                self.assertNotIn('removing launch-tracked IDs', stderr)

    def test_required_snapshots_through_public_observation_and_launcher(self):
        for nodes in (1,2):
            result=self.run_scenario(nodes,public=True,speculative=True)
            self.assertEqual(result.returncode,0,result.stderr+result.stdout)
            observed=json.loads(result.stdout)['result']
            self.assertEqual(observed['schema_version'],3)
            for rank in observed['ranks']:
                self.assertEqual(set(rank['snapshots']),{'target','draft'})
                self.assertTrue(all(m['files_verified'] is True for m in rank['snapshots'].values()))
            result=self.run_scenario(nodes,launcher=True,speculative=True)
            self.assertEqual(result.returncode,0,result.stderr+result.stdout)
            self.assertIn('/pulsar/snapshots/',result.stdout)
            result=self.run_scenario(nodes,mode='missing-draft',launcher=True,speculative=True)
            self.assertNotEqual(result.returncode,0,result.stdout)

    def test_full_hashing_is_explicit_through_the_public_observer(self):
        for full in (False,True):
            with self.subTest(full=full):
                result=self.run_scenario(2,public=True,full=full)
                self.assertEqual(result.returncode,0,result.stderr+result.stdout)
                self.assertEqual(result.verification_modes,['1' if full else '0'])
                self.assertEqual(len(json.loads(result.stdout)['result']['ranks']),2)

    def test_one_and_two_nodes(self):
        for nodes in (1,2):
            result=self.run_scenario(nodes)
            self.assertEqual(result.returncode,0,result.stderr)
            doc=json.loads(result.stdout);self.assertEqual(len(doc['ranks']),nodes)

    def test_observer_passes_worker_limit_and_rejects_invalid_limit_before_inspection(self):
        for jobs in (None,1,2):
            result=self.run_scenario(2,public=True,verification_jobs=jobs)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual(result.verification_jobs,[str(jobs or 3)])
        for jobs in (0,-1,'no'):
            result=self.run_scenario(2,public=True,verification_jobs=jobs)
            self.assertNotEqual(result.returncode,0)
            self.assertIn('positive integer',result.stderr)
            self.assertEqual(result.verification_jobs,[])

    def test_public_observation_from_an_unrelated_directory(self):
        result=self.run_scenario(1,public=True)
        self.assertEqual(result.returncode,0,result.stderr)
        document=json.loads(result.stdout)
        self.assertTrue(document['ok'])
        self.assertEqual(document['result']['schema_version'],2)
        self.assertIn('producer',document['result'])

    def test_recorded_service_ignores_future_overlay_placement_and_endpoint(self):
        result=self.run_scenario(1,mode='changed-overlay',public=True)
        self.assertEqual(result.returncode,0,result.stderr+result.stdout)
        observed=json.loads(result.stdout)['result']
        self.assertEqual(observed['served_name'],'example')
        self.assertTrue(observed['api_url'].endswith(':8000'))

    def test_observer_uses_recorded_remote_head_and_ordered_quiet_pair(self):
        result = self.run_scenario(2, selection=(2, 1), public=True, mode='changed-overlay')
        self.assertEqual(result.returncode, 0, result.stderr+result.stdout)
        observed = json.loads(result.stdout)['result']
        self.assertEqual(observed['api_url'], 'http://192.0.2.3:8000')
        self.assertEqual([row['rank'] for row in observed['ranks']], [0, 1])
        self.assertEqual([row['container_configuration']['environment']['VLLM_HOST_IP'] for row in observed['ranks']],
                         ['192.0.2.3', '192.0.2.2'])
        self.assertEqual(observed['served_name'], 'example')
        self.assertTrue(all(row['owned'] and row['files_verified'] for row in observed['ranks']))

    def test_observer_brackets_a_recorded_remote_ipv6_api_head(self):
        result = self.run_scenario(2, selection=(2, 1), head_ip='2001:db8::3', public=True)
        self.assertEqual(result.returncode, 0, result.stderr+result.stdout)
        observed = json.loads(result.stdout)['result']
        self.assertEqual(observed['api_url'], 'http://[2001:db8::3]:8000')
        self.assertEqual(observed['ranks'][0]['container_configuration']['environment']['VLLM_HOST_IP'], '2001:db8::3')

    def test_low_level_dry_run_uses_spec_and_distinct_mounts(self):
        for nodes in (1,2):
            result=self.run_scenario(nodes,launcher=True)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertIn('fixture-rank-0',result.stdout)
            if nodes==2:self.assertIn('fixture-rank-1',result.stdout)

    def test_replacement_is_recorded_before_any_service_removal(self):
        for nodes in (1,2):
            with self.subTest(nodes=nodes):
                result=self.run_scenario(nodes,launcher=True,replacing=True)
                self.assertEqual(result.returncode,78,result.stderr+result.stdout)
                self.assertIn('replacement-plan-verified',result.stdout)

    def test_single_node_selector_accepts_the_hostname_start_suggests(self):
        result=self.run_scenario(1,node='rank-0',topology_nodes=2)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(len(json.loads(result.stdout)['ranks']),1)
        result=self.run_scenario(1,node='rank-1',topology_nodes=2)
        self.assertEqual(result.returncode,1,result.stdout)
        self.assertIn('the service for this spec runs on rank-0, not on rank-1',result.stderr)
        result=self.run_scenario(1,node='elsewhere',topology_nodes=2)
        self.assertEqual(result.returncode,2,result.stdout)
        self.assertIn("node 'elsewhere' is not present in the confirmed topology",result.stderr)
        self.assertIn("--node 'elsewhere' does not select exactly one confirmed node; use a hostname or node ID "
                      "from ./pulsar topology show",result.stderr)
        # An ambiguous selector is not reported as absent.
        result=self.run_scenario(1,node='rank-0',topology_nodes=2,topology_hostnames=('rank-0','rank-0'))
        self.assertEqual(result.returncode,2,result.stdout)
        self.assertIn("node selector 'rank-0' is ambiguous",result.stderr)
        self.assertIn("--node 'rank-0' does not select exactly one confirmed node",result.stderr)
        # The recorded node left the topology: it is named, not the selector's node.
        result=self.run_scenario(1,node='rank-1',topology_nodes=2,topology_ids=('node-5','node-1'))
        self.assertEqual(result.returncode,1,result.stdout)
        self.assertIn('the service for this spec runs on node node-0, which is no longer in the confirmed topology',
                      result.stderr)

    def test_refusals(self):
        for mode in ('rank-loss','restart','unowned','corrupt-files','missing-files','no-topology'):
            with self.subTest(mode=mode):
                result=self.run_scenario(2,mode)
                self.assertNotEqual(result.returncode,0,result.stdout)
                self.assertNotIn('"files_verified": true',result.stdout)


if __name__=='__main__':unittest.main()
