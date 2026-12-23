"""End-to-end storage CLI contracts with synthetic nodes and real filesystem state."""
import copy
from datetime import datetime
import json
import hashlib
import base64
import os
import shutil
import fcntl
import signal
import subprocess
import time
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/support")]
from model_library_fixture import Fixture, contained, node_request
from model_library.integrity import read_json, verify_tree
from model_library.state import Store, view_key, view_record_key
from model_library.local import copy_snapshot, payload
from release_spec import build_snapshot_manifest, pretty_json_bytes, spec_id_for, verify_spec
from release_spec.identity import argv_from_identity


class ModelLibraryCLI(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def fixture(self, nodes=1):
        return Fixture(self.root, nodes)

    def success(self, result):
        self.assertEqual(result.returncode, 0, f'stdout:\n{result.stdout}\nstderr:\n{result.stderr}')
        self.assertTrue(result.stdout.strip(), "successful storage operation returned no result")
        return json.loads(result.stdout)

    def failure(self, result, text=None):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        if text: self.assertIn(text, result.stderr + result.stdout)

    def acquire_candidate(self, fixture, *, nodes=1, home=0):
        result = self.success(fixture.acquire(home))
        fixture.candidate(nodes)
        return result

    def test_check_json_returns_its_observation_whatever_it_found(self):
        f=self.fixture();self.acquire_candidate(f)
        def check(*flags):
            return subprocess.run([sys.executable,str(f.repo/'scripts/public_cli.py'),'model','check',
                f.spec['spec_id'],'--spec-file',str(f.spec_path),*flags],
                cwd=f.repo,env=f.env,text=True,capture_output=True,timeout=120)
        # No prepared copy yet: the check ran, so its observation is the result, not a stringified error.
        result=check('--json')
        self.assertEqual(result.returncode,0,result.stderr)
        observation=json.loads(result.stdout)['result']['observation']
        self.assertEqual((observation['local_state'],observation['prepared']),('missing',{'required':1,'verified':0}))
        self.assertNotIn('"observation"',result.stderr)
        self.assertEqual(Store(f.state).get('observations',f.spec['spec_id'])['local_state'],'missing')
        # Without --json the exit status says what it found: 1, missing files.
        self.assertEqual(check().returncode,1)
        # A check that cannot run exits 3 in both modes; under --json it is check_incomplete.
        def unreadable(*flags):
            return subprocess.run([sys.executable,str(f.repo/'scripts/public_cli.py'),'model','check','f'*64,*flags],
                cwd=f.repo,env=f.env,text=True,capture_output=True,timeout=120)
        self.assertEqual(unreadable().returncode,3)
        result=unreadable('--json')
        self.assertEqual((result.returncode,json.loads(result.stdout)['error']['code']),(3,'check_incomplete'))
        # A usage mistake keeps its own status.
        result=subprocess.run([sys.executable,str(f.repo/'scripts/public_cli.py'),'model','check','--json'],
            cwd=f.repo,env=f.env,text=True,capture_output=True,timeout=120)
        self.assertEqual((result.returncode,json.loads(result.stdout)['error']['code']),(2,'usage_error'))

    def test_files_and_budget_json_print_the_envelope_the_contract_names(self):
        from scripts import integration_contract
        f=self.fixture();self.acquire_candidate(f)
        outputs=integration_contract.contract()['operation_outputs']
        for operation in ('files','budget'):
            with self.subTest(operation=operation):
                self.assertEqual(outputs[f'model.{operation}'],{'form':'envelope','kind':None})
                # The storage script prints its own document; the public CLI returns it as the result.
                document=self.success(f.run(operation))
                result=subprocess.run([sys.executable,str(f.repo/'scripts/public_cli.py'),'model',operation,'--json'],
                    cwd=f.repo,env=f.env,text=True,capture_output=True,timeout=120)
                self.assertEqual(result.returncode,0,result.stderr)
                envelope=json.loads(result.stdout)
                self.assertEqual(set(envelope),{'schema_version','ok','result'})
                self.assertEqual((envelope['schema_version'],envelope['ok']),(1,True))
                self.assertEqual(set(envelope['result']),set(document))

    def test_long_operations_report_phases_on_stderr_only(self):
        f=self.fixture(nodes=2)
        acquired=f.acquire(1)
        self.success(acquired)
        self.assertIn('[acquire 1/4] staging on ',acquired.stderr)
        self.assertIn('[acquire 4/4] publishing the home on ',acquired.stderr)
        f.candidate(2)
        preview=f.run('prepare','--plan',spec=True)
        self.success(preview)
        self.assertNotIn('[prepare ',preview.stderr)
        prepared=f.run('prepare','--yes',spec=True)
        self.success(prepared)
        self.assertIn('[prepare 1/3] rank 0 on ',prepared.stderr)
        self.assertIn('[prepare 3/3] verifying every rank before recording readiness',prepared.stderr)

    def test_cancelled_full_audit_retains_stamp_releases_lock_and_retries(self):
        from model_library.verification_process import process_identity
        f=self.fixture(nodes=2)
        self.acquire_candidate(f,nodes=2,home=1)
        self.success(f.run('prepare','--yes',spec=True))
        before={p:p.read_bytes() for p in f.state.rglob('*.json')}
        ready=f.root/'verifier-ready.json';resume=f.root/'verifier-resume'
        f.cfg['block_verification']={'ready':str(ready),'resume':str(resume)};f.save()
        command=['bash',str(f.repo/'scripts/model-library.sh'),'info',f.spec['spec_id'],
                 '--spec-file',str(f.spec_path),'--full','--json']
        process=subprocess.Popen(command,cwd=f.repo,env=f.env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
        try:
            deadline=time.monotonic()+15
            identity=None
            while identity is None:
                try: identity=json.loads(ready.read_text())
                except (OSError,ValueError): pass
                if identity is not None: break
                if process.poll() is not None:
                    out,err=process.communicate();self.fail(f'audit exited before hashing: {out!r} {err!r}')
                if time.monotonic()>deadline: self.fail('verification did not start')
                time.sleep(.02)
            process.terminate()  # Signal the caller PID, not its whole group.
            out,err=process.communicate(timeout=8)
            self.assertNotEqual(process.returncode,0)
            self.assertEqual(out,b'')
            self.assertNotEqual(process_identity(identity[0]),identity)
            self.assertEqual({p:p.read_bytes() for p in before},before)
            with (f.state/'lifecycle.lock').open('r+') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        finally:
            if process.poll() is None:
                os.killpg(process.pid,signal.SIGKILL);process.communicate(timeout=5)
            f.cfg.pop('block_verification');f.save()
        self.success(f.run('info','--full',spec=True))

    def wait_for_verifiers(self, root, process, ranks):
        from model_library.verification_process import process_identity
        deadline=time.monotonic()+15;identities={}
        while len(identities)!=len(ranks):
            for rank in ranks:
                try: identities[rank]=json.loads((root/f'ready-{rank}').read_text())
                except (OSError,ValueError): pass
            if process.poll() is not None:
                out,err=process.communicate();self.fail(f'audit ended before barrier: {out!r} {err!r}')
            if time.monotonic()>deadline: self.fail('all-node verification barrier was not reached')
            time.sleep(.02)
        self.assertTrue(all(process_identity(identity[0])==identity for identity in identities.values()))
        return identities

    def test_parallel_named_audit_matches_serial_and_hashes_every_copy_once(self):
        f=self.speculative_fixture(nodes=3,draft_home=2)
        self.success(f.run('prepare','--yes',spec=True))
        f.cfg['trace_verification']=True;f.save()
        serial=self.success(f.run('info','--full','--verification-jobs','1',spec=True))
        size=sum(model['snapshot_manifest']['total_bytes'] for model in
                 [f.spec['recipe']['model'],*f.spec['recipe']['required_snapshots'].values()])
        before=len(f.events('verification-read'))
        self.assertEqual(sum(row['bytes'] for row in f.events('verification-read')),size*3)
        old_records={p:p.read_bytes() for p in f.state.rglob('*.json')}
        f.cfg['block_verification']={'ready':str(f.root/'ready'),'resume':str(f.root/'resume'),'per_rank':True};f.save()
        command=['bash',str(f.repo/'scripts/model-library.sh'),'info',f.spec['spec_id'],
                 '--spec-file',str(f.spec_path),'--full','--json']
        process=subprocess.Popen(command,cwd=f.repo,env=f.env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
        try:
            self.wait_for_verifiers(f.root,process,range(3))
            self.assertEqual({p:p.read_bytes() for p in old_records},old_records)
            for rank in range(3): (f.root/f'resume-{rank}').touch()
            out,err=process.communicate(timeout=30)
            self.assertEqual(process.returncode,0,err)
            parallel=json.loads(out)
        finally:
            if process.poll() is None:
                os.killpg(process.pid,signal.SIGKILL);process.communicate(timeout=5)
            f.cfg.pop('block_verification');f.save()
        reads=f.events('verification-read')[before:]
        self.assertEqual({rank:sum(row['bytes'] for row in reads if row['rank']==rank) for rank in range(3)},
                         {rank:size for rank in range(3)})
        def stable(value):
            if isinstance(value,dict): return {k:stable(v) for k,v in value.items() if k!='verified_at'}
            if isinstance(value,list): return [stable(v) for v in value]
            return value
        self.assertEqual(stable(serial),stable(parallel))
        before=len(f.events('verification-read'))
        self.success(f.run('info',spec=True))
        self.assertEqual(len(f.events('verification-read')),before)
        result=self.success(f.run('check','--full','--verification-jobs','2',spec=True))
        self.assertEqual(result['observation']['local_state'],'ready')
        self.assertEqual(sum(row['bytes'] for row in f.events('verification-read')[before:]),size*3)
        self.assertEqual(list((f.root/'tmp').iterdir()),[])

    def test_corrupt_parallel_worker_cancels_other_nodes_without_masking_error(self):
        from model_library.verification_process import process_identity
        f=self.fixture(3);self.acquire_candidate(f,nodes=3,home=2)
        self.success(f.run('prepare','--yes',spec=True))
        view=next(v for v in Store(f.state).views(spec_id=f.spec['spec_id']) if v['rank']==1)
        path=Path(view['path'])/'weights.bin';data=path.read_bytes();path.write_bytes(b'x'*len(data))
        old_records={p:p.read_bytes() for p in f.state.rglob('*.json')}
        f.cfg['block_verification']={'ready':str(f.root/'ready'),'resume':str(f.root/'resume'),'per_rank':True};f.save()
        command=[sys.executable,str(f.repo/'scripts/public_cli.py'),'model','info',f.spec['spec_id'],
                 '--spec-file',str(f.spec_path),'--full','--json']
        process=subprocess.Popen(command,cwd=f.repo,env=f.env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
        try:
            identities=self.wait_for_verifiers(f.root,process,range(3))
            (f.root/'resume-1').touch()
            out,err=process.communicate(timeout=15)
            response=json.loads(out)
            self.assertNotEqual(process.returncode,0,err)
            self.assertFalse(response['ok'])
            self.assertEqual(response['error']['code'],'prerequisite_failed',response)
            self.assertIn('SHA-256',response['error']['message'])
            self.assertTrue(all(process_identity(identity[0])!=identity for identity in identities.values()))
            self.assertEqual({p:p.read_bytes() for p in old_records},old_records)
            self.assertEqual(list((f.root/'tmp').iterdir()),[])
        finally:
            if process.poll() is None:
                os.killpg(process.pid,signal.SIGKILL);process.communicate(timeout=5)

    def test_named_aliases_share_one_verification_per_physical_copy(self):
        from release_spec.serving import freeze
        f=self.fixture(2);self.acquire_candidate(f,nodes=2,home=1)
        recipe=copy.deepcopy(f.spec['recipe']);manifest=recipe['model'].pop('snapshot_manifest')
        recipe['required_snapshots']={'draft':copy.deepcopy(recipe['model'])}
        recipe['engine_args'] += ['--speculative_config.model','pulsar-snapshot:draft']
        f.spec=freeze({'schema_version':2,'kind':'pulsar-recipe-draft','source':f.spec['source'],'recipe':recipe},
                      {'target':manifest,'draft':manifest})
        f.spec_path.write_bytes(pretty_json_bytes(f.spec))
        self.success(f.run('prepare','--yes',spec=True))
        f.cfg['trace_verification']=True;f.save()
        result=self.success(f.run('info','--full',spec=True))
        self.assertEqual(result['snapshots']['target'],result['snapshots']['draft'])
        self.assertEqual(sum(row['bytes'] for row in f.events('verification-read')),2*manifest['total_bytes'])

    def test_bundled_checkpoint_keeps_complete_verification_and_reuses_named_bytes(self):
        from release_spec.serving import freeze
        f = self.fixture(2)
        f.cfg['files']['dflash/config.json'] = {'data': base64.b64encode(b'{"model_type":"synthetic-draft"}').decode(), 'lfs': False}
        f.cfg['files']['dflash/model.safetensors'] = {'data': base64.b64encode(b'synthetic draft weights').decode(), 'lfs': True}
        f.save()
        self.acquire_candidate(f, nodes=2, home=1)
        recipe = copy.deepcopy(f.spec['recipe'])
        manifest = recipe['model'].pop('snapshot_manifest')
        recipe['required_snapshots'] = {'draft': copy.deepcopy(recipe['model'])}
        recipe['engine_args'] += ['--speculative_config.model', 'pulsar-snapshot:draft/dflash']
        f.spec = freeze({'schema_version': 2, 'kind': 'pulsar-recipe-draft',
                        'source': f.spec['source'], 'recipe': recipe}, {'target': manifest, 'draft': manifest})
        f.spec_path.write_bytes(pretty_json_bytes(f.spec))
        self.success(f.run('prepare', '--yes', spec=True))
        f.cfg['trace_verification'] = True
        f.save()
        result = self.success(f.run('info', '--full', spec=True))
        self.assertEqual(result['snapshots']['target'], result['snapshots']['draft'])
        self.assertEqual(sum(row['bytes'] for row in f.events('verification-read')), 2*manifest['total_bytes'])
        view = next(row for row in Store(f.state).views(spec_id=f.spec['spec_id']) if not row['is_home_view'])
        path = Path(view['path'])/'weights.bin'
        original = path.read_bytes()
        path.write_bytes(b'x'*len(original))
        self.failure(f.run('info', '--full', spec=True), 'SHA-256')

    def test_public_info_and_check_retain_remote_lease_failure_and_reap_peers(self):
        from model_library.verification_process import process_identity
        f=self.fixture(2);self.acquire_candidate(f,nodes=2,home=1)
        self.success(f.run('prepare','--yes',spec=True))
        records={p:p.read_bytes() for namespace in ('homes','views') for p in (f.state/namespace).glob('*.json')}
        f.cfg['block_verification']={'ready':str(f.root/'ready'),'resume':str(f.root/'resume'),'per_rank':True}
        f.cfg['node_lease']={'operation':'verify','rank':1,'seconds':.5};f.save()
        for operation in ('info','check'):
            with self.subTest(operation=operation):
                result=subprocess.run([sys.executable,str(f.repo/'scripts/public_cli.py'),'model',operation,
                    f.spec['spec_id'],'--spec-file',str(f.spec_path),'--full','--json'],
                    cwd=f.repo,env=f.env,text=True,capture_output=True,timeout=20)
                response=json.loads(result.stdout)
                if operation=='info':
                    self.assertEqual(result.returncode,1)
                    self.assertEqual(response['error']['code'],'prerequisite_failed',response)
                    self.assertIn('controller lease expired',response['error']['message'])
                else:
                    # check saved what it found, an unknown rank and why, and returns it as its result.
                    self.assertEqual(result.returncode,0,result.stderr)
                    observation=response['result']['observation']
                    self.assertEqual(observation['local_state'],'unknown')
                    self.assertIn('controller lease expired',' '.join(observation['blockers']))
                for marker in f.root.glob('ready-*'):
                    identity=json.loads(marker.read_text())
                    self.assertNotEqual(process_identity(identity[0]),identity)
                self.assertEqual({p:p.read_bytes() for p in records},records)
                self.assertEqual(list((f.root/'tmp').iterdir()),[])
        observation=Store(f.state).get('observations',f.spec['spec_id'])
        self.assertEqual(observation['local_state'],'unknown')
        self.assertIn('controller lease expired',' '.join(observation['blockers']))

    def test_invalid_worker_limits_fail_before_node_operations(self):
        f=self.fixture()
        for value in ('0','-1','1.5','true',''):
            self.failure(f.run('info','--verification-jobs',value),'positive integer')
        self.assertEqual(f.events('node-operation'),[])

    def speculative_fixture(self, nodes=2, draft_home=0):
        from release_spec.serving import freeze
        f=self.fixture(nodes)
        self.acquire_candidate(f,nodes=nodes)
        target=copy.deepcopy(f.spec)
        target_manifest=target['recipe']['model']['snapshot_manifest']
        f.cfg['revision']='e'*40;f.save()
        f.manifest_path=f.root/'draft-manifest.json'
        second=self.success(f.acquire(draft_home))['manifest']
        draft={'schema_version':2,'kind':'pulsar-recipe-draft','source':target['source'],'recipe':copy.deepcopy(target['recipe'])}
        draft['recipe']['model'].pop('snapshot_manifest')
        draft['recipe']['required_snapshots']={'draft':{'model_id':second['model_id'],'model_commit':second['snapshot_revision']}}
        draft['recipe']['engine_args'] += ['--speculative_config.model','pulsar-snapshot:draft']
        f.spec=freeze(draft,{'target':target_manifest,'draft':second})
        f.spec_path.write_bytes(pretty_json_bytes(f.spec))
        return f

    def recipe_variant(self, fixture):
        from release_spec.serving import freeze
        previous=copy.deepcopy(fixture.spec)
        recipe=copy.deepcopy(previous['recipe'])
        models={'target':recipe['model'],**recipe.get('required_snapshots',{})}
        manifests={name:model.pop('snapshot_manifest') for name,model in models.items()}
        recipe['image_digest']='sha256:'+('c' if recipe['image_digest']!='sha256:'+'c'*64 else 'd')*64
        draft={'schema_version':previous['schema_version']-1,'kind':'pulsar-recipe-draft','source':previous['source'],'recipe':recipe}
        fixture.spec=freeze(draft,manifests if previous['schema_version']==3 else manifests['target'])
        fixture.spec_path.write_bytes(pretty_json_bytes(fixture.spec))
        return previous

    # D13: Prepare takes over verified copies made under an earlier membership.
    def file_state(self, f):
        """Every model file and folder on the nodes, with its inode and mtime; not the node's records."""
        return {str(path): (path.stat().st_ino, path.stat().st_mtime_ns) for path in f.root.glob('rank-*/**/*')
                if '/.pulsar-node' not in str(path)}

    def start_reads(self, f):
        """What start reads: the prepared set for the current membership."""
        from scripts.runtime_binding import prepared_set
        result = f.run('info', '--for-launch', spec=True)
        if result.returncode != 0:
            return None
        info = json.loads(result.stdout)
        prepared_set(info, f.spec, f.topology['topology_id'])
        return info

    def test_prepare_takes_over_copies_after_a_membership_change_without_copying(self):
        f = self.fixture(nodes=2); self.acquire_candidate(f, nodes=2, home=0)
        self.success(f.run('prepare', '--yes', spec=True))
        self.success(f.run('pin', '--yes', spec=True))
        before = Store(f.state).views(spec_id=f.spec['spec_id'])
        old = f.topology['topology_id']
        f.change_membership()
        self.assertNotEqual(f.topology['topology_id'], old)
        files, transfers = self.file_state(f), f.events('transfer')
        # Before the takeover, start and the check do not use the copies.
        self.assertIsNone(self.start_reads(f))
        self.assertEqual(json.loads(f.run('check', spec=True).stdout)['observation']['local_state'], 'missing')
        plan = self.success(f.run('prepare', '--plan', spec=True))
        self.assertTrue(plan['eligible'], plan['blockers'])
        self.assertEqual([(a['action'], a['previous']['topology_id']) for a in plan['actions']],
                         [('rebind', old), ('rebind', old)])
        self.success(f.run('prepare', '--yes', spec=True))
        # Records only: the same files, no transfer, the pin kept.
        self.assertEqual(self.file_state(f), files)
        self.assertEqual(f.events('transfer'), transfers)
        after = Store(f.state).views(spec_id=f.spec['spec_id'])
        self.assertEqual({v['node_id']: (v['path'], v['rank'], v['topology_id'], v['pinned']) for v in after},
                         {v['node_id']: (v['path'], v['rank'], f.topology['topology_id'], True) for v in before})
        # Node and controller records agree: the next plan reuses both.
        again = self.success(f.run('prepare', '--plan', spec=True))
        self.assertEqual([a['action'] for a in again['actions']], ['reuse', 'reuse'])
        # Start accepts the taken-over copies, and the check reads them as ready.
        info = self.start_reads(f)
        self.assertIsNotNone(info)
        self.assertEqual({v['node_id']: v['path'] for v in info['ranks']}, {v['node_id']: v['path'] for v in before})
        self.assertEqual(self.success(f.run('check', spec=True))['observation']['local_state'], 'ready')
        # Model files lists the same copies before and after: it does not read the membership ID.
        self.assertTrue(self.success(f.run('files'))['snapshots'])

    def test_an_interrupted_takeover_is_finished_by_the_next_prepare(self):
        f = self.fixture(nodes=2); self.acquire_candidate(f, nodes=2, home=0)
        self.success(f.run('prepare', '--yes', spec=True))
        f.change_membership()
        files = self.file_state(f)
        # The nodes record the takeover; the controller's save is interrupted.
        f.cfg['controller_fault'] = 'save-views'; f.save()
        self.failure(f.run('prepare', '--yes', spec=True))
        f.cfg.pop('controller_fault'); f.save()
        self.assertTrue(all(v['topology_id'] != f.topology['topology_id']
                            for v in Store(f.state).views(spec_id=f.spec['spec_id'])))
        # Other commands still refuse records that disagree.
        self.failure(f.run('purge', '--plan', spec=True), 'disagree')
        # Prepare resolves only this case: it takes the copies over again,
        # writing the nodes' records and the controller's.
        plan = self.success(f.run('prepare', '--plan', spec=True))
        self.assertEqual([a['action'] for a in plan['actions']], ['rebind', 'rebind'])
        self.success(f.run('prepare', '--yes', spec=True))
        self.assertEqual(self.record_topologies(f), {f.topology['topology_id']})
        self.assertEqual(self.file_state(f), files)
        self.success(f.run('purge', '--plan', spec=True))

    def record_topologies(self, f):
        """The membership IDs every record of this spec names, on the controller and on each node."""
        names = {v['topology_id'] for v in Store(f.state).views(spec_id=f.spec['spec_id'])}
        for node in f.cfg['nodes']:
            names |= {v['topology_id'] for v in Store(Path(node['view_root']) / '.pulsar-node').views(
                spec_id=f.spec['spec_id'])}
        return names

    def test_a_takeover_left_behind_on_a_node_is_finished_on_both_sides(self):
        # The other order: the controller names the current membership and a
        # node's record still names the earlier one. A reuse would rewrite
        # only the controller and leave the node behind.
        f = self.fixture(nodes=2); self.acquire_candidate(f, nodes=2, home=0)
        self.success(f.run('prepare', '--yes', spec=True))
        old = f.topology['topology_id']
        f.change_membership()
        self.success(f.run('prepare', '--yes', spec=True))
        files = self.file_state(f)
        node = Store(Path(f.cfg['nodes'][1]['view_root']) / '.pulsar-node')
        record, = node.views(spec_id=f.spec['spec_id'])
        node.put('views', view_record_key(record), {**record, 'topology_id': old})
        self.assertEqual(self.record_topologies(f), {old, f.topology['topology_id']})
        self.failure(f.run('purge', '--plan', spec=True), 'disagree')
        plan = self.success(f.run('prepare', '--plan', spec=True))
        self.assertEqual([a['action'] for a in plan['actions']], ['reuse', 'rebind'])
        self.success(f.run('prepare', '--yes', spec=True))
        self.assertEqual(self.record_topologies(f), {f.topology['topology_id']})
        self.assertEqual(self.file_state(f), files)
        self.success(f.run('purge', '--plan', spec=True))

    def test_a_copy_whose_position_changed_is_taken_over_at_its_new_position(self):
        f = self.fixture(nodes=3); self.acquire_candidate(f, nodes=3, home=0)
        self.success(f.run('prepare', '--yes', spec=True))
        ranks = {v['node_id']: v['rank'] for v in Store(f.state).views(spec_id=f.spec['spec_id'])}
        f.change_membership([0, 2, 1])
        files, transfers = self.file_state(f), f.events('transfer')
        plan = self.success(f.run('prepare', '--plan', spec=True))
        self.assertEqual([(a['action'], a['rank'], a['previous']['rank']) for a in plan['actions']],
                         [('rebind', 0, 0), ('rebind', 1, 2), ('rebind', 2, 1)])
        self.success(f.run('prepare', '--yes', spec=True))
        self.assertEqual(self.file_state(f), files)
        self.assertEqual(f.events('transfer'), transfers)
        moved = {v['node_id']: v['rank'] for v in Store(f.state).views(spec_id=f.spec['spec_id'])}
        nodes = [node['node_id'] for node in f.topology['nodes']]
        self.assertEqual(moved, {node: rank for rank, node in enumerate(nodes)})
        self.assertNotEqual(moved, ranks)
        self.assertIsNotNone(self.start_reads(f))

    def record_ranks(self, f):
        """Each node's rank for this spec: as the controller records it, then as the nodes do."""
        nodes = [v for node in f.cfg['nodes']
                 for v in Store(Path(node['view_root']) / '.pulsar-node').views(spec_id=f.spec['spec_id'])]
        return tuple({v['node_id']: v['rank'] for v in records}
                     for records in (Store(f.state).views(spec_id=f.spec['spec_id']), nodes))

    def test_an_interrupted_takeover_at_another_position_is_finished_by_the_next_prepare(self):
        # The membership does not change: --placement-nodes gives the same
        # nodes another order, so a takeover changes only each copy's rank and
        # both records of a copy keep naming the current membership.
        f = self.fixture(nodes=3); self.acquire_candidate(f, nodes=3, home=0)
        self.success(f.run('prepare', '--yes', spec=True))
        ids = [node['node_id'] for node in f.cfg['nodes']]
        first, moved = ({ids[index]: rank for rank, index in enumerate(order)} for order in ((0, 1, 2), (0, 2, 1)))
        reordered = ('--placement-nodes', ','.join(sorted(moved, key=moved.get)))
        files, transfers = self.file_state(f), f.events('transfer')

        def interrupted(*placement):
            """The nodes record the takeover; the controller's save is interrupted."""
            f.cfg['controller_fault'] = 'save-views'; f.save()
            self.failure(f.run('prepare', *placement, '--yes', spec=True))
            f.cfg.pop('controller_fault'); f.save()

        interrupted(*reordered)
        self.assertEqual(self.record_ranks(f), (first, moved))
        self.assertEqual(self.record_topologies(f), {f.topology['topology_id']})
        # Other commands still refuse records that disagree.
        self.failure(f.run('purge', '--plan', spec=True), 'disagree')
        # The same Prepare again finds the nodes' records at the ranks it asks
        # for and writes them to the controller.
        self.success(f.run('prepare', *reordered, '--yes', spec=True))
        self.assertEqual(self.record_ranks(f), (moved, moved))
        # The other direction: a takeover back to the first order is
        # interrupted, and the next Prepare asks for the controller's ranks.
        # A reuse would leave the nodes' records behind; both are written.
        interrupted()
        self.assertEqual(self.record_ranks(f), (moved, first))
        self.success(f.run('prepare', *reordered, '--yes', spec=True))
        self.assertEqual(self.record_ranks(f), (moved, moved))
        self.assertEqual(self.file_state(f), files)
        self.assertEqual(f.events('transfer'), transfers)
        self.success(f.run('purge', '--plan', spec=True))

    def test_storage_menu_checks_archive_presence_again_under_the_lock(self):
        from model_library.menu_review import fingerprint

        f = self.fixture()
        self.acquire_candidate(f)
        public = self.success(f.run("archive", "create", "--plan", spec=True))
        self.assertNotIn("archive_action", public)
        f.env["_PULSAR_MENU_ARCHIVE"] = "1"
        plan = self.success(f.run("archive", "create", "--plan", spec=True))
        self.assertEqual(plan, {**public, "archive_action": "copy"})
        f.env["_PULSAR_STORAGE_REVIEW"] = fingerprint("archive", f.spec["spec_id"], plan)
        self.assertTrue(self.success(f.run("archive", "create", "--yes", spec=True))["verified"])
        self.failure(f.run("archive", "create", "--yes", spec=True), "changed after review")
        plan = self.success(f.run("archive", "create", "--plan", spec=True))
        self.assertEqual(plan["archive_action"], "verify")
        f.env["_PULSAR_STORAGE_REVIEW"] = fingerprint("archive", f.spec["spec_id"], plan)
        self.assertTrue(self.success(f.run("archive", "create", "--yes", spec=True))["verified"])

    def test_reviewed_backup_cannot_write_to_a_different_location(self):
        from model_library.menu_review import fingerprint

        f = self.fixture()
        self.acquire_candidate(f)
        plan = self.success(f.run("archive", "create", "--plan", spec=True))
        f.env["_PULSAR_STORAGE_REVIEW"] = fingerprint("archive", f.spec["spec_id"], plan)
        other = self.root / "other"
        other.mkdir()
        f.env["PULSAR_COLD_ROOT"] = str(other)
        self.failure(f.run("archive", "create", "--yes", spec=True), "changed after review")
        self.assertEqual(list(other.iterdir()), [])
        f.env["PULSAR_COLD_ROOT"] = plan["archive_root"]
        self.assertTrue(self.success(f.run("archive", "create", "--yes", spec=True))["verified"])

    def test_reviewed_purge_cannot_remove_a_replacement_at_the_same_location(self):
        from model_library.menu_review import fingerprint

        f = self.fixture(2)
        self.acquire_candidate(f, nodes=2)
        self.success(f.run("prepare", "--yes", spec=True))
        original = self.success(f.run("purge", "--plan", spec=True))
        spec = f.spec["spec_id"]
        self.success(f.run("purge", "--yes", spec=True))
        self.success(f.run("prepare", "--yes", spec=True))
        replacement = self.success(f.run("purge", "--plan", spec=True))
        self.assertEqual(original["plan"]["actions"], replacement["plan"]["actions"])
        self.assertNotEqual(original["plan"]["views"], replacement["plan"]["views"])
        f.env["_PULSAR_STORAGE_REVIEW"] = fingerprint("purge", spec, original)
        f.env["PULSAR_MODEL_LIBRARY_LOCK_FD"] = "9"
        self.failure(f.run("purge", "--yes", spec=True), "must acquire its own lock")
        del f.env["PULSAR_MODEL_LIBRARY_LOCK_FD"]
        self.failure(f.run("purge", "--yes", spec=True), "changed after review")
        self.assertEqual(self.success(f.run("purge", "--plan", spec=True)), replacement)
        f.env["_PULSAR_STORAGE_REVIEW"] = fingerprint("purge", spec, replacement)
        self.assertEqual(self.success(f.run("purge", "--yes", spec=True))["copies_removed"], 1)

    def test_reviewed_protection_and_original_removal_recheck_their_own_plans(self):
        from model_library.menu_review import fingerprint

        f = self.fixture()
        self.acquire_candidate(f)
        self.success(f.run("prepare", "--yes", spec=True))
        for action in ("pin", "unpin", "purge", "remove"):
            plan = self.success(f.run(action, "--plan", spec=True))
            f.env["_PULSAR_STORAGE_REVIEW"] = fingerprint(action, "another-spec", plan)
            self.failure(f.run(action, "--yes", spec=True), "changed after review")
            self.assertEqual(self.success(f.run(action, "--plan", spec=True)), plan)
            f.env["_PULSAR_STORAGE_REVIEW"] = fingerprint(action, f.spec["spec_id"], plan)
            self.success(f.run(action, "--yes", spec=True))
            del f.env["_PULSAR_STORAGE_REVIEW"]

    def test_a_copy_on_a_node_that_no_longer_serves_is_left_and_purge_removes_it(self):
        # Find-out (1.6.2): a two-node spec on three nodes. After the positions
        # shift, its copy on the node that no longer serves it is ignored by
        # Prepare, and Purge still removes that record with the others.
        f = self.fixture(nodes=3); self.acquire_candidate(f, nodes=2, home=0)
        self.success(f.run('prepare', '--yes', spec=True))
        old = f.topology['topology_id']
        left = f.topology['nodes'][1]['node_id']
        f.change_membership([0, 2, 1])
        plan = self.success(f.run('prepare', '--plan', spec=True))
        self.assertEqual([(a['node_id'], a['action']) for a in plan['actions']],
                         [(f.topology['nodes'][0]['node_id'], 'rebind'), (f.topology['nodes'][1]['node_id'], 'copy')])
        self.success(f.run('prepare', '--yes', spec=True))
        records = {v['node_id']: v for v in Store(f.state).views(spec_id=f.spec['spec_id'])}
        self.assertEqual((records[left]['topology_id'], records[left]['rank']), (old, 1))
        self.assertTrue(Path(records[left]['path']).is_dir())
        self.assertIsNotNone(self.start_reads(f))
        purge = self.success(f.run('purge', '--plan', spec=True))
        self.assertIn(left, [a['node_id'] for a in purge['plan']['actions']])
        self.success(f.run('purge', '--yes', spec=True))
        self.assertEqual(Store(f.state).views(spec_id=f.spec['spec_id']), [])
        self.assertFalse(Path(records[left]['path']).exists())

    def test_recipe_change_reuses_three_node_content_and_preserves_pins(self):
        f=self.fixture(nodes=3)
        self.acquire_candidate(f,nodes=3,home=2)
        self.success(f.run('prepare','--yes',spec=True))
        self.success(f.run('pin','--yes',spec=True))
        old=self.recipe_variant(f)
        before=Store(f.state).views(spec_id=old['spec_id'])
        paths={v['node_id']:v['path'] for v in before}
        inodes={v['node_id']:Path(v['path']).stat().st_ino for v in before}
        transfers=f.events('transfer')
        f.cfg['trace_verification']=True;f.save()
        records={p:p.read_bytes() for p in f.root.rglob('*.json') if '/views/' in str(p) or p.is_relative_to(f.state)}
        plan=self.success(f.run('prepare','--plan',spec=True))
        self.assertEqual([v['action'] for v in plan['actions']],['bind','bind','home-view'])
        self.assertEqual({p:p.read_bytes() for p in records},records)
        self.assertEqual(Store(f.state).views(spec_id=f.spec['spec_id']),[])
        self.success(f.run('prepare','--yes',spec=True))
        info=self.success(f.run('info',spec=True))
        from scripts.runtime_binding import prepared_set
        prepared_set(info,f.spec,f.topology['topology_id'])
        self.assertEqual({v['node_id']:v['path'] for v in info['ranks']},paths)
        self.assertEqual({v['node_id']:Path(v['path']).stat().st_ino for v in info['ranks']},inodes)
        self.assertEqual(f.events('transfer'),transfers)
        self.assertEqual(f.events('verification-read'),[])
        self.assertTrue(all(v['pinned'] for v in Store(f.state).views(spec_id=old['spec_id'])))
        self.assertFalse(any(v['pinned'] for v in info['ranks']))
        purge=self.success(f.run('purge','--plan',spec=True))
        self.assertTrue(all(v['action']=='release-binding' for v in purge['plan']['actions']))
        released=self.success(f.run('purge','--yes',spec=True))
        # Purge reports what it removed: shared copies are released, not deleted.
        self.assertEqual((released['bindings_removed'],released['copies_removed']),(len(purge['plan']['actions']),0))
        f.spec=old;f.spec_path.write_bytes(pretty_json_bytes(old))
        self.success(f.run('info',spec=True))
        self.success(f.run('unpin','--yes',spec=True))
        deleted=self.success(f.run('purge','--yes',spec=True))
        self.assertEqual(deleted['copies_removed'],sum(not row['is_home_view'] for row in before))
        for row in before:
            self.assertEqual(Path(row['path']).exists(),row['is_home_view'])
        nothing=self.success(f.run('purge','--yes',spec=True))
        self.assertEqual([nothing[key] for key in ('bindings_removed','copies_removed','preparations_removed')],[0,0,0])

    def test_shared_named_snapshots_resume_after_lost_binding_reply(self):
        f=self.speculative_fixture(nodes=2,draft_home=1)
        self.success(f.run('prepare','--yes',spec=True))
        old=self.recipe_variant(f)
        transfers=f.events('transfer')
        f.cfg['node_fault']={'operation':'bind-view','rank':1,'after':True};f.save()
        self.failure(f.run('prepare','--yes',spec=True),'binding failed')
        self.assertEqual(Store(f.state).views(spec_id=f.spec['spec_id']),[])
        self.failure(f.run('info',spec=True))
        f.cfg.pop('node_fault');f.save()
        self.success(f.run('prepare','--yes',spec=True))
        info=self.success(f.run('info',spec=True))
        from scripts.container_runtime import prepared_snapshots
        prepared_snapshots(f.spec,info,f.topology['topology_id'])
        self.assertEqual(set(info['snapshots']),{'target','draft'})
        self.assertEqual(f.events('transfer'),transfers)
        old_rows=Store(f.state).views(spec_id=old['spec_id'])
        new_rows=Store(f.state).views(spec_id=f.spec['spec_id'])
        self.assertEqual(len(new_rows),4)
        self.assertEqual({(v['node_id'],v['snapshot_manifest_id'],v['path']) for v in old_rows},
                         {(v['node_id'],v['snapshot_manifest_id'],v['path']) for v in new_rows})
        f.cfg['trace_verification']=True;f.save()
        self.success(f.run('prepare','--full','--yes',spec=True))
        size=sum(v['snapshot_manifest']['total_bytes'] for v in
                 [f.spec['recipe']['model'],*f.spec['recipe']['required_snapshots'].values()])
        self.assertEqual(sum(v['bytes'] for v in f.events('verification-read')),2*size)

    def test_new_placement_copies_only_missing_content_and_corruption_blocks_reuse(self):
        f=self.fixture(nodes=3)
        self.acquire_candidate(f,nodes=2)
        self.success(f.run('prepare','--yes',spec=True))
        f.candidate(nodes=3)
        transfers=f.events('transfer')
        node_events=len(f.events('node-operation'))
        f.cfg['trace_verification']=True;f.save()
        plan=self.success(f.run('prepare','--plan',spec=True))
        self.assertEqual([v['action'] for v in plan['actions']],['home-view','bind','copy'])
        self.success(f.run('prepare','--yes',spec=True))
        added=f.events('transfer')[len(transfers):]
        self.assertTrue(added)
        self.assertTrue(all(Path(v['destination']).is_relative_to(f.cfg['nodes'][2]['view_root']) for v in added))
        copies=[v for v in f.events('node-operation')[node_events:] if v['operation']=='begin-view']
        self.assertEqual([v['rank'] for v in copies],[2])
        size=f.spec['recipe']['model']['snapshot_manifest']['total_bytes']
        self.assertEqual({rank:sum(v['bytes'] for v in f.events('verification-read') if v['rank']==rank)
                          for rank in range(3)},{0:0,1:0,2:size})
        bad=next(v for v in Store(f.state).views(spec_id=f.spec['spec_id']) if v['node_id']=='node-1')
        (Path(bad['path'])/'weights.bin').write_bytes(b'corrupt weights')
        self.recipe_variant(f)
        transfers=f.events('transfer')
        self.failure(f.run('prepare','--yes',spec=True),'failed verification')
        self.assertEqual(f.events('transfer'),transfers)
        self.assertEqual(Store(f.state).views(spec_id=f.spec['spec_id']),[])

    def test_speculative_combined_budget_and_interrupted_preparation(self):
        f=self.speculative_fixture(draft_home=0)
        limit=max(m['snapshot_manifest']['total_bytes'] for m in
                  [f.spec['recipe']['model'],*f.spec['recipe']['required_snapshots'].values()])
        f.env['PULSAR_HOT_BUDGET_BYTES']=str(limit)
        before=len([e for e in f.events('node-operation') if e['operation']=='begin-view'])
        self.failure(f.run('prepare','--yes',spec=True),'combined')
        self.assertEqual(len([e for e in f.events('node-operation') if e['operation']=='begin-view']),before)
        self.assertEqual(Store(f.state).views(spec_id=f.spec['spec_id']),[])
        f.env['PULSAR_HOT_BUDGET_BYTES']=str(32*1024**2)
        f.cfg['node_fault']={'operation':'begin-view','rank':1,'after':True,
            'manifest_id':f.spec['recipe']['required_snapshots']['draft']['snapshot_manifest']['manifest_id']};f.save()
        self.failure(f.run('prepare','--yes',spec=True))
        self.assertEqual(len(Store(f.state).views(spec_id=f.spec['spec_id'])),2)
        target_transfers=f.events('transfer')
        self.assertTrue(target_transfers)
        target_sources={event['source'] for event in target_transfers}
        node_state=Store(Path(f.cfg['nodes'][1]['view_root'])/'.pulsar-node')
        pending=node_state.records('transactions')
        self.assertEqual(len(pending),1)
        stage=pending[0]['stage']
        self.failure(f.run('info',spec=True),'snapshot')
        f.cfg.pop('node_fault');f.save()
        self.success(f.run('prepare','--yes',spec=True))
        self.assertEqual(node_state.records('transactions'),[])
        self.assertFalse(Path(stage).exists())
        self.assertEqual([event for event in f.events('transfer') if event['source'] in target_sources],target_transfers)
        self.assertGreater(len(f.events('transfer')),len(target_transfers))
        self.assertEqual(len(Store(f.state).views(spec_id=f.spec['spec_id'])),4)

    def test_vllm_cannot_enable_flare_access(self):
        f = self.fixture()
        self.acquire_candidate(f)
        self.failure(f.run('prepare', '--plan', '--grant-flare-access', spec=True), 'requires a Flare recipe')
        self.assertEqual(f.events('transfer'), [])
        self.assertFalse(any('flare' in event['operation'] for event in f.events('node-operation')))

    def test_prepare_resumes_after_one_file_arrives(self):
        f = self.fixture(2)
        self.acquire_candidate(f, nodes=2)
        f.cfg['fail_after_delivering'] = 'config.json'
        f.save()
        self.failure(f.run('prepare', '--yes', spec=True), 'no all-rank readiness')
        store = Store(Path(f.cfg['nodes'][1]['view_root']) / '.pulsar-node')
        transaction, = store.records('transactions')
        staged = Path(transaction['path']) / 'config.json'
        inode = staged.stat().st_ino
        self.assertEqual([e['name'] for e in f.events('delivered')], ['config.json'])
        transfer = f.events('transfer')[-1]
        self.assertIn('--inplace', transfer['options'])
        self.assertIn('--ignore-existing', transfer['options'])
        self.assertFalse(any(option.startswith('--chmod=') for option in transfer['options']))
        del f.cfg['fail_after_delivering']
        f.save()
        plan = self.success(f.run('prepare', '--plan', spec=True))
        self.assertEqual(plan['actions'][1]['remaining_bytes'], len(b'synthetic weights'))
        self.assertTrue(all('flare_access' not in action for action in plan['actions']))
        from model_library.render import preparation_estimate
        _, nodes = preparation_estimate([plan])
        self.assertEqual((nodes['node-1']['new_copy'], nodes['node-1']['existing']),
                         (len(b'synthetic weights'), staged.stat().st_size))
        self.success(f.run('prepare', '--yes', spec=True))
        self.assertEqual(store.records('transactions'), [])
        view, = store.views()
        self.assertEqual((Path(view['path']) / 'config.json').stat().st_ino, inode)
        self.assertEqual([e['name'] for e in f.events('delivered')], ['config.json', 'weights.bin'])

    def test_prepare_reuses_verified_copies_and_hashes_new_destinations(self):
        for home in (0, 2):
            with self.subTest(home=home), tempfile.TemporaryDirectory(dir=self.root) as temp:
                f = Fixture(Path(temp), 3)
                self.acquire_candidate(f, nodes=3, home=home)
                f.cfg['trace_verification'] = True; f.save()
                size = f.spec['recipe']['model']['snapshot_manifest']['total_bytes']
                for attempt in range(2):
                    before = len(f.events('verification-read'))
                    self.success(f.run('prepare', '--yes', spec=True))
                    reads = f.events('verification-read')[before:]
                    self.assertEqual({rank: sum(r['bytes'] for r in reads if r['rank'] == rank)
                                      for rank in range(3)},
                                     {rank: size if attempt == 0 and rank != home else 0
                                      for rank in range(3)})
                    self.assertEqual(list((f.root / 'tmp').iterdir()), [])
                before = len(f.events('verification-read'))
                self.success(f.run('info', '--full', spec=True))
                self.assertEqual(sum(r['bytes'] for r in f.events('verification-read')[before:]), 3 * size)

    def test_explicit_full_preparation_hashes_every_reused_copy_once(self):
        f=self.fixture(nodes=2)
        self.acquire_candidate(f,nodes=2)
        self.success(f.run('prepare','--yes',spec=True))
        f.cfg['trace_verification']=True;f.save()
        self.success(f.run('prepare','--full','--yes',spec=True))
        size=f.spec['recipe']['model']['snapshot_manifest']['total_bytes']
        reads=f.events('verification-read')
        self.assertEqual({rank:sum(row['bytes'] for row in reads if row['rank']==rank)
                          for rank in range(2)},{0:size,1:size})
        self.success(f.run('prepare','--yes',spec=True))
        self.assertEqual(f.events('verification-read'),reads)

    def test_speculative_prepare_reuses_planning_and_final_set_verification(self):
        f = self.speculative_fixture(nodes=3, draft_home=2)
        f.cfg['trace_verification'] = True; f.save()
        store = Store(f.state)
        for home in store.records('homes'):
            home['verified_at'] = '2000-01-01T00:00:00Z'
            store.put('homes', home['snapshot_manifest_id'], home)
        self.success(f.run('prepare', '--yes', spec=True))
        size = sum(model['snapshot_manifest']['total_bytes'] for model in
                   [f.spec['recipe']['model'], *f.spec['recipe']['required_snapshots'].values()])
        reads = f.events('verification-read')
        self.assertEqual({rank: sum(r['bytes'] for r in reads if r['rank'] == rank)
                          for rank in range(3)},
                         {rank: sum(model['snapshot_manifest']['total_bytes'] for model in
                                    [f.spec['recipe']['model'], *f.spec['recipe']['required_snapshots'].values()]
                                    if store.home(model['snapshot_manifest']['manifest_id'])['node_id']
                                    != f.cfg['nodes'][rank]['node_id']) for rank in range(3)})
        self.assertEqual(list((f.root / 'tmp').iterdir()), [])
        self.assertTrue(all(home['verified_at'] == '2000-01-01T00:00:00Z'
                            for home in store.records('homes')))

    def test_registered_acquisition_reuses_verification_and_hashes_invalidated_stamp(self):
        f=self.fixture(nodes=2)
        acquired=self.acquire_candidate(f,nodes=2)
        store=Store(f.state)
        home=store.home(acquired['manifest']['manifest_id'])
        home['verified_at']='2000-01-01T00:00:00Z'
        store.put('homes',home['snapshot_manifest_id'],home)
        f.cfg['trace_verification']=True;f.save()
        before_sources=len([e for e in f.events('node-operation') if e['operation']=='source-verify'])
        for use_spec in (True,False):
            args=[] if use_spec else ['--model-id',f.cfg['model_id'],'--model-commit',f.cfg['revision']]
            reused=self.success(f.run('acquire',*args,'--yes',spec=use_spec))
            self.assertEqual(reused['home']['verification']['method'],'metadata')
            self.assertEqual(reused['home']['verified_at'],home['verified_at'])
        self.assertEqual(f.events('verification-read'),[])
        self.assertEqual(len([e for e in f.events('node-operation') if e['operation']=='source-verify']),before_sources)
        path=Path(home['path'])/'weights.bin';observed=path.stat()
        os.utime(path,ns=(observed.st_atime_ns,observed.st_mtime_ns+1_000_000))
        refreshed=self.success(f.run('acquire','--yes',spec=True))
        self.assertEqual(sum(e['bytes'] for e in f.events('verification-read')),acquired['manifest']['total_bytes'])
        self.assertNotEqual(refreshed['home']['verified_at'],home['verified_at'])
        before=len(f.events('verification-read'))
        self.success(f.run('acquire','--yes',spec=True))
        self.assertEqual(len(f.events('verification-read')),before)
        store.remove('homes',home['snapshot_manifest_id'])
        self.success(f.run('acquire','--yes',spec=True))
        self.assertEqual(sum(e['bytes'] for e in f.events('verification-read')[before:]),acquired['manifest']['total_bytes'])
        self.assertEqual(len(f.events('download')),1)

    def test_prepare_final_barrier_rejects_changed_published_copy(self):
        f = self.fixture(3)
        self.acquire_candidate(f, nodes=3)
        f.cfg['node_mutation'] = {'operation': 'publish-view', 'rank': 1}; f.save()
        self.failure(f.run('prepare', '--yes', spec=True), 'SHA-256')
        self.assertEqual(Store(f.state).views(spec_id=f.spec['spec_id']), [])
        self.assertEqual(list((f.root / 'tmp').iterdir()), [])

    def test_speculative_home_removal_without_archive_selects_one_snapshot(self):
        f = self.speculative_fixture(draft_home=1)
        self.catalog(f)
        f.env["PULSAR_COLD_ROOT"] = ""
        store = Store(f.state)
        target = f.spec["recipe"]["model"]["snapshot_manifest"]["manifest_id"]
        draft = f.spec["recipe"]["required_snapshots"]["draft"]["snapshot_manifest"]["manifest_id"]
        homes = {key: Path(store.home(key)["path"]) for key in (target, draft)}
        self.failure(f.run("remove", "--yes", spec=True), "--snapshot")
        self.assertTrue(all(path.exists() for path in homes.values()))
        plan = self.success(f.run("remove", "--snapshot", "draft", "--plan", spec=True))
        self.assertEqual(plan["snapshot_manifest_id"], draft)
        self.assertTrue(plan["eligible"])
        self.success(f.run("remove", "--snapshot", "draft", "--yes", spec=True))
        self.assertFalse(homes[draft].exists())
        self.assertIsNone(store.home(draft))
        self.assertTrue(homes[target].exists())
        self.assertIsNotNone(store.home(target))
        self.success(f.run("remove", "--snapshot", "target", "--yes", spec=True))
        self.assertFalse(homes[target].exists())
        self.assertEqual(store.records("homes"), [])
        self.assertFalse(any(e["operation"].startswith("archive-") for e in f.events("node-operation")))

    def test_speculative_preparation_retention_and_archive_coverage(self):
        f=self.speculative_fixture(draft_home=1)
        self.failure(f.run('archive','create','--yes',spec=True),'--snapshot')
        self.success(f.run('prepare','--yes',spec=True))
        prepared=self.success(f.run('info','--full',spec=True))
        self.assertEqual(set(prepared['snapshots']),{'target','draft'})
        from scripts.container_runtime import prepared_snapshots
        prepared_snapshots(f.spec,prepared,f.topology['topology_id'])
        views=Store(f.state).views(spec_id=f.spec['spec_id'])
        self.assertEqual(len(views),4)
        self.assertEqual(len({(v['node_id'],v['path']) for v in views}),4)
        self.success(f.run('pin','--yes',spec=True))
        self.assertTrue(all(v['pinned'] for v in Store(f.state).views(spec_id=f.spec['spec_id'])))
        self.failure(f.run('purge','--yes',spec=True),'pinned')
        self.success(f.run('unpin','--yes',spec=True))
        draft_view=next(v for v in views if v['snapshot_manifest_id']==f.spec['recipe']['required_snapshots']['draft']['snapshot_manifest']['manifest_id'])
        rank=next(n for n in f.cfg['nodes'] if n['node_id']==draft_view['node_id'])
        rank['containers']=[{'Id':'stopped-draft','State':{'Running':False},'Config':{'Labels':{}},'Mounts':[{'Source':draft_view['path']}]}];f.save()
        self.failure(f.run('purge','--yes',spec=True),'container')
        rank['containers']=[];f.save()
        self.success(f.run('archive','create','--snapshot','target','--yes',spec=True))
        self.failure(f.run('archive','verify',spec=True),'draft')
        self.success(f.run('archive','create','--snapshot','draft','--yes',spec=True))
        proof=self.success(f.run('archive','verify',spec=True))
        self.assertEqual(set(proof['snapshots']),{'target','draft'})
        observed=self.success(f.run('check','--full',spec=True))['observation']
        self.assertEqual(set(observed['snapshots']),{'target','draft'})
        self.assertEqual(observed['local_state'],'ready')
        self.assertEqual(observed['archive_state'],'verified')
        self.success(f.run('purge','--yes',spec=True))
        self.assertEqual(Store(f.state).views(spec_id=f.spec['spec_id']),[])
        self.assertEqual(len(Store(f.state).records('homes')),2)
        self.success(f.run('remove','--snapshot','draft','--yes',spec=True))
        self.assertIsNotNone(Store(f.state).home(f.spec['recipe']['model']['snapshot_manifest']['manifest_id']))
        self.success(f.run('restore','--snapshot','draft','--node','1','--yes',spec=True))
        self.assertEqual(len(Store(f.state).records('homes')),2)

    def test_fixture_refuses_external_data_before_node_execution(self):
        f = self.fixture()
        with patch.dict("os.environ", f.env):
            for path in ("/var/tmp/pulsar-hot", str(ROOT / ".model-library"), "/outside-model-data"):
                with self.assertRaisesRegex(RuntimeError, "outside temporary root"):
                    contained(path)
                with self.assertRaises(RuntimeError):
                    node_request({"path": path}, f.cfg, f.cfg["nodes"][0])

    def test_fixture_python3_refuses_what_contained_refuses(self):
        # The python3 on the fixture's PATH is a shell fast path in front of the
        # full Python double; every argument gets the check of contained().
        f = self.fixture()
        inside = f.root / "inside"; inside.mkdir()
        (f.root / "link").symlink_to("/etc")
        def python3(*paths):
            return subprocess.run([str(f.root / "bin/python3"), "-c", "import sys; print(sys.argv[1:])", *paths],
                                  env=f.env, cwd=f.repo, text=True, capture_output=True, timeout=60)
        for path in ("/outside-model-data", f"{inside}/../../etc", str(f.root / "link/passwd"), "/" + str(inside)):
            with self.subTest(refused=path):
                result = python3(str(inside), path)
                self.assertEqual((result.returncode, result.stdout), (1, ""))
                self.assertIn("fixture refused data path outside temporary root: " + path, result.stderr)
        for path in (str(inside), f"{inside}/", f"{f.root}//inside", f"{inside}/./model"):
            with self.subTest(accepted=path):
                result = python3(path)
                self.assertEqual((result.returncode, result.stdout), (0, repr([path]) + "\n"), result.stderr)
        # A contained call runs the real interpreter directly; a refusal is the double's.
        (f.root / "doubles/python3").write_text("#!/bin/sh\nexit 99\n")
        self.assertEqual(python3(str(inside)).returncode, 0)
        self.assertEqual(python3("/outside-model-data").returncode, 99)

    def catalog(self, fixture):
        # A synthetic catalog fixture exercises retention without metadata gates.
        # This is never published and does not claim physical qualification.
        spec = copy.deepcopy(fixture.spec)
        spec = verify_spec(spec)
        (fixture.repo / "releases" / f"{spec['spec_id']}.json").write_bytes(pretty_json_bytes(spec))

    def test_model_files_is_read_only_and_lists_uncataloged_home_on_three_nodes(self):
        f = self.fixture(nodes=3)
        acquired = self.acquire_candidate(f, nodes=3)
        self.success(f.run("prepare", "--yes", spec=True))
        f.cfg["nodes"][2]["available"] = False
        f.cfg["docker_unavailable_ranks"] = [1]
        f.save()
        before = {path: path.read_bytes() for path in f.state.rglob("*") if path.is_file()}
        downloads = len(f.events("download"))
        document = self.success(f.run("files"))
        self.assertEqual(document["kind"], "pulsar-model-file-inventory")
        self.assertEqual(len(document["nodes"]), 3)
        self.assertEqual(document["nodes"][2]["status"], "unknown")
        entry = next(row for row in document["snapshots"]
                     if row["snapshot_manifest_id"] == acquired["manifest"]["manifest_id"])
        self.assertEqual(entry["catalog_specs"], [])
        self.assertEqual(entry["cleanup_spec_ids"], [])
        by_node = {item["node_id"]: item for item in entry["locations"]}
        self.assertEqual(by_node[f.cfg["nodes"][0]["node_id"]]["state"], "present")
        self.assertEqual(by_node[f.cfg["nodes"][1]["node_id"]]["state"], "present")
        self.assertIsNone(by_node[f.cfg["nodes"][1]["node_id"]]["container_references"])
        self.assertEqual(by_node[f.cfg["nodes"][2]["node_id"]]["state"], "unknown")
        self.assertEqual({path: path.read_bytes() for path in f.state.rglob("*") if path.is_file()}, before)
        self.assertEqual(len(f.events("download")), downloads)

    def test_model_files_discovers_unregistered_home_without_recreating_records(self):
        f = self.fixture()
        acquired = self.acquire_candidate(f)
        shutil.rmtree(f.state)
        document = self.success(f.run("files"))
        entry = document["snapshots"][0]
        self.assertEqual(entry["snapshot_manifest_id"], acquired["manifest"]["manifest_id"])
        self.assertFalse(entry["locations"][0]["registered_home"])
        self.assertEqual(entry["cleanup_spec_ids"], [])
        self.assertFalse(f.state.exists())

    def test_model_files_empty_inspection_does_not_create_model_storage(self):
        f = self.fixture()
        document = self.success(f.run("files"))
        self.assertEqual(document["snapshots"], [])
        self.assertFalse(f.state.exists())
        for node in f.cfg["nodes"]:
            self.assertFalse(Path(node["home_root"]).exists())
            self.assertFalse(Path(node["view_root"]).exists())
        self.failure(f.run("files", "--yes"), "files accepts only --json")

    def test_single_node_full_storage_lifecycle(self):
        f = self.fixture()
        acquired = self.acquire_candidate(f)
        home_path = Path(acquired["home"]["path"])
        prepared = self.success(f.run("prepare", "--yes", spec=True))
        self.assertEqual(prepared["prepared"], 1)
        info = self.success(f.run("info", "--full", spec=True))
        self.assertEqual(info["home_node_id"], "node-0")
        self.assertEqual(len(info["ranks"]), 1)
        self.success(f.run("pin", "--yes", spec=True))
        self.failure(f.run("purge", "--yes", spec=True), "pinned")
        self.assertTrue(home_path.is_dir())
        # Preparing identical pinned bytes must preserve the pin and reuse them.
        self.success(f.run("prepare", "--yes", spec=True))
        self.assertTrue(self.success(f.run("info", spec=True))["ranks"][0]["pinned"])
        self.success(f.run("unpin", "--yes", spec=True))
        self.success(f.run("purge", "--yes", spec=True))
        self.assertTrue(home_path.is_dir())
        archive = self.success(f.run("archive", "create", "--yes", spec=True))
        self.assertTrue(archive["verified"])
        self.success(f.run("archive", "verify", spec=True))
        self.catalog(f)
        self.success(f.run("remove", "--yes", spec=True))
        self.assertFalse(home_path.exists())
        self.assertIsNone(Store(f.state).home(f.spec["recipe"]["model"]["snapshot_manifest"]["manifest_id"]))
        # Restoration uses only the frozen spec and archive; HF is unavailable.
        f.cfg["hub_unavailable"] = True; f.save()
        downloads = len(f.events("download"))
        shutil.rmtree(f.state)
        self.success(f.run("restore", f.spec["spec_id"], "--node", "node-0", "--yes"))
        self.assertEqual(len(f.events("download")), downloads)
        self.assertTrue(home_path.is_dir())
        self.success(f.run("prepare", "--yes", spec=True))
        self.success(f.run("info", "--full", spec=True))
        self.assertFalse(any("receipt" in str(p.relative_to(f.state)) for p in f.state.rglob("*")))

    def test_insufficient_copy_budget_reports_blocker_without_publishing(self):
        f=self.fixture(nodes=2)
        self.acquire_candidate(f,nodes=2)
        f.env['PULSAR_HOT_BUDGET_BYTES']='0'
        result=f.run('prepare','--yes',spec=True)
        self.assertEqual(result.returncode,1,result.stdout+result.stderr)
        plan=json.loads(result.stdout)
        self.assertFalse(plan['eligible'])
        self.assertTrue(any('insufficient copy budget' in item for item in plan['blockers']))
        self.assertEqual(Store(f.state).views(spec_id=f.spec['spec_id']),[])
        self.assertEqual(f.events('transfer'),[])

    def test_preparation_preview_and_budget_inspection_share_allowances(self):
        f = self.fixture(nodes=2)
        self.acquire_candidate(f, nodes=2)
        f.env.update(PULSAR_HOT_RESERVE_BYTES='5', PULSAR_HOT_BUDGET_BYTES='3000')
        before = {p: p.read_bytes() for p in f.state.rglob('*.json')}
        plan = self.success(f.run('prepare', '--plan', spec=True))
        manifest = f.spec['recipe']['model']['snapshot_manifest']
        self.assertEqual(plan['total_bytes'], manifest['total_bytes'])
        self.assertEqual(plan['file_count'], manifest['file_count'])
        f.env.pop('PULSAR_STORAGE_BUDGET_FILE', None)
        result = f.run('budget')
        report = self.success(result)
        self.assertNotIn('warning:', result.stderr)
        for index, node in enumerate(report['nodes']):
            self.assertEqual(node['reserve'], 5)
            self.assertEqual(node['limit'], 3000)
            self.assertEqual(node['path'], f.cfg['nodes'][index]['view_root'])
            self.assertEqual(plan['budgets'][node['node_id']]['reserve'], node['reserve'])
            self.assertEqual(plan['budgets'][node['node_id']]['limit'], node['limit'])
        # The budget is saved in the checkout for the home menu, stamped when it finished.
        saved = json.loads((f.repo / '.pulsar/storage-budget.json').read_text())
        self.assertEqual(saved['nodes'], report['nodes'])
        self.assertEqual(saved['kind'], 'pulsar-saved-storage-budget')
        self.assertIsNotNone(datetime.fromisoformat(saved['saved_at'].replace('Z', '+00:00')).tzinfo)
        self.assertEqual({p: p.read_bytes() for p in f.state.rglob('*.json')}, before)
        self.assertEqual(f.events('transfer'), [])

    def test_reviewed_restore_checks_archive_location_and_destination_before_staging(self):
        from model_library.menu_review import fingerprint

        f = self.fixture(2)
        acquired = self.acquire_candidate(f, nodes=2)
        self.success(f.run("archive", "create", "--yes", spec=True))
        self.success(f.run("remove", "--yes", spec=True))
        args = ("restore", "--node", "node-0")
        plan = self.success(f.run(*args, "--plan", spec=True))
        f.env["_PULSAR_STORAGE_REVIEW"] = fingerprint("restore", f.spec["spec_id"], plan)

        other = self.root / "alternate"
        shutil.copytree(plan["archive_root"], other)
        f.env["PULSAR_COLD_ROOT"] = str(other)
        before = len(f.events("node-operation"))
        self.failure(f.run(*args, "--yes", spec=True), "changed after review")
        f.env["PULSAR_COLD_ROOT"] = plan["archive_root"]
        self.failure(f.run("restore", "--node", "node-1", "--yes", spec=True), "changed after review")
        f.cfg["node_fault"] = dict(operation="space", rank=0)
        f.save()
        self.failure(f.run(*args, "--yes", spec=True), "changed after review")
        self.assertNotIn("begin-home", [event["operation"] for event in f.events("node-operation")[before:]])
        self.assertFalse(Path(acquired["home"]["path"]).exists())
        del f.cfg["node_fault"]
        f.save()
        self.assertEqual(self.success(f.run(*args, "--yes", spec=True))["home"]["node_id"], "node-0")

    def test_reviewed_restore_tracks_the_capacity_result_across_disk_activity(self):
        from model_library.menu_review import fingerprint

        def review(available):
            return fingerprint("restore", "spec", {"total_bytes": 200, "destination_space": available})

        self.assertEqual(review({"available": 200}), review({"available": 280}))
        self.assertNotEqual(review({"available": 200}), review({"available": 199}))
        self.assertNotEqual(review({"available": 199}), review(None))
        self.assertNotEqual(review(None), review({"available": 200}))

    def test_restore_preview_shows_payload_and_optional_space_without_staging(self):
        f = self.fixture(nodes=2)
        acquired = self.acquire_candidate(f, nodes=2)
        shutil.rmtree(acquired['home']['hub_path'])  # Synthetic loss, entirely inside the fixture.
        before = {p: p.read_bytes() for p in f.state.rglob('*.json')}
        count = len(f.events('node-operation'))
        plan = self.success(f.run('restore', '--node', 'node-1', '--plan', spec=True))
        manifest = f.spec['recipe']['model']['snapshot_manifest']
        self.assertEqual(plan['total_bytes'], manifest['total_bytes'])
        self.assertEqual(plan['file_count'], manifest['file_count'])
        self.assertEqual(plan['destination_root'], f.cfg['nodes'][1]['home_root'])
        self.assertIsInstance(plan['destination_space']['available'], int)
        self.assertTrue({event['operation'] for event in f.events('node-operation')[count:]} <= {'find-source', 'path-state', 'roots', 'space'})
        f.cfg['node_fault'] = dict(operation='space', rank=1); f.save()
        plan = self.success(f.run('restore', '--node', 'node-1', '--plan', spec=True))
        self.assertIsNone(plan['destination_space'])
        self.assertEqual({p: p.read_bytes() for p in f.state.rglob('*.json')}, before)
        self.assertEqual(f.events('transfer'), [])

    def test_restore_skips_the_full_archive_audit_and_still_refuses_damaged_contents(self):
        from model_library.local import location
        f = self.fixture(nodes=2)
        acquired = self.acquire_candidate(f, nodes=2)
        manifest = f.spec['recipe']['model']['snapshot_manifest']
        self.success(f.run('archive', 'create', '--yes', spec=True))
        archive = payload(location(f.archive, manifest, archive=True), manifest)
        largest = max(manifest['files'], key=lambda item: item['size'])
        damaged = archive / largest['path']
        original = damaged.read_bytes()
        shutil.rmtree(acquired['home']['hub_path'])  # Synthetic loss, entirely inside the fixture.
        recorded = Store(f.state).home(manifest['manifest_id'])

        def operations(since):
            return [event['operation'] for event in f.events('node-operation')[since:]]

        # Same size, different bytes: the inspection passes, then the local copy
        # or the new home's pre-publication hash refuses; no home is published.
        damaged.chmod(0o644)
        damaged.write_bytes(bytes(b ^ 0xFF for b in original))
        for node, failure in (('node-0', 'restore copy failed'), ('node-1', 'restore publication failed')):
            with self.subTest(node=node):
                since = len(f.events('node-operation'))
                result = f.run('restore', '--node', node, '--yes', spec=True)
                self.failure(result, failure)
                self.assertIn('./pulsar model archive verify ', result.stderr)
                self.assertIn('archive-inspect', operations(since))
                self.assertNotIn('archive-verify', operations(since))
                self.assertEqual(Store(f.state).home(manifest['manifest_id']), recorded)
                for each in f.cfg['nodes']:
                    hub = Path(each['home_root']) / 'pulsar-homes' / manifest['manifest_id']
                    self.assertFalse(hub.exists())

        # A missing file fails the inspection before any staging.
        damaged.unlink()
        since = len(f.events('node-operation'))
        result = f.run('restore', '--node', 'node-1', '--yes', spec=True)
        self.failure(result, "does not match the spec's manifest; nothing was restored")
        self.assertNotIn('begin-home', operations(since))

        # Restored contents: one inspection, no full audit, a verified home.
        damaged.write_bytes(original)
        since = len(f.events('node-operation'))
        restored = self.success(f.run('restore', '--node', 'node-1', '--yes', spec=True))
        self.assertEqual(restored['home']['node_id'], 'node-1')
        self.assertIn('archive-inspect', operations(since))
        self.assertNotIn('archive-verify', operations(since))
        verify_tree(Store(f.state).home(manifest['manifest_id'])['path'], manifest)

    def test_copies_to_another_node_leave_full_hashing_to_publication(self):
        from model_library.local import location
        f = self.fixture(nodes=2)
        acquired = self.acquire_candidate(f, nodes=2, home=1)
        manifest = f.spec['recipe']['model']['snapshot_manifest']
        name = max(manifest['files'], key=lambda item: item['size'])['path']

        def copy_operations(since, begin, publish):
            ops = [event['operation'] for event in f.events('node-operation')[since:]]
            return ops[ops.index(begin):ops.index(publish)]

        def damaged_copy(args, refusal):
            f.cfg['transfer_corrupt'] = name; f.save()
            result = f.run(*args, spec=True)
            del f.cfg['transfer_corrupt']; f.save()
            self.failure(result, refusal)
            self.assertIn('SHA-256', result.stderr)

        # Archive of a home on node-1: the transfer checks the file list and
        # sizes; publish-archive alone hashes the received bytes.
        archive = location(f.archive, manifest, archive=True)
        damaged_copy(('archive', 'create', '--yes'), 'archive was not published')
        self.assertFalse(archive.exists())
        since = len(f.events('node-operation'))
        self.success(f.run('archive', 'create', '--yes', spec=True))
        between = copy_operations(since, 'begin-archive', 'publish-archive')
        self.assertIn('inspect', between)
        self.assertNotIn('verify', between)
        verify_tree(payload(archive, manifest), manifest)

        # Move from node-1 to node-0: the same, and the original home stays.
        damaged_copy(('move', '--node', 'node-0', '--yes'), 'new home was not published')
        self.assertEqual(Store(f.state).home(manifest['manifest_id'])['node_id'], 'node-1')
        self.assertTrue(Path(acquired['home']['path']).is_dir())
        since = len(f.events('node-operation'))
        moved = self.success(f.run('move', '--node', 'node-0', '--yes', spec=True))
        between = copy_operations(since, 'begin-home', 'publish-home')
        self.assertIn('inspect', between)
        self.assertNotIn('verify', between)
        self.assertEqual(moved['home']['node_id'], 'node-0')

        # Restore to node-1 from the archive after losing the home.
        shutil.rmtree(moved['home']['hub_path'])  # Synthetic loss, entirely inside the fixture.
        damaged_copy(('restore', '--node', 'node-1', '--yes'), 'restore publication failed')
        since = len(f.events('node-operation'))
        restored = self.success(f.run('restore', '--node', 'node-1', '--yes', spec=True))
        between = copy_operations(since, 'begin-home', 'publish-home')
        self.assertIn('inspect', between)
        self.assertNotIn('verify', between)
        verify_tree(Store(f.state).home(manifest['manifest_id'])['path'], manifest)
        self.assertEqual(restored['home']['node_id'], 'node-1')

    def test_restore_without_an_archive_says_it_is_missing_not_mismatched(self):
        f = self.fixture(nodes=2)
        acquired = self.acquire_candidate(f, nodes=2)
        shutil.rmtree(acquired['home']['hub_path'])  # Synthetic loss; no archive was ever created.
        result = f.run('restore', '--node', 'node-1', '--yes', spec=True)
        self.failure(result, 'no archive of the model files in ')
        self.assertIn('; nothing was restored. Next: ./pulsar model acquire ', result.stderr)
        # The suggestion selects the same candidate: its ID and --spec-file.
        self.assertIn(f"./pulsar model acquire {f.spec['spec_id']} --spec-file {f.spec_path} --node ", result.stderr)
        self.assertNotIn('does not match', result.stderr)
        self.assertEqual(f.events('transfer'), [])

    def test_two_nodes_with_remote_home(self):
        f = self.fixture(nodes=2)
        acquired = self.acquire_candidate(f, nodes=2, home=1)
        self.assertEqual(acquired["home"]["node_id"], "node-1")
        self.success(f.run("prepare", "--yes", spec=True))
        info = self.success(f.run("info", "--full", spec=True))
        self.assertEqual([r["node_id"] for r in info["ranks"]], ["node-0", "node-1"])
        self.assertTrue(info["ranks"][1]["is_home_view"])
        self.assertNotEqual(info["ranks"][0]["path"], info["ranks"][1]["path"])
        self.assertTrue(f.events("transfer"))
        self.success(f.run("archive", "create", "--yes", spec=True))
        self.success(f.run("archive", "verify", spec=True))
        self.success(f.run("purge", "--yes", spec=True))
        self.success(f.run("remove", "--yes", spec=True))
        f.cfg["hub_unavailable"] = True; f.save()
        self.success(f.run("restore", "--node", "node-1", "--yes", spec=True))
        self.success(f.run("prepare", "--yes", spec=True))

    def test_selected_quiet_pair_retains_controller_home_and_pinned_history(self):
        from release_spec.serving import freeze
        f = self.fixture(nodes=3)
        f.cfg['files']['dflash/config.json'] = {'data': base64.b64encode(b'{"model_type":"synthetic-draft"}').decode(), 'lfs': False}
        f.save()
        self.acquire_candidate(f, nodes=2, home=0)
        recipe = copy.deepcopy(f.spec['recipe'])
        manifest = recipe['model'].pop('snapshot_manifest')
        recipe['required_snapshots'] = {}
        recipe['engine_args'] += ['--speculative-config', '{"model":"pulsar-snapshot:target/dflash","method":"dflash"}']
        f.spec = freeze({'schema_version': 2, 'kind': 'pulsar-recipe-draft', 'source': f.spec['source'], 'recipe': recipe}, {'target': manifest})
        f.spec_path.write_bytes(pretty_json_bytes(f.spec))
        self.success(f.run('prepare', '--yes', spec=True))
        self.success(f.run('pin', '--yes', spec=True))
        before = copy.deepcopy(Store(f.state).views(spec_id=f.spec['spec_id']))
        content = {row['path']: {str(path.relative_to(row['path'])): (path.read_bytes(), path.stat().st_ino)
                   for path in Path(row['path']).rglob('*') if path.is_file()} for row in before}
        home = Store(f.state).home(manifest['manifest_id'])
        selection = ','.join(f.cfg['nodes'][index]['node_id'] for index in (2, 1))
        plan = self.success(f.run('prepare', '--placement-nodes', selection, '--plan', spec=True))
        actions = plan['snapshots'][0]['actions']
        self.assertEqual([row['action'] for row in actions], ['copy', 'reuse'])
        self.success(f.run('prepare', '--placement-nodes', selection, '--yes', spec=True))
        f.cfg['trace_verification'] = True
        f.save()
        result = self.success(f.run('info', '--placement-nodes', selection, '--full', spec=True))
        target = result['snapshots']['target']
        self.assertEqual([row['node_id'] for row in target['ranks']], [f.cfg['nodes'][index]['node_id'] for index in (2, 1)])
        self.assertEqual(target['home_node_id'], home['node_id'])
        self.assertEqual(result['topology_id'], f.topology['topology_id'])
        self.assertEqual(sum(row['bytes'] for row in f.events('verification-read')), 3*manifest['total_bytes'])
        after = Store(f.state).views(spec_id=f.spec['spec_id'])
        for old in before:
            current = next(row for row in after if row['node_id'] == old['node_id'])
            for field in ('path', 'hub_path', 'rank', 'pinned', 'is_home_view', 'snapshot_manifest_id'):
                self.assertEqual(current[field], old[field])
            self.assertEqual({str(path.relative_to(old['path'])): (path.read_bytes(), path.stat().st_ino)
                             for path in Path(old['path']).rglob('*') if path.is_file()}, content[old['path']])

    def test_selection_rejects_wrong_count_and_duplicate_nodes_before_prepare(self):
        f = self.fixture(nodes=3)
        self.acquire_candidate(f, nodes=2)
        ids = [node['node_id'] for node in f.cfg['nodes']]
        before = len(f.events('node-operation'))
        for selected in (ids[1], ids[1]+','+ids[1], ids[1]+',missing', ids[1]+','+ids[2]+','):
            self.failure(f.run('prepare', '--placement-nodes', selected, '--yes', spec=True))
        self.assertEqual(len(f.events('node-operation')), before)

    def test_source_plan_is_not_acquisition_and_execution_requires_exact_commit(self):
        f = self.fixture(nodes=2)
        plan = self.success(f.run("acquire", "--model-id", f.cfg["model_id"], "--revision", "main", "--plan"))
        self.assertEqual(plan["snapshot_revision"], f.cfg["revision"])
        self.assertFalse(f.events("download"))
        self.assertEqual(Store(f.state).records("homes"), [])
        self.failure(f.run("acquire", "--model-id", f.cfg["model_id"], "--revision", "main", "--yes"), "exact commit")
        self.failure(f.run("acquire", "--model-id", f.cfg["model_id"], "--revision", f.cfg["revision"]), "requires --yes")
        self.assertFalse(f.events("download"))

    def test_reviewed_registration_never_downloads_if_the_original_disappears(self):
        from model_library.menu_review import fingerprint

        f = self.fixture(2)
        self.acquire_candidate(f, nodes=2)
        args = ("acquire", "--node", "node-0")
        reuse = self.success(f.run(*args, "--plan", spec=True))
        review = fingerprint("register", f.spec["spec_id"], reuse)
        f.env["_PULSAR_STORAGE_REVIEW"] = review
        self.assertTrue(self.success(f.run(*args, "--yes", spec=True))["reused"])
        del f.env["_PULSAR_STORAGE_REVIEW"]
        self.success(f.run("remove", "--yes", spec=True))
        f.cfg["hub_unavailable"] = True
        f.save()
        f.env["_PULSAR_STORAGE_REVIEW"] = "reuse:preview"
        self.failure(f.run(*args, "--plan", spec=True), "Nothing was downloaded")
        f.env["_PULSAR_STORAGE_REVIEW"] = review
        self.failure(f.run(*args, "--yes", spec=True), "Nothing was downloaded")
        self.assertEqual(len(f.events("download")), 1)
        self.assertFalse(Path(reuse["home"]["path"]).exists())

    def test_a_reviewed_download_cannot_change_machines_even_at_the_same_commit(self):
        from model_library.menu_review import fingerprint

        f = self.fixture(2)
        args = ("acquire", "--model-id", f.cfg["model_id"], "--revision", f.cfg["revision"])
        plan = self.success(f.run(*args, "--node", "node-1", "--plan"))
        f.env["_PULSAR_STORAGE_REVIEW"] = fingerprint("acquire", "", plan)
        self.failure(f.run(*args, "--node", "node-0", "--yes"), "changed after review")
        self.assertFalse(f.events("download"))
        result = self.success(f.run(*args, "--node", "node-1", "--yes"))
        self.assertEqual(result["home"]["node_id"], "node-1")
        self.assertEqual(len(f.events("download")), 1)

    def test_verified_reuse_does_not_download_again(self):
        f = self.fixture(nodes=2)
        first = self.acquire_candidate(f, nodes=2, home=1)
        self.assertEqual(len(f.events("download")), 1)
        again = self.success(f.run("acquire", "--node", "node-1", "--yes", spec=True))
        self.assertEqual(again["home"]["path"], first["home"]["path"])
        self.assertEqual(len(f.events("download")), 1)
        self.failure(f.run("acquire", "--node", "node-0", "--yes", spec=True), "explicit move")
        self.assertEqual(len(f.events("download")), 1)

    def test_missing_or_changed_bytes_never_trigger_download_fallback(self):
        f = self.fixture()
        acquired = self.acquire_candidate(f)
        self.success(f.run("prepare", "--yes", spec=True))
        path = Path(acquired["home"]["path"])
        (path / "unexpected").write_bytes(b"extra")
        count = len(f.events("download"))
        self.failure(f.run("info", spec=True))
        self.failure(f.run("prepare", "--yes", spec=True))
        self.assertEqual(len(f.events("download")), count)
        (path / "unexpected").unlink()
        (path / "weights.bin").unlink()
        self.failure(f.run("info", "--full", spec=True))
        self.assertEqual(len(f.events("download")), count)

    def test_unreachable_node_blocks_acquisition_and_destructive_actions(self):
        f = self.fixture(nodes=2)
        f.cfg["nodes"][1]["available"] = False; f.save()
        self.failure(f.acquire())
        self.assertFalse(f.events("download"))
        f.cfg["nodes"][1]["available"] = True; f.save()
        acquired = self.acquire_candidate(f, nodes=2)
        self.success(f.run("prepare", "--yes", spec=True))
        f.cfg["nodes"][1]["available"] = False; f.save()
        self.failure(f.run("purge", "--yes", spec=True))
        self.failure(f.run("remove", "--yes", "--discard-unpromoted", spec=True))
        self.assertTrue(Path(acquired["home"]["path"]).exists())

    def test_stopped_container_reference_blocks_purge(self):
        f = self.fixture()
        self.acquire_candidate(f)
        self.success(f.run("prepare", "--yes", spec=True))
        info = self.success(f.run("info", spec=True))
        f.cfg["nodes"][0]["containers"] = [{"Id": "synthetic-stopped-container", "State": {"Running": False},
            "Mounts": [{"Source": info["ranks"][0]["hub_path"]}], "Config": {"Labels": {}}}]
        f.save()
        self.failure(f.run("purge", "--yes", spec=True), "container")
        self.assertEqual(len(Store(f.state).views(spec_id=f.spec["spec_id"])), 1)

    def test_catalog_home_removal_needs_confirmation_but_no_archive(self):
        for setting in ("unconfigured", "disabled", "unavailable"):
            with self.subTest(archive=setting):
                f = Fixture(self.root / setting)
                acquired = self.acquire_candidate(f)
                self.catalog(f)
                if setting == "unconfigured":
                    f.env.pop("PULSAR_COLD_ROOT", None)
                elif setting == "disabled":
                    f.env["PULSAR_COLD_ROOT"] = ""
                else:
                    # An unusable root must not be probed or gate removal.
                    unavailable = f.root / "not-a-directory"
                    unavailable.write_text("unavailable archive")
                    f.env["PULSAR_COLD_ROOT"] = str(unavailable)
                home = Path(acquired["home"]["path"])
                plan = self.success(f.run("remove", "--plan", spec=True))
                self.assertTrue(plan["eligible"])
                self.assertTrue(home.exists())
                self.failure(f.run("remove", spec=True), "requires --yes")
                self.assertTrue(home.exists())
                self.success(f.run("remove", "--yes", spec=True))
                self.assertFalse(home.exists())
                self.assertEqual(Store(f.state).records("homes"), [])
                self.assertTrue((f.repo / "releases" / (f.spec["spec_id"] + ".json")).exists())
                self.assertFalse(any(e["operation"].startswith("archive-") for e in f.events("node-operation")))

    def test_corrupt_archive_is_untouched_by_home_removal_and_cannot_be_deleted(self):
        f = self.fixture()
        acquired = self.acquire_candidate(f)
        self.success(f.run("archive", "create", "--yes", spec=True))
        self.catalog(f)
        archive_file = next(f.archive.rglob("weights.bin")); archive_file.write_bytes(b"corrupt")
        self.failure(f.run("archive", "verify", spec=True))
        before = {p.relative_to(f.archive): p.read_bytes() for p in f.archive.rglob("*") if p.is_file()}
        prior_events = len(f.events("node-operation"))
        self.success(f.run("remove", "--yes", "--discard-unpromoted", spec=True))
        self.assertFalse(Path(acquired["home"]["path"]).exists())
        self.assertFalse(any(e["operation"].startswith("archive-")
                             for e in f.events("node-operation")[prior_events:]))
        self.failure(f.run("archive", "delete", "--yes", spec=True))
        self.assertEqual({p.relative_to(f.archive): p.read_bytes() for p in f.archive.rglob("*") if p.is_file()}, before)

    def test_unarchived_home_removal_preserves_container_and_dependency_guards(self):
        f = self.fixture()
        acquired = self.acquire_candidate(f)
        self.catalog(f)
        home = Path(acquired["home"]["path"])
        self.success(f.run("prepare", "--yes", spec=True))
        self.success(f.run("pin", "--yes", spec=True))
        self.failure(f.run("remove", "--yes", spec=True), "prepared copies")
        self.failure(f.run("purge", "--yes", spec=True), "pinned")
        self.success(f.run("unpin", "--yes", spec=True))
        self.success(f.run("purge", "--yes", spec=True))
        f.cfg["nodes"][0]["containers"] = [{"Id": "stopped-home-user", "State": {"Running": False},
            "Mounts": [{"Source": str(home)}], "Config": {"Labels": {}}}]
        f.save()
        self.failure(f.run("remove", "--yes", spec=True), "container")
        self.assertTrue(home.exists())
        f.cfg["nodes"][0]["containers"] = []; f.save()
        self.success(f.run("remove", "--yes", spec=True))
        self.assertFalse(home.exists())

    def test_archive_verify_is_read_only(self):
        f = self.fixture()
        self.acquire_candidate(f)
        self.success(f.run("archive", "create", "--yes", spec=True))
        manifest_id = f.spec["recipe"]["model"]["snapshot_manifest"]["manifest_id"]
        store = Store(f.state)
        store.remove("archives", manifest_id)
        before = sorted(path.relative_to(f.state) for path in f.state.rglob("*"))
        verified = self.success(f.run("archive", "verify", spec=True))
        after = sorted(path.relative_to(f.state) for path in f.state.rglob("*"))
        self.assertTrue(verified["verified"])
        self.assertEqual(after, before)
        self.assertIsNone(Store(f.state).get("archives", manifest_id))

    def test_lab_removal_requires_yes_without_a_discard_flag(self):
        f = self.fixture()
        acquired = self.acquire_candidate(f)
        self.failure(f.run("remove", spec=True), "requires --yes")
        self.success(f.run("remove", "--yes", spec=True))
        self.assertFalse(Path(acquired["home"]["path"]).exists())
        self.assertTrue(f.spec_path.exists())

    def test_unarchived_lab_discard_with_no_archive_configuration(self):
        f = self.fixture()
        acquired = self.acquire_candidate(f)
        f.env["PULSAR_COLD_ROOT"] = ""
        self.success(f.run("remove", "--yes", "--discard-unpromoted", spec=True))
        self.assertFalse(Path(acquired["home"]["path"]).exists())

    def test_check_saves_preparation_and_archive_presence_separately(self):
        f = self.fixture()
        self.acquire_candidate(f)
        unprepared = f.run("check", spec=True)
        self.failure(unprepared)
        before = json.loads(unprepared.stdout)["observation"]
        self.assertNotEqual(before["local_state"], "ready")
        self.success(f.run("prepare", "--yes", spec=True))
        self.success(f.run("archive", "create", "--yes", spec=True))
        observed = self.success(f.run("check", spec=True))["observation"]
        self.assertEqual(observed["local_state"], "ready")
        self.assertEqual(observed["archive_state"], "present")
        saved = Store(f.state).get("observations", f.spec["spec_id"])
        self.assertEqual(saved["local_state"], "ready")
        self.assertIn("checked_at", saved)

    def test_reviewed_move_cannot_switch_from_copying_to_reusing_a_destination(self):
        from model_library.menu_review import fingerprint

        f = self.fixture(2)
        acquired = self.acquire_candidate(f, nodes=2)
        args = ("move", "--node", "node-1")
        plan = self.success(f.run(*args, "--plan", spec=True))
        source = Path(acquired["home"]["hub_path"])
        destination = Path(f.cfg["nodes"][1]["home_root"]) / "pulsar-homes" / plan["snapshot_manifest_id"]
        shutil.copytree(source, destination)
        retry = self.success(f.run(*args, "--plan", spec=True))
        self.assertTrue(retry["destination_present"])
        f.env["_PULSAR_STORAGE_REVIEW"] = fingerprint("move", f.spec["spec_id"], plan)
        self.failure(f.run(*args, "--yes", spec=True), "changed after review")
        self.assertTrue(source.is_dir())
        self.assertTrue(destination.is_dir())
        self.assertEqual(Store(f.state).home(plan["snapshot_manifest_id"])["node_id"], "node-0")

        f.env["_PULSAR_STORAGE_REVIEW"] = fingerprint("move", f.spec["spec_id"], retry)
        self.assertEqual(self.success(f.run(*args, "--yes", spec=True))["home"]["node_id"], "node-1")
        self.assertFalse(source.exists())
        self.assertFalse(f.events("transfer"))

    def test_movement_requires_dependencies_cleared(self):
        f = self.fixture(nodes=2)
        acquired = self.acquire_candidate(f, nodes=2)
        self.success(f.run("prepare", "--yes", spec=True))
        self.failure(f.run("move", "--node", "node-1", "--yes", spec=True))
        self.success(f.run("purge", "--yes", spec=True))
        moved = self.success(f.run("move", "--node", "node-1", "--yes", spec=True))
        self.assertEqual(moved["home"]["node_id"], "node-1")
        self.assertFalse(Path(acquired["home"]["path"]).exists())
        self.success(f.run("prepare", "--yes", spec=True))

    def test_home_operations_accept_the_hostname_that_output_shows(self):
        f = self.fixture(nodes=2)
        acquired = f.run("acquire", "--model-id", f.cfg["model_id"], "--revision", f.cfg["revision"],
                         "--node", "rank-1", "--manifest-out", f.manifest_path, "--yes")
        self.assertEqual(self.success(acquired)["home"]["node_id"], "node-1")
        self.assertIn("[acquire 1/4] staging on rank-1", acquired.stderr)
        manifest_id = f.candidate(2)["recipe"]["model"]["snapshot_manifest"]["manifest_id"]
        self.success(f.run("archive", "create", "--yes", spec=True))
        moved = self.success(f.run("move", "--node", "rank-0", "--yes", spec=True))
        # Records keep the node_id; the hostname only selected the node.
        self.assertEqual(moved["home"]["node_id"], "node-0")
        self.assertEqual(Store(f.state).home(manifest_id)["node_id"], "node-0")
        self.success(f.run("remove", "--yes", spec=True))
        f.cfg["hub_unavailable"] = True; f.save()
        restored = self.success(f.run("restore", "--node", "rank-1", "--yes", spec=True))
        self.assertEqual(restored["home"]["node_id"], "node-1")
        self.assertEqual(Store(f.state).home(manifest_id)["node_id"], "node-1")
        self.assertEqual(len(f.events("download")), 1)

    def test_a_home_without_a_spec_is_backed_up_removed_and_restored_by_its_manifest(self):
        f = self.fixture(nodes=2)
        acquired = self.success(f.acquire(0))
        manifest_id = acquired["manifest"]["manifest_id"]
        self.success(f.run("archive", "create", "--manifest", f.manifest_path, "--yes"))
        archived = f.archive / "pulsar-snapshots" / manifest_id / "manifest.json"
        self.assertEqual(json.loads(archived.read_text()), acquired["manifest"])
        self.success(f.run("remove", "--manifest", f.manifest_path, "--yes"))
        self.assertIsNone(Store(f.state).home(manifest_id))
        # The archive's own manifest selects the restore; the Hub is not asked.
        f.cfg["hub_unavailable"] = True; f.save()
        plan = self.success(f.run("restore", "--manifest", archived, "--node", "rank-1", "--plan"))
        self.assertEqual(plan["kind"], "pulsar-restore-plan")
        restored = self.success(f.run("restore", "--manifest", archived, "--node", "rank-1", "--yes"))
        self.assertEqual(restored["home"]["node_id"], "node-1")
        self.assertEqual(len(f.events("download")), 1)

    def test_a_home_without_a_spec_is_moved_and_its_archive_verified_by_its_manifest(self):
        """What Models and disk space… runs for a home no recipe uses, and the plan fields it compares."""
        f = self.fixture(nodes=2)
        manifest_id = self.success(f.acquire(0))["manifest"]["manifest_id"]
        selector = ("--manifest", f.manifest_path)
        plan = self.success(f.run("move", *selector, "--node", "rank-1", "--plan"))
        self.assertEqual((plan["kind"], plan["snapshot_manifest_id"], plan["source_node"], plan["destination_node"]),
                         ("pulsar-home-move-plan", manifest_id, "node-0", "node-1"))
        self.success(f.run("move", *selector, "--node", "rank-1", "--yes"))
        self.assertEqual(Store(f.state).home(manifest_id)["node_id"], "node-1")
        for action, kind in ((("archive", "create"), "pulsar-archive-plan"), (("remove",), "pulsar-home-removal-plan")):
            plan = self.success(f.run(*action, *selector, "--plan"))
            self.assertEqual((plan["kind"], plan["snapshot_manifest_id"], plan["home"]["node_id"]),
                             (kind, manifest_id, "node-1"))
        self.success(f.run("archive", "create", *selector, "--yes"))
        self.success(f.run("archive", "verify", *selector))
        self.assertEqual(len(f.events("download")), 1)

    def test_a_download_without_a_spec_stops_before_the_hub_when_the_archive_holds_the_files(self):
        f = self.fixture(nodes=2)
        acquired = self.acquire_candidate(f, nodes=1)
        commit = ["--model-id", f.cfg["model_id"], "--model-commit", f.cfg["revision"]]
        self.success(f.run("archive", "create", "--manifest", f.manifest_path, "--yes"))
        self.success(f.run("remove", "--manifest", f.manifest_path, "--yes"))
        archived = f.archive / "pulsar-snapshots" / acquired["manifest"]["manifest_id"] / "manifest.json"
        # An exact commit is refused with the Hub out of reach: it was never asked.
        f.cfg["hub_unavailable"] = True; f.save()
        for mode in ("--plan", "--yes"):
            refused = f.run("acquire", *commit, "--node", "rank-1", mode)
            self.failure(refused, "an archive already holds example/synthetic-storage")
            self.assertIn(f"Next: ./pulsar model restore --manifest {archived} --node rank-1 --plan", refused.stderr)
        f.cfg["hub_unavailable"] = False; f.save()
        # A branch is resolved first, then refused the same way.
        self.failure(f.run("acquire", "--model-id", f.cfg["model_id"], "--model-commit", "main", "--plan"),
                     "an archive already holds")
        self.assertEqual(len(f.events("download")), 1)
        self.assertEqual(Store(f.state).records("homes"), [])
        # With its spec the same download runs: Serve's "download instead of restoring" depends on it.
        plan = self.success(f.run("acquire", "--node", "rank-1", "--plan", spec=True))
        self.assertEqual((plan["action"], plan["archive_search"]), ("download", None))
        self.success(f.run("acquire", "--node", "rank-1", "--yes", spec=True))
        self.assertEqual(len(f.events("download")), 2)

    def test_a_download_without_a_spec_says_what_it_does_and_reuses_a_home_where_it_is(self):
        f = self.fixture(nodes=2)
        commit = ["--model-id", f.cfg["model_id"], "--model-commit", f.cfg["revision"]]
        plan = self.success(f.run("acquire", *commit, "--node", "rank-1", "--plan"))
        self.assertEqual((plan["action"], plan["archive_search"]["state"], plan["archive_search"]["archives"]),
                         ("download", "searched", []))
        # A manifest file that exists stops the run before the download, not after it.
        f.manifest_path.write_text("{}")
        self.failure(f.acquire(1), "exists and is never replaced; nothing was changed")
        self.assertFalse(f.events("download"))
        f.manifest_path.unlink()
        self.success(f.acquire(1))
        # The home is reused where it is, with or without --node, and the manifest is saved again.
        for node in (["--node", "rank-1"], []):
            reuse = self.success(f.run("acquire", *commit, *node, "--plan"))
            self.assertEqual((reuse["action"], reuse["home"]["node_id"]), ("reuse", "node-1"))
        f.manifest_path.unlink()
        self.assertEqual(self.success(f.acquire(1))["home"]["node_id"], "node-1")
        self.assertTrue(f.manifest_path.exists())
        # Named for another node, it is refused in the preview too, and names the node that has it.
        for mode in ("--plan", "--yes"):
            self.failure(f.run("acquire", *commit, "--node", "rank-0", mode),
                         "already has a home on rank-1; nothing was downloaded. Next: run this command with --node rank-1")
        self.assertEqual(len(f.events("download")), 1)

    def test_an_archive_location_that_cannot_be_read_is_said_and_does_not_stop_the_download(self):
        f = self.fixture(nodes=1)
        f.env["PULSAR_COLD_ROOT"] = str(f.root / "not-mounted")
        commit = ["--model-id", f.cfg["model_id"], "--model-commit", f.cfg["revision"]]
        plan = self.success(f.run("acquire", *commit, "--plan"))
        self.assertEqual(plan["archive_search"]["state"], "unreadable")
        done = f.run("acquire", *commit, "--yes")
        self.success(done)
        self.assertIn("the archive location could not be read in full, so whether it holds these files is unknown", done.stderr)
        f.env["PULSAR_COLD_ROOT"] = ""
        self.assertEqual(self.success(f.run("acquire", *commit, "--plan"))["action"], "reuse")

    def test_home_operations_refuse_a_node_selector_that_names_no_node_or_several(self):
        f = self.fixture(nodes=2)
        self.acquire_candidate(f, nodes=2, home=1)
        # node-0's hostname is node-1's node_id: as an operator selector
        # "node-1" names both nodes, while the home record still names node-1.
        with open(f.env["BASH_ENV"], "a") as stream:
            stream.write('eval "confirmed_$(declare -f load_cluster_topology)"\n'
                         "load_cluster_topology() { confirmed_load_cluster_topology; CLUSTER_NODE_HOSTNAMES=(node-1 rank-1); }\n")
        contacted = len(f.events("node-operation"))
        for selector, reason in (("node-1", "node selector 'node-1' is ambiguous in the confirmed topology"),
                                 ("spark-9", "node 'spark-9' is not present in the confirmed topology")):
            for operation in ("acquire", "restore", "move"):
                with self.subTest(operation=operation, selector=selector):
                    result = f.run(operation, "--node", selector, "--plan", spec=True)
                    self.failure(result, reason)
                    self.assertIn(f"--node '{selector}' does not select exactly one confirmed node", result.stderr)
        self.assertEqual(len(f.events("node-operation")), contacted)
        plan = self.success(f.run("move", "--node", "rank-1", "--plan", spec=True))
        self.assertEqual((plan["destination_node"], plan["transfer_route"]), ("node-1", "already-home"))
        # Saved records are matched by node_id alone, so the ambiguous
        # hostname does not affect operations that start from the home record.
        archive = self.success(f.run("archive", "create", "--yes", spec=True))
        self.assertTrue(archive["verified"])
        manifest_id = f.spec["recipe"]["model"]["snapshot_manifest"]["manifest_id"]
        self.assertEqual(Store(f.state).home(manifest_id)["node_id"], "node-1")

    def test_unconfirmed_overlay_placement_is_named_instead_of_node_option(self):
        f = self.fixture()
        self.acquire_candidate(f)
        overlay = json.loads((f.root / "overlay.json").read_text())
        overlay["defaults"]["placement"] = {"node_id": "node-9"}
        (f.root / "overlay.json").write_text(json.dumps(overlay))
        for operation in ("acquire", "restore", "move"):
            with self.subTest(operation=operation):
                result = f.run(operation, "--plan", spec=True)
                self.failure(result, "overlay placement.node_id 'node-9' does not select exactly one confirmed "
                                     "node; correct the placement in the deployment overlay")
                self.assertNotIn("--node", result.stderr)

    def test_wrong_expected_git_sha256_never_publishes_a_home(self):
        f = self.fixture()
        files = [{"path": name, "size": len(base64.b64decode(row["data"])),
                  "sha256": hashlib.sha256(base64.b64decode(row["data"])).hexdigest()}
                 for name, row in sorted(f.cfg["files"].items())]
        files[0]["sha256"] = "e" * 64
        manifest = build_snapshot_manifest(model_id=f.cfg["model_id"], snapshot_revision=f.cfg["revision"], files=files)
        f.manifest_path.write_bytes(pretty_json_bytes(manifest))
        f.candidate()
        self.failure(f.run("acquire", "--node", "node-0", "--yes", spec=True))
        self.assertEqual(Store(f.state).records("homes"), [])
        parent = Path(f.cfg["nodes"][0]["home_root"]) / "pulsar-homes"
        published = [p for p in parent.iterdir() if not p.name.startswith(".pending-")] if parent.exists() else []
        self.assertEqual(published, [])

    def test_lost_prepared_publication_reply_blocks_removal_until_explicit_cleanup(self):
        f = self.fixture(nodes=2)
        acquired = self.acquire_candidate(f, nodes=2)
        f.cfg["node_fault"] = {"operation": "publish-view", "rank": 1, "after": True}; f.save()
        self.failure(f.run("prepare", "--yes", spec=True))
        self.failure(f.run("info", spec=True))
        self.failure(f.run("remove", "--yes", "--discard-unpromoted", spec=True))
        self.assertTrue(Path(acquired["home"]["path"]).exists())
        f.cfg.pop("node_fault"); f.save()
        self.success(f.run("purge", "--yes", spec=True))
        self.success(f.run("prepare", "--yes", spec=True))
        self.assertEqual(len(self.success(f.run("info", "--full", spec=True))["ranks"]), 2)

    def test_partial_pin_remains_protected_and_explicit_retry_recovers(self):
        f = self.fixture(nodes=2)
        self.acquire_candidate(f, nodes=2)
        self.success(f.run("prepare", "--yes", spec=True))
        f.cfg["node_fault"] = {"operation": "pin-view", "rank": 1, "after": True}; f.save()
        self.failure(f.run("pin", "--yes", spec=True))
        node_state = Store(Path(f.cfg["nodes"][1]["view_root"]) / ".pulsar-node")
        self.assertTrue(any(row["pinned"] for row in node_state.views(spec_id=f.spec["spec_id"])))
        self.failure(f.run("purge", "--yes", spec=True), "pinned")
        f.cfg.pop("node_fault"); f.save()
        self.success(f.run("pin", "--yes", spec=True))
        self.assertTrue(all(row["pinned"] for row in self.success(f.run("info", spec=True))["ranks"]))
        self.success(f.run("unpin", "--yes", spec=True))
        self.success(f.run("purge", "--yes", spec=True))

    def test_overlay_home_root_and_offline_verified_reuse(self):
        f = self.fixture()
        files = [{"path": name, "size": len(base64.b64decode(row["data"])),
                  "sha256": hashlib.sha256(base64.b64decode(row["data"])).hexdigest()}
                 for name, row in sorted(f.cfg["files"].items())]
        manifest = build_snapshot_manifest(model_id=f.cfg["model_id"], snapshot_revision=f.cfg["revision"], files=files)
        f.manifest_path.write_bytes(pretty_json_bytes(manifest)); f.candidate()
        selected = f.root / "selected-model-storage"
        f.cfg["permitted_roots"].append(str(selected)); f.save()
        overlay_path = f.root / "overlay.json"
        overlay = json.loads(overlay_path.read_text()); overlay["defaults"]["cache_root"] = str(selected)
        overlay_path.write_text(json.dumps(overlay))
        result = self.success(f.run("acquire", "--yes", spec=True))
        self.assertTrue(Path(result["home"]["path"]).is_relative_to(selected))
        f.cfg["hub_unavailable"] = True; f.save()
        reused = self.success(f.run("acquire", "--yes", spec=True))
        self.assertEqual(result["home"]["path"], reused["home"]["path"])
        self.assertEqual(len(f.events("download")), 1)

    def test_controller_home_publication_failure_is_not_false_success(self):
        f = self.fixture()
        f.cfg["controller_fault"] = "save-home"; f.save()
        failed = f.acquire()
        self.failure(failed)
        self.assertEqual(Store(f.state).records("homes"), [])
        root = Path(f.cfg["nodes"][0]["home_root"]) / "pulsar-homes"
        manifests = list(root.glob("*/manifest.json"))
        self.assertEqual(len(manifests), 1)
        manifest = read_json(manifests[0])
        verify_tree(manifests[0].parent / "snapshots" / manifest["snapshot_revision"], manifest)
        f.cfg.pop("controller_fault"); f.save()
        self.success(f.acquire())
        self.assertEqual(len(f.events("download")), 1)
        self.assertEqual(len(Store(f.state).records("homes")), 1)

    def test_controller_prepared_publication_failure_retains_node_proof(self):
        f = self.fixture(nodes=2)
        self.acquire_candidate(f, nodes=2)
        f.cfg["controller_fault"] = "save-views"; f.save()
        failed = f.run("prepare", "--yes", spec=True)
        self.failure(failed)
        self.assertNotIn('"prepared": 2', failed.stdout)
        self.assertEqual(Store(f.state).views(spec_id=f.spec["spec_id"]), [])
        for node in f.cfg["nodes"]:
            records = Store(Path(node["view_root"]) / ".pulsar-node").views(spec_id=f.spec["spec_id"])
            self.assertEqual(len(records), 1)
            verify_tree(records[0]["path"], f.spec["recipe"]["model"]["snapshot_manifest"])
        self.failure(f.run("info", spec=True))
        self.failure(f.run("remove", "--yes", "--discard-unpromoted", spec=True))
        f.cfg.pop("controller_fault"); f.save()
        transfers = len(f.events("transfer"))
        self.success(f.run("prepare", "--yes", spec=True))
        self.assertEqual(len(f.events("transfer")), transfers)
        self.assertEqual(len(self.success(f.run("info", spec=True))["ranks"]), 2)

    def test_changed_metadata_is_rehashed_once_and_cached_without_transfer(self):
        f = self.fixture(nodes=2)
        self.acquire_candidate(f, nodes=2)
        self.success(f.run("prepare", "--yes", spec=True))
        info = self.success(f.run("info", spec=True))
        transfers = len(f.events("transfer"))
        for record in info["ranks"]:
            path = Path(record["path"]) / "weights.bin"
            observed = path.stat()
            os.utime(path, ns=(observed.st_atime_ns, observed.st_mtime_ns + 1_000_000))
        refreshed = self.success(f.run("info", spec=True))
        self.assertEqual([row["verification"]["method"] for row in refreshed["ranks"]], ["sha256", "sha256"])
        cached = self.success(f.run("info", spec=True))
        self.assertEqual([row["verification"]["method"] for row in cached["ranks"]], ["metadata", "metadata"])
        self.assertEqual(len(f.events("transfer")), transfers)
        node_store = Store(Path(f.cfg["nodes"][1]["view_root"]) / ".pulsar-node")
        self.assertEqual(node_store.views(spec_id=f.spec["spec_id"])[0]["verification"]["files"],
                         cached["ranks"][1]["verification"]["files"])

    def test_lost_registered_home_restores_on_another_confirmed_node(self):
        f = self.fixture(nodes=2)
        acquired = self.acquire_candidate(f, nodes=2)
        self.success(f.run("archive", "create", "--yes", spec=True))
        previous = Store(f.state).home(f.spec["recipe"]["model"]["snapshot_manifest"]["manifest_id"])
        shutil.rmtree(acquired["home"]["hub_path"])
        f.cfg["hub_unavailable"] = True; f.save()
        restored = self.success(f.run("restore", "--node", "node-1", "--yes", spec=True))
        self.assertEqual(restored["home"]["node_id"], "node-1")
        registered = Store(f.state).home(f.spec["recipe"]["model"]["snapshot_manifest"]["manifest_id"])
        self.assertNotEqual(registered["path"], previous["path"])
        verify_tree(registered["path"], f.spec["recipe"]["model"]["snapshot_manifest"])
        self.assertEqual(len(f.events("download")), 1)

    def test_move_retry_repairs_registration_after_source_retirement(self):
        f = self.fixture(nodes=2)
        acquired = self.acquire_candidate(f, nodes=2)
        f.cfg["controller_fault"] = "save-home"; f.save()
        self.failure(f.run("move", "--node", "node-1", "--yes", spec=True))
        self.assertFalse(Path(acquired["home"]["hub_path"]).exists())
        manifest = f.spec["recipe"]["model"]["snapshot_manifest"]
        destination = Path(f.cfg["nodes"][1]["home_root"]) / "pulsar-homes" / manifest["manifest_id"]
        verify_tree(payload(destination, manifest), manifest)
        self.assertEqual(Store(f.state).home(manifest["manifest_id"])["node_id"], "node-0")
        transfers = len(f.events("transfer"))
        f.cfg.pop("controller_fault"); f.save()
        repaired = self.success(f.run("move", "--node", "node-1", "--yes", spec=True))
        self.assertEqual(repaired["home"]["node_id"], "node-1")
        self.assertEqual(Store(f.state).home(manifest["manifest_id"])["path"], str(payload(destination, manifest)))
        self.assertEqual(len(f.events("transfer")), transfers)

    def test_home_rank_requires_actual_home_and_node_records_cannot_be_transplanted(self):
        f = self.fixture(nodes=2)
        acquired = self.acquire_candidate(f, nodes=2)
        self.success(f.run("prepare", "--yes", spec=True))
        manifest = f.spec["recipe"]["model"]["snapshot_manifest"]
        controller = Store(f.state)
        original = next(row for row in controller.views(spec_id=f.spec["spec_id"]) if row["node_id"] == "node-0")
        duplicate, stamp = copy_snapshot(Path(acquired["home"]["path"]),
            Path(f.cfg["nodes"][0]["view_root"]) / "duplicate", manifest)
        alternate = {**original, "hub_path": str(duplicate), "path": str(payload(duplicate, manifest)), "verification": stamp}
        controller.put("views", view_key(f.spec["spec_id"], "node-0"), alternate)
        self.failure(f.run("info", spec=True), "home directly")
        self.assertTrue(Path(acquired["home"]["path"]).exists())
        controller.put("views", view_key(f.spec["spec_id"], "node-0"), original)
        other_node = Store(Path(f.cfg["nodes"][1]["view_root"]) / ".pulsar-node")
        other_node.put("views", view_key(f.spec["spec_id"], "node-0"), original)
        self.failure(f.run("prepare", "--yes", spec=True))
        self.failure(f.run("purge", "--yes", spec=True))
        self.assertTrue(Path(acquired["home"]["path"]).exists())

    def prepared_then_records_lost(self):
        """Two nodes prepared, then the controller's records lost; returns the fixture and rank 1's copy."""
        f = self.fixture(nodes=2)
        self.acquire_candidate(f, nodes=2)
        self.success(f.run("prepare", "--yes", spec=True))
        rank1 = next(v for v in Store(f.state).views(spec_id=f.spec["spec_id"]) if v["rank"] == 1)
        shutil.rmtree(f.state)
        return f, Path(rank1["hub_path"])

    def reregister_home(self, f):
        self.assertEqual(self.success(f.run("acquire", "--plan", spec=True))["action"], "reuse")
        self.assertTrue(self.success(f.run("acquire", "--yes", spec=True))["reused"])

    def test_prepare_after_controller_records_loss_reuses_node_records(self):
        f, _ = self.prepared_then_records_lost()
        self.reregister_home(f)
        plan = self.success(f.run("prepare", "--plan", spec=True))
        self.assertEqual([a["action"] for a in plan["actions"]], ["reuse", "reuse"])
        self.success(f.run("prepare", "--yes", spec=True))

    def test_prepare_blocks_on_unrecorded_folder_after_node_records_loss(self):
        f, destination = self.prepared_then_records_lost()
        node_state = [Path(n["view_root"]) / ".pulsar-node" for n in f.cfg["nodes"]]
        for path in node_state:
            shutil.rmtree(path)
        files = self.success(f.run("files"))
        prepared = [loc for snap in files["snapshots"] for loc in snap["locations"] if loc["kind"] == "prepared"]
        self.assertEqual([(Path(loc["hub_path"]), loc["bindings"]) for loc in prepared], [(destination, [])])
        self.reregister_home(f)
        self.assertEqual(self.success(f.run("purge", "--plan", spec=True))["plan"]["actions"], [])
        from model_library.node import UNRECORDED_DESTINATION_FIX as fix
        self.assertIn("prepare with --adopt-unrecorded", fix)
        plan = self.success(f.run("prepare", "--plan", spec=True))
        self.assertFalse(plan["eligible"])
        self.assertEqual([a["action"] for a in plan["actions"]], ["home-view", "copy"])
        self.assertEqual([(d["code"], d["node_id"], d["path"], d["fix"]) for d in plan["blocker_details"]],
                         [("unrecorded-destination", "node-1", str(destination), fix)])
        before = destination.stat()
        transfers = len(f.events("transfer"))
        result = f.run("prepare", "--yes", spec=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        refused = json.loads(result.stdout)  # Disk readings differ between the two observations.
        self.assertEqual({k: refused[k] for k in ("eligible", "actions", "blockers", "blocker_details")},
                         {k: plan[k] for k in ("eligible", "actions", "blockers", "blocker_details")})
        # Stopped before any rank: no copy, no staging, no record on either node, folder untouched.
        self.assertEqual(len(f.events("transfer")), transfers)
        self.assertEqual([path.exists() for path in node_state], [False, False])
        self.assertEqual([p.name for p in destination.parent.iterdir()], [destination.name])
        self.assertEqual((destination.stat().st_ino, destination.stat().st_mtime_ns), (before.st_ino, before.st_mtime_ns))
        self.assertEqual(Store(f.state).views(spec_id=f.spec["spec_id"]), [])
        human = subprocess.run([sys.executable, str(f.repo / "scripts/public_cli.py"), "model", "prepare",
                                f.spec["spec_id"], "--spec-file", str(f.spec_path), "--yes"],
                               cwd=f.repo, env={**f.env, "NO_COLOR": "1", "COLUMNS": "80"},
                               text=True, capture_output=True, timeout=120)
        self.assertEqual(human.returncode, 1, human.stderr)
        text = " ".join((human.stdout + human.stderr).split())
        self.assertIn("Result blocked", text)
        # The node is named by its hostname; the long path may wrap.
        self.assertIn("Blocker a folder already exists where Prepare would place the prepared copy on rank-1: ", text)
        self.assertIn(str(destination), text.replace(" ", ""))
        self.assertIn(f"Fix {fix}", text)
        self.assertNotIn("purge", text.lower())
        # Removing the folder outside Pulsar is the way forward; Prepare then copies again.
        shutil.rmtree(destination)
        self.success(f.run("prepare", "--yes", spec=True))
        self.assertGreater(len(f.events("transfer")), transfers)

    # D7: --adopt-unrecorded takes the folder over after hashing every file.
    def records_lost_everywhere(self, nodes=2):
        """Prepared on NODES nodes, then every record lost but the re-registered home; returns the
        fixture and each rank's copy folder by rank."""
        f = self.fixture(nodes=nodes)
        self.acquire_candidate(f, nodes=nodes)
        self.success(f.run("prepare", "--yes", spec=True))
        folders = {v["rank"]: Path(v["hub_path"]) for v in Store(f.state).views(spec_id=f.spec["spec_id"])}
        shutil.rmtree(f.state)
        for node in f.cfg["nodes"]:
            shutil.rmtree(Path(node["view_root"]) / ".pulsar-node")
        self.reregister_home(f)
        return f, folders

    def model_files(self, f):
        """file_state without each node's prepared-copy root itself, whose time changes when the
        node's records folder inside it is made again."""
        roots = {str(Path(node["view_root"])) for node in f.cfg["nodes"]}
        return {path: value for path, value in self.file_state(f).items() if path not in roots}

    def node_views(self, f):
        return {node["node_id"]: [(v["rank"], v["hub_path"]) for v in Store(Path(node["view_root"]) / ".pulsar-node")
                                  .views(spec_id=f.spec["spec_id"])] for node in f.cfg["nodes"]}

    def test_reviewed_registration_cannot_copy_into_a_missing_folder(self):
        from model_library.menu_review import fingerprint

        f, folders = self.records_lost_everywhere()
        args = ("prepare", "--adopt-unrecorded")
        plan = self.success(f.run(*args, "--plan", spec=True))
        self.assertEqual(plan["actions"][1]["action"], "adopt")
        before = len(f.events("transfer"))
        f.env["_PULSAR_STORAGE_REVIEW"] = fingerprint("adopt", f.spec["spec_id"], plan)
        kept = self.root / "original"
        folders[1].rename(kept)
        self.failure(f.run(*args, "--yes", spec=True), "changed after review")
        self.assertFalse(folders[1].exists())
        self.assertEqual(len(f.events("transfer")), before)
        self.assertEqual(self.node_views(f), {node["node_id"]: [] for node in f.cfg["nodes"]})

        kept.rename(folders[1])
        self.success(f.run(*args, "--yes", spec=True))
        self.assertEqual(len(f.events("transfer")), before)
        self.assertEqual(self.node_views(f)["node-1"], [(1, str(folders[1]))])

    def test_another_name_for_prepared_files_can_only_reuse_them_on_the_same_machines(self):
        from model_library.menu_review import preparation_member

        member = {"snapshot_manifest_id": "a" * 64, "actions": [
            {"node_id": "n1", "rank": 0, "action": "copy", "remaining_bytes": 100},
            {"node_id": "n2", "rank": 1, "action": "home-view"}]}
        first, second = dict(member, snapshot="target"), dict(member, snapshot="draft")
        plan = {"snapshots": [first, second]}
        self.assertEqual(preparation_member(plan, "target"), first)
        self.assertEqual(preparation_member(plan, "draft")["actions"], [
            {"node_id": "n1", "rank": 0, "action": "reuse"},
            {"node_id": "n2", "rank": 1, "action": "reuse"}])
        self.assertEqual(second["actions"][0]["action"], "copy")
        with self.assertRaises(ValueError):
            preparation_member(plan, "missing")

    def test_reviewed_preparation_binds_rehashed_copies_through_the_verification_cache(self):
        from model_library.menu_review import fingerprint

        f = self.speculative_fixture(nodes=2, draft_home=1)
        self.success(f.run("prepare", "--yes", spec=True))
        previous = self.recipe_variant(f)
        transfers = f.events("transfer")
        for view in Store(f.state).views(spec_id=previous["spec_id"]):
            path = Path(view["path"]) / "weights.bin"
            observed = path.stat()
            os.utime(path, ns=(observed.st_atime_ns, observed.st_mtime_ns + 1_000_000))

        plan = self.success(f.run("prepare", "--plan", spec=True))
        stamps = [step["source_view"]["verification"] for member in plan["snapshots"]
                  for step in member["actions"] if step["action"] == "bind"]
        self.assertEqual([stamp["method"] for stamp in stamps], ["sha256", "sha256"])
        review = fingerprint("prepare", f.spec["spec_id"], plan)
        stamps[0]["method"] = "metadata"
        self.assertEqual(fingerprint("prepare", f.spec["spec_id"], plan), review)
        stamps[0]["files"]["weights.bin"][-1] += 1
        self.assertNotEqual(fingerprint("prepare", f.spec["spec_id"], plan), review)

        f.env["_PULSAR_STORAGE_REVIEW"] = review
        self.success(f.run("prepare", "--yes", spec=True))
        self.assertEqual(f.events("transfer"), transfers)
        self.assertEqual(len(Store(f.state).views(spec_id=f.spec["spec_id"])), 4)

    def test_reviewed_preparation_checks_every_file_set_before_creating_any_copy(self):
        from model_library.menu_review import fingerprint

        f = self.speculative_fixture(nodes=2, draft_home=1)
        plan = self.success(f.run("prepare", "--plan", spec=True))
        self.assertEqual(len(plan["snapshots"]), 2)
        other = copy.deepcopy(plan)
        other["snapshots"][-1]["actions"][0]["action"] = "reuse"
        self.assertNotEqual(other, plan)
        before = len(f.events("transfer"))
        f.env["_PULSAR_STORAGE_REVIEW"] = fingerprint("prepare", f.spec["spec_id"], other)
        self.failure(f.run("prepare", "--yes", spec=True), "changed after review")
        self.assertEqual(len(f.events("transfer")), before)
        self.assertEqual(Store(f.state).views(spec_id=f.spec["spec_id"]), [])

        f.env["_PULSAR_STORAGE_REVIEW"] = fingerprint("prepare", f.spec["spec_id"], plan)
        self.success(f.run("prepare", "--yes", spec=True))
        self.assertEqual(len(Store(f.state).views(spec_id=f.spec["spec_id"])), 4)

    def test_prepare_adopts_an_unrecorded_copy_only_when_asked_and_after_hashing_it(self):
        self.failure(subprocess.run(["bash", str(ROOT / "scripts/model-library.sh"), "purge", "f" * 64,
                                     "--adopt-unrecorded", "--plan"], capture_output=True, text=True),
                     "--adopt-unrecorded applies only to prepare")
        f, folders = self.records_lost_everywhere()
        files, transfers = self.model_files(f), len(f.events("transfer"))
        plan = self.success(f.run("prepare", "--plan", "--adopt-unrecorded", spec=True))
        self.assertTrue(plan["eligible"], plan["blockers"])
        self.assertEqual([(a["action"], a.get("path")) for a in plan["actions"]],
                         [("home-view", None), ("adopt", str(folders[1]))])
        # Planning hashes nothing and records nothing.
        self.assertEqual(self.node_views(f), {node["node_id"]: [] for node in f.cfg["nodes"]})
        result = f.run("prepare", "--yes", "--adopt-unrecorded", spec=True)
        self.success(result)
        self.assertIn("checking every file of the folder no record names before taking it over", result.stderr)
        # Nothing copied, moved or rewritten: the same folders and files, recorded on both sides.
        self.assertEqual(len(f.events("transfer")), transfers)
        self.assertEqual(self.model_files(f), files)
        self.assertEqual([e["operation"] for e in f.events("node-operation")].count("adopt-view"), 1)
        self.assertEqual(self.node_views(f)[f.cfg["nodes"][1]["node_id"]], [(1, str(folders[1]))])
        recorded = {v["rank"]: Path(v["hub_path"]) for v in Store(f.state).views(spec_id=f.spec["spec_id"])}
        self.assertEqual((sorted(recorded), recorded[1]), ([0, 1], folders[1]))
        # From now on it is an ordinary recorded copy: the next plan reuses it without the flag.
        again = self.success(f.run("prepare", "--plan", spec=True))
        self.assertEqual([a["action"] for a in again["actions"]], ["reuse", "reuse"])
        self.assertIsNotNone(self.start_reads(f))

    def test_an_adoption_that_does_not_verify_stops_before_any_copy_and_changes_nothing(self):
        f, folders = self.records_lost_everywhere(nodes=3)
        # Rank 2's copy is gone, so Prepare would copy there; rank 1's folder has a changed file of the same size.
        shutil.rmtree(folders[2])
        weights = next(path for path in folders[1].rglob("*") if path.is_file() and path.name != "manifest.json")
        data = bytearray(weights.read_bytes()); data[0] ^= 0xFF; weights.write_bytes(bytes(data))
        files, transfers = self.model_files(f), len(f.events("transfer"))
        plan = self.success(f.run("prepare", "--plan", "--adopt-unrecorded", spec=True))
        # Sizes match, so the plan can only say it will check; the hash decides.
        self.assertEqual([a["action"] for a in plan["actions"]], ["home-view", "adopt", "copy"])
        result = f.run("prepare", "--yes", "--adopt-unrecorded", spec=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("It was not taken over: snapshot SHA-256 differs", result.stderr)
        self.assertIn("was not taken over; nothing was copied or deleted", result.stderr)
        self.assertEqual(len(f.events("transfer")), transfers)
        self.assertEqual(self.model_files(f), files)
        self.assertEqual(self.node_views(f), {node["node_id"]: [] for node in f.cfg["nodes"]})
        self.assertEqual(Store(f.state).views(spec_id=f.spec["spec_id"]), [])
        # The plan keeps today's blocker until the folder is dealt with outside Pulsar.
        refused = self.success(f.run("prepare", "--plan", spec=True))
        self.assertEqual([d["code"] for d in refused["blocker_details"]], ["unrecorded-destination"])

    def test_a_later_folder_that_does_not_verify_leaves_the_earlier_take_over_recorded_on_its_node(self):
        # Take-overs run rank by rank before any copy: one that verified stays recorded on its node,
        # as after an interrupted copy, and the next Prepare reuses it.
        f, folders = self.records_lost_everywhere(nodes=3)
        weights = next(path for path in folders[2].rglob("*") if path.is_file() and path.name != "manifest.json")
        data = bytearray(weights.read_bytes()); data[0] ^= 0xFF; weights.write_bytes(bytes(data))
        files, transfers = self.model_files(f), len(f.events("transfer"))
        plan = self.success(f.run("prepare", "--plan", "--adopt-unrecorded", spec=True))
        self.assertEqual([a["action"] for a in plan["actions"]], ["home-view", "adopt", "adopt"])
        result = f.run("prepare", "--yes", "--adopt-unrecorded", spec=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(len(f.events("transfer")), transfers)
        self.assertEqual(self.model_files(f), files)
        views = self.node_views(f)
        self.assertEqual((views[f.cfg["nodes"][1]["node_id"]], views[f.cfg["nodes"][2]["node_id"]]),
                         ([(1, str(folders[1]))], []))
        self.assertEqual(Store(f.state).views(spec_id=f.spec["spec_id"]), [])
        again = self.success(f.run("prepare", "--plan", spec=True))
        self.assertEqual([a["action"] for a in again["actions"]], ["home-view", "reuse", "copy"])
        self.assertEqual([(d["code"], d["node_id"]) for d in again["blocker_details"]],
                         [("unrecorded-destination", f.cfg["nodes"][2]["node_id"])])

    def test_a_schema_3_recipe_takes_over_every_snapshots_copy_on_a_node(self):
        f = self.speculative_fixture(nodes=2, draft_home=0)
        self.success(f.run("prepare", "--yes", spec=True))
        store = Store(f.state)
        for record in store.views(spec_id=f.spec["spec_id"]):
            store.remove("views", view_record_key(record))
        shutil.rmtree(Path(f.cfg["nodes"][1]["view_root"]) / ".pulsar-node")
        files, transfers = self.model_files(f), len(f.events("transfer"))
        refused = self.success(f.run("prepare", "--plan", spec=True))
        self.assertEqual(sorted(d["code"] for d in refused["blocker_details"]), ["unrecorded-destination"] * 2)
        plan = self.success(f.run("prepare", "--plan", "--adopt-unrecorded", spec=True))
        self.assertTrue(plan["eligible"], plan["blockers"])
        self.assertEqual([[a["action"] for a in member["actions"]] for member in plan["snapshots"]],
                         [["reuse", "adopt"], ["reuse", "adopt"]])
        self.success(f.run("prepare", "--yes", "--adopt-unrecorded", spec=True))
        self.assertEqual(len(f.events("transfer")), transfers)
        self.assertEqual(self.model_files(f), files)
        self.assertEqual(len(self.node_views(f)[f.cfg["nodes"][1]["node_id"]]), 2)
        again = self.success(f.run("prepare", "--plan", spec=True))
        self.assertEqual({a["action"] for member in again["snapshots"] for a in member["actions"]}, {"reuse"})

    def test_an_adoption_interrupted_before_the_controller_records_it_is_reused_next_time(self):
        f, folders = self.records_lost_everywhere()
        files = self.model_files(f)
        f.cfg["controller_fault"] = "save-views"; f.save()
        self.failure(f.run("prepare", "--yes", "--adopt-unrecorded", spec=True))
        f.cfg.pop("controller_fault"); f.save()
        # The node recorded the folder it verified; the controller did not.
        self.assertEqual(self.node_views(f)[f.cfg["nodes"][1]["node_id"]], [(1, str(folders[1]))])
        self.assertEqual(Store(f.state).views(spec_id=f.spec["spec_id"]), [])
        # As after an interrupted copy, the next Prepare reuses the node's record; no flag, no second hash.
        plan = self.success(f.run("prepare", "--plan", spec=True))
        self.assertEqual([a["action"] for a in plan["actions"]], ["reuse", "reuse"])
        self.success(f.run("prepare", "--yes", spec=True))
        self.assertEqual(len(Store(f.state).views(spec_id=f.spec["spec_id"])), 2)
        self.assertEqual(self.model_files(f), files)

    def public_pulsar(self, f, *args):
        launcher = f.repo / "pulsar"
        if not launcher.exists():
            shutil.copy2(ROOT / "pulsar", launcher)
            launcher.chmod(0o755)
        return subprocess.run([str(launcher), *map(str, args)], cwd=f.repo, env=f.env,
                              text=True, capture_output=True, timeout=120)

    def archive_fingerprint(self, root):
        return {str(path.relative_to(root)): (path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes())
                for path in sorted(root.rglob("*")) if path.is_file()}

    def test_archive_create_exit_codes_distinguish_rejection_from_unconfirmed_record(self):
        import shlex
        from model_library.local import location

        for mode in ("plain", "json"):
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory() as isolated:
                    f = Fixture(Path(isolated), nodes=1)
                    self.acquire_candidate(f)
                    manifest = f.spec["recipe"]["model"]["snapshot_manifest"]
                    manifest_id = manifest["manifest_id"]
                    unrelated = f.archive / "keep-unrelated.txt"
                    unrelated.write_text("preserve me\n")
                    extra = ["--json"] if mode == "json" else []
                    spec_args = [f.spec["spec_id"], "--spec-file", str(f.spec_path)]

                    # Usage mistakes are rejected before any action with exit 2 in both modes.
                    for bad_flags in (["--bogus"], ["--plan", "--yes"]):
                        rejected = self.public_pulsar(f, "model", "archive", "create", *spec_args, *bad_flags, *extra)
                        self.assertEqual(rejected.returncode, 2, rejected.stderr)
                        if mode == "json":
                            self.assertEqual(json.loads(rejected.stdout)["error"]["code"], "usage_error")
                    self.assertFalse(location(f.archive, manifest, archive=True).exists())

                    # Missing confirmation is a pre-copy refusal (exit 1, prerequisite_failed, no record details).
                    no_yes = self.public_pulsar(f, "model", "archive", "create", *spec_args, *extra)
                    self.assertEqual(no_yes.returncode, 1, no_yes.stderr)
                    if mode == "json":
                        body = json.loads(no_yes.stdout)
                        self.assertEqual(body["error"]["code"], "prerequisite_failed")
                        self.assertNotEqual(body["error"]["details"][0].get("field"), "archive_record")
                    self.assertFalse(location(f.archive, manifest, archive=True).exists())

                    # Block controller archive record storage with a regular file after a fresh copy.
                    archives_dir = f.state / "archives"
                    archives_dir.write_text("blocked\n")
                    failed = self.public_pulsar(f, "model", "archive", "create", *spec_args, "--yes", *extra)
                    self.assertEqual(failed.returncode, 1, failed.stderr)
                    self.assertIn("Verify this file set (read-only)", failed.stderr)
                    self.assertIn("archive verify", failed.stderr)
                    self.assertIn(manifest_id[:12], failed.stderr)
                    if mode == "json":
                        body = json.loads(failed.stdout)
                        self.assertFalse(body["ok"])
                        self.assertEqual(body["error"]["code"], "archive_record_failed")
                        detail = body["error"]["details"][0]
                        self.assertEqual(detail["field"], "archive_record")
                        self.assertEqual(detail["snapshot_manifest_id"], manifest_id)
                        self.assertIsNone(detail["snapshot"])
                        self.assertTrue(detail["archive_verified"])
                        self.assertEqual(detail["record_state"], "unconfirmed")
                        verify_tokens = shlex.split(detail["verify_command"])
                        self.assertEqual(verify_tokens[:4], ["./pulsar", "model", "archive", "verify"])
                        self.assertNotIn("--yes", verify_tokens)
                        self.assertIn(f.spec["spec_id"], verify_tokens)
                        self.assertIn("--spec-file", verify_tokens)
                    else:
                        self.assertEqual(failed.stdout, "")

                    # Archive exists on disk, verifies independently, and unrelated files stay intact.
                    copied_state = self.archive_fingerprint(f.archive)
                    self.assertEqual(unrelated.read_text(), "preserve me\n")
                    verified = self.public_pulsar(f, "model", "archive", "verify", *spec_args, *extra)
                    self.assertEqual(verified.returncode, 0, verified.stderr)

                    # Existing verified archive with recording still blocked keeps exit 1 and bytes unchanged.
                    existing_failed = self.public_pulsar(f, "model", "archive", "create", *spec_args, "--yes", *extra)
                    self.assertEqual(existing_failed.returncode, 1, existing_failed.stderr)
                    if mode == "json":
                        self.assertEqual(json.loads(existing_failed.stdout)["error"]["code"], "archive_record_failed")
                    self.assertEqual(self.archive_fingerprint(f.archive), copied_state)

                    # Repair recording storage and retry: reuses existing archive without replacement.
                    archives_dir.unlink()
                    before_ops = len(f.events("node-operation"))
                    retried = self.public_pulsar(f, "model", "archive", "create", *spec_args, "--yes", *extra)
                    self.assertEqual(retried.returncode, 0, retried.stderr)
                    retry_ops = [e["operation"] for e in f.events("node-operation")[before_ops:]]
                    self.assertEqual(retry_ops, ["verify", "archive-verify"])
                    self.assertEqual(self.archive_fingerprint(f.archive), copied_state)
                    saved = Store(f.state).get("archives", manifest_id)
                    self.assertIsNotNone(saved)
                    self.assertTrue(saved["verified"])

                # Normal creation from an empty archive succeeds in both modes.
                with tempfile.TemporaryDirectory() as clean:
                    f = Fixture(Path(clean), nodes=1)
                    self.acquire_candidate(f)
                    manifest_id = f.spec["recipe"]["model"]["snapshot_manifest"]["manifest_id"]
                    ok = self.public_pulsar(f, "model", "archive", "create", f.spec["spec_id"],
                                            "--spec-file", str(f.spec_path), "--yes", *extra)
                    self.assertEqual(ok.returncode, 0, ok.stderr)
                    if mode == "json":
                        body = json.loads(ok.stdout)
                        self.assertTrue(body["ok"])
                        self.assertTrue(body["result"]["verification"]["verified"])
                    self.assertIsNotNone(Store(f.state).get("archives", manifest_id))

    def test_archive_create_recording_failure_covers_fsync_named_sets_manifest_and_errors(self):
        import shlex
        from model_library.local import location

        # 1. Simulated parent-directory fsync failure after os.replace: record is readable,
        # yet both modes exit 1 and JSON reports archive_record_failed with record_state=unconfirmed.
        for mode in ("plain", "json"):
            with self.subTest(case="fsync", mode=mode):
                with tempfile.TemporaryDirectory() as isolated:
                    f = Fixture(Path(isolated), nodes=1)
                    self.acquire_candidate(f)
                    manifest_id = f.spec["recipe"]["model"]["snapshot_manifest"]["manifest_id"]
                    f.cfg["controller_fault"] = {"operation": "archive-record", "fail_dir_fsync": True}; f.save()
                    extra = ["--json"] if mode == "json" else []
                    res = self.public_pulsar(f, "model", "archive", "create", f.spec["spec_id"],
                                             "--spec-file", str(f.spec_path), "--yes", *extra)
                    self.assertEqual(res.returncode, 1, res.stderr)
                    self.assertIn("could not confirm", res.stderr)
                    self.assertIsNotNone(Store(f.state).get("archives", manifest_id))
                    if mode == "json":
                        body = json.loads(res.stdout)
                        self.assertEqual(body["error"]["code"], "archive_record_failed")
                        self.assertEqual(body["error"]["details"][0]["record_state"], "unconfirmed")

        # 2. Schema-3 named draft set (with 2-machine transfer): recording failure names --snapshot draft;
        # full verification fails without target, while the suggested named command succeeds.
        f = self.speculative_fixture(nodes=2, draft_home=1)
        draft_manifest = f.spec["recipe"]["required_snapshots"]["draft"]["snapshot_manifest"]
        (f.state / "archives").write_text("blocked\n")
        res = self.public_pulsar(f, "model", "archive", "create", f.spec["spec_id"],
                                 "--spec-file", str(f.spec_path), "--snapshot", "draft", "--yes", "--json")
        self.assertEqual(res.returncode, 1, res.stderr)
        body = json.loads(res.stdout)
        self.assertEqual(body["error"]["code"], "archive_record_failed")
        detail = body["error"]["details"][0]
        self.assertEqual(detail["snapshot"], "draft")
        self.assertEqual(detail["snapshot_manifest_id"], draft_manifest["manifest_id"])
        verify_tokens = shlex.split(detail["verify_command"])
        self.assertEqual(verify_tokens[-2:], ["--snapshot", "draft"])
        self.assertNotIn("--yes", verify_tokens)
        # Full archive verify fails because target has no archive yet.
        full_verify = self.public_pulsar(f, "model", "archive", "verify", f.spec["spec_id"],
                                         "--spec-file", str(f.spec_path), "--json")
        self.assertEqual(full_verify.returncode, 1)
        # The suggested read-only command verifies draft independently.
        draft_verify = self.public_pulsar(f, *verify_tokens[1:], "--json")
        self.assertEqual(draft_verify.returncode, 0, draft_verify.stderr)

        # 3. Manifest-only selection preserves --manifest in verify_command and sets snapshot to null.
        with tempfile.TemporaryDirectory() as isolated:
            f = Fixture(Path(isolated), nodes=1)
            acquired = self.success(f.acquire(0))
            (f.state / "archives").write_text("blocked\n")
            res = self.public_pulsar(f, "model", "archive", "create", "--manifest", str(f.manifest_path), "--yes", "--json")
            self.assertEqual(res.returncode, 1, res.stderr)
            body = json.loads(res.stdout)
            self.assertEqual(body["error"]["code"], "archive_record_failed")
            detail = body["error"]["details"][0]
            self.assertIsNone(detail["snapshot"])
            self.assertEqual(detail["snapshot_manifest_id"], acquired["manifest"]["manifest_id"])
            verify_tokens = shlex.split(detail["verify_command"])
            self.assertEqual(verify_tokens, ["./pulsar", "model", "archive", "verify", "--manifest", str(f.manifest_path)])
            self.assertEqual(self.public_pulsar(f, *verify_tokens[1:]).returncode, 0)

        # 4. Existing corrupt archive and copy/publication failures never emit archive_record_failed.
        with tempfile.TemporaryDirectory() as isolated:
            f = Fixture(Path(isolated), nodes=1)
            self.acquire_candidate(f)
            manifest = f.spec["recipe"]["model"]["snapshot_manifest"]
            self.assertEqual(self.public_pulsar(f, "model", "archive", "create", f.spec["spec_id"],
                                                "--spec-file", str(f.spec_path), "--yes").returncode, 0)
            weights = payload(location(f.archive, manifest, archive=True), manifest) / "weights.bin"
            weights.write_bytes(b"corrupt")
            damaged_state = self.archive_fingerprint(f.archive)
            for extra in ([], ["--json"]):
                res = self.public_pulsar(f, "model", "archive", "create", f.spec["spec_id"],
                                         "--spec-file", str(f.spec_path), "--yes", *extra)
                self.assertEqual(res.returncode, 1)
                if extra:
                    self.assertEqual(json.loads(res.stdout)["error"]["code"], "prerequisite_failed")
            self.assertEqual(self.archive_fingerprint(f.archive), damaged_state)

        # 5. Copy failure before publication and lost reply after publication stay prerequisite_failed.
        with tempfile.TemporaryDirectory() as isolated:
            f = Fixture(Path(isolated), nodes=1)
            self.acquire_candidate(f)
            (f.archive / "pulsar-snapshots").write_text("not a directory\n")
            res = self.public_pulsar(f, "model", "archive", "create", f.spec["spec_id"],
                                     "--spec-file", str(f.spec_path), "--yes", "--json")
            self.assertEqual(res.returncode, 1, res.stderr)
            self.assertEqual(json.loads(res.stdout)["error"]["code"], "prerequisite_failed")

        with tempfile.TemporaryDirectory() as isolated:
            f = Fixture(Path(isolated), nodes=1)
            self.acquire_candidate(f)
            f.cfg["node_fault"] = {"operation": "archive", "rank": 0, "after": True}; f.save()
            res = self.public_pulsar(f, "model", "archive", "create", f.spec["spec_id"],
                                     "--spec-file", str(f.spec_path), "--yes", "--json")
            self.assertEqual(res.returncode, 1, res.stderr)
            self.assertEqual(json.loads(res.stdout)["error"]["code"], "prerequisite_failed")
            self.assertEqual(self.public_pulsar(f, "model", "archive", "verify", f.spec["spec_id"],
                                                "--spec-file", str(f.spec_path)).returncode, 0)

        # 6. Signal exit during recording is preserved in both plain and --json modes.
        with tempfile.TemporaryDirectory() as isolated:
            f = Fixture(Path(isolated), nodes=1)
            self.acquire_candidate(f)
            f.cfg["controller_fault"] = {"operation": "archive-record", "returncode": 130}; f.save()
            for extra in ([], ["--json"]):
                res = self.public_pulsar(f, "model", "archive", "create", f.spec["spec_id"],
                                         "--spec-file", str(f.spec_path), "--yes", *extra)
                self.assertEqual(res.returncode, 130, res.stderr)
                self.assertNotIn("could not confirm", res.stderr)
                if extra:
                    body = json.loads(res.stdout)
                    self.assertEqual(body["error"]["code"], "cancelled")
                    self.assertIn("signal 2", body["error"]["message"])

    def test_pre_action_exit_statuses_align_for_archive_config_and_unreadable_home(self):
        from model_library.local import location

        with tempfile.TemporaryDirectory() as isolated:
            f = Fixture(Path(isolated), nodes=2)
            self.acquire_candidate(f, nodes=1, home=0)
            manifest = f.spec["recipe"]["model"]["snapshot_manifest"]
            manifest_id = manifest["manifest_id"]
            spec_args = [f.spec["spec_id"], "--spec-file", str(f.spec_path)]
            node1 = f.cfg["nodes"][1]["node_id"]
            base_env = dict(f.env)

            def run_with_env(args, env_updates):
                f.env = dict(base_env)
                for key, value in env_updates.items():
                    if value is None:
                        f.env.pop(key, None)
                    else:
                        f.env[key] = value
                try:
                    return self.public_pulsar(f, *args)
                finally:
                    f.env = dict(base_env)

            # 1. Unconfigured, disabled, and missing archive locations exit 1 in both modes.
            missing_dir = str(Path(isolated) / "missing-archive")
            for label, updates in (
                ("unset", {"PULSAR_COLD_ROOT": None}),
                ("disabled", {"PULSAR_COLD_ROOT": ""}),
                ("missing", {"PULSAR_COLD_ROOT": missing_dir}),
            ):
                for cmd in (
                    ["model", "archive", "create", *spec_args, "--yes"],
                    ["model", "archive", "verify", *spec_args],
                    ["model", "restore", *spec_args, "--yes"],
                ):
                    with self.subTest(case=label, cmd=cmd[:3]):
                        plain = run_with_env(cmd, updates)
                        wrapped = run_with_env([*cmd, "--json"], updates)
                        self.assertEqual(plain.returncode, 1, plain.stderr)
                        self.assertEqual(plain.stdout, "")
                        self.assertEqual(wrapped.returncode, 1, wrapped.stderr)
                        body = json.loads(wrapped.stdout)
                        self.assertFalse(body["ok"])
                        self.assertEqual(body["error"]["code"], "prerequisite_failed")

            # Usage rejections still exit 2 in both modes even when the archive root is disabled.
            for extra in ([], ["--json"]):
                rejected = run_with_env(["model", "archive", "create", *spec_args, "--bogus", *extra],
                                        {"PULSAR_COLD_ROOT": ""})
                self.assertEqual(rejected.returncode, 2, rejected.stderr)
                if extra:
                    self.assertEqual(json.loads(rejected.stdout)["error"]["code"], "usage_error")

            # Invalid archive configuration on model check exits 3 (check_incomplete) in both modes.
            plain_check = run_with_env(["model", "check", *spec_args], {"PULSAR_COLD_ROOT": "relative/path"})
            json_check = run_with_env(["model", "check", *spec_args, "--json"], {"PULSAR_COLD_ROOT": "relative/path"})
            self.assertEqual(plain_check.returncode, 3, plain_check.stderr)
            self.assertEqual(json_check.returncode, 3, json_check.stderr)
            self.assertEqual(json.loads(json_check.stdout)["error"]["code"], "check_incomplete")

            # 2. Signal exit while reading the home record is preserved in both modes.
            f.cfg["controller_fault"] = {"operation": "home", "returncode": 130}; f.save()
            for extra in ([], ["--json"]):
                interrupted = self.public_pulsar(f, "model", "archive", "create", *spec_args, "--yes", *extra)
                self.assertEqual(interrupted.returncode, 130, interrupted.stderr)
                if extra:
                    self.assertEqual(json.loads(interrupted.stdout)["error"]["code"], "cancelled")
            f.cfg.pop("controller_fault"); f.save()

            # 3. Unreadable / corrupt home record exits 1 (prerequisite_failed) in both modes,
            # before any copy, move, preparation, or removal action runs.
            home_file = f.state / "homes" / f"{manifest_id}.json"
            home_file.write_text("{corrupt")
            for cmd in (
                ["model", "archive", "create", *spec_args, "--yes"],
                ["model", "restore", *spec_args, "--yes"],
                ["model", "move", *spec_args, "--node", node1, "--yes"],
                ["model", "remove", *spec_args, "--yes"],
                ["model", "prepare", *spec_args, "--yes"],
            ):
                with self.subTest(case="corrupt-home", cmd=cmd[:3]):
                    plain = self.public_pulsar(f, *cmd)
                    wrapped = self.public_pulsar(f, *cmd, "--json")
                    self.assertEqual(plain.returncode, 1, plain.stderr)
                    self.assertEqual(plain.stdout, "")
                    self.assertIn("existing home registration cannot be inspected", plain.stderr)
                    self.assertEqual(wrapped.returncode, 1, wrapped.stderr)
                    body = json.loads(wrapped.stdout)
                    self.assertFalse(body["ok"])
                    self.assertEqual(body["error"]["code"], "prerequisite_failed")
            self.assertFalse(location(f.archive, manifest, archive=True).exists())


if __name__ == "__main__": unittest.main()
