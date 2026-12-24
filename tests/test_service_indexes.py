"""Stops retire only active locators; immutable plan history remains readable."""
import copy
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest

from model_library.state import Store
from scripts import service_state
from scripts.container_runtime import PLAN_LABEL, build_plan
from scripts.service_state import save, locate, retire, retire_plan
from tests.test_container_runtime import fixture
from release_spec.normalize import canonical_json_digest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]


def flare_launch(cluster, *, action="start", **settings):
    from release_spec import flare
    from tests.test_flare_plan import inputs
    from tests.test_flare_runtime import plan_inputs
    from tests.test_launch_settings import resolve

    selected = flare.freeze(*inputs())
    effective, site = resolve(selected, **settings)
    facts, prepared = plan_inputs(selected, cluster.topology)
    facts.update(lifecycle_action=action, port=site.get("api_port", facts["port"]))
    return build_plan(effective, selected["spec_id"], facts, prepared, selected_spec=selected)


class FlareServiceIndexes(unittest.TestCase):
    """A service ID survives settings changes. Only the active launch proves ownership."""

    def setUp(self):
        from tests.support.service_cluster import ServiceCluster

        self.cluster = ServiceCluster(Path(self.enterContext(tempfile.TemporaryDirectory())))
        self.store = self.cluster.store
        self.original = flare_launch(self.cluster)
        self.changed = flare_launch(self.cluster, api_port=8123)
        self.assertEqual([self.original["schema_version"], self.changed["schema_version"]], [7, 8])
        self.assertEqual(self.original["service_id"], self.changed["service_id"])

    def test_different_ring_cannot_retire_a_flare_record(self):
        from scripts.container_runtime import service_identifier
        from tests.support.service_cluster import replanned
        c = self.cluster
        ranks = copy.deepcopy(self.changed["ranks"])
        ranks[3].update(node_id="other-peer", hostname="previous", ssh_host="other-peer")
        spec = self.changed["selected_spec_id"]
        plan = replanned(self.changed, topology_id="e"*64, ranks=ranks,
                         service_id=service_identifier(spec, "e"*64, [row["node_id"] for row in ranks]))
        save(c.store, plan)
        c.write()
        for flags in ((spec,), ("--all", "--yes")):
            with self.subTest(flags=flags):
                result = c.pulsar("stop", *flags)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("recorded Flare ring", result.stderr)
                self.assertTrue(c.recorded(plan))
                self.assertFalse(c.removed())

    def test_logs_require_the_active_flare_plan_even_for_default_placement(self):
        c = self.cluster
        save(c.store, self.changed)
        c.run(self.original, ranks=[0])
        c.run(self.changed, ranks=[1])
        result = c.pulsar("logs", self.changed["selected_spec_id"], "--tail", "1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("matching active service record", result.stderr)
        self.assertEqual([cmd[-1] for _, cmd in c.calls()["docker"] if cmd[0] == "logs"], [c.remaining()[1]["id"]])
        for rank, active in (("1", True), ("0", False)):
            with self.subTest(rank=rank):
                c.forget_calls()
                result = c.pulsar("logs", self.changed["selected_spec_id"], "--rank", rank, "--tail", "1")
                self.assertEqual(result.returncode, 0 if active else 1, result.stderr)
                self.assertEqual("matching active service record" in result.stderr, not active)
                selected = [c.remaining()[1]["id"]] if active else []
                self.assertEqual([cmd[-1] for _, cmd in c.calls()["docker"] if cmd[0] == "logs"], selected)

    def test_a_dry_run_never_establishes_a_service(self):
        for settings in ({}, {"api_port": 8123}):
            plan = flare_launch(self.cluster, action="dry-run", **settings)
            for operation in (service_state.check_save, save):
                with self.subTest(action=operation, settings=settings), self.assertRaisesRegex(ValueError, "dry run"):
                    operation(self.store, plan)
        self.assertEqual(self.store.records("services"), [])
        self.assertEqual(self.store.records("service-plans"), [])

    def test_a_new_start_requires_cleanup_even_when_only_the_port_changed(self):
        for plan, other in ((self.original, self.changed), (self.changed, self.original)):
            service_state.check_save(self.store, plan)
            save(self.store, plan)
            for operation in (service_state.check_save, save):
                for retry in (plan, other):
                    with self.subTest(operation=operation, port=retry["port"]), self.assertRaisesRegex(
                            ValueError, "Stop the recorded Flare service"):
                        operation(self.store, retry)
            nodes = [row["node_id"] for row in plan["ranks"]]
            self.assertEqual(retire(self.store, topology_id=plan["topology_id"], node_ids=nodes), [])
            self.assertFalse(retire_plan(self.store, other))
            self.assertEqual(locate(self.store, service_id=plan["service_id"]), plan)
            self.assertTrue(retire_plan(self.store, plan))
            self.assertEqual(self.store.get("service-plans", plan["plan_id"]), plan)

    def test_history_cannot_verify_a_replacement_or_authorize_stop(self):
        save(self.store, self.original)
        self.assertTrue(retire_plan(self.store, self.original))
        current = self.changed
        save(self.store, current)
        old = [{"Config": {"Labels": {PLAN_LABEL: self.original["plan_id"]}}} for _ in range(4)]
        for selector in (self.original, current):
            with self.assertRaisesRegex(ValueError, "active service record"):
                service_state.actual_plan(self.store, selector, old)
        self.assertIsNone(service_state.recorded_binding(self.store, self.original["plan_id"]))
        containers = self.cluster.run(self.original)
        verdict = service_state.recorded_ownership(
            containers[0], position=0, topology_id=current["topology_id"],
            node_ids=[r["node_id"] for r in current["ranks"]], bindings=service_state.recorded_bindings(self.store))
        self.assertIs(verdict[0], False)
        self.assertEqual(locate(self.store, service_id=current["service_id"]), current)

    def test_corrupt_active_index_cannot_authorize_inspection_or_cleanup(self):
        plan = self.changed
        save(self.store, plan)
        key = plan["service_id"]
        index = self.store.get("services", key)
        for change in (dict(schema_version=True), dict(selected_spec_id="f" * 64)):
            altered = dict(index, **change)
            self.store.put("services", key, altered)
            with self.subTest(change=change):
                with self.assertRaises(ValueError):
                    locate(self.store, service_id=key)
                self.assertEqual(service_state.recorded_bindings(self.store, skip_invalid=True), [])
                with self.assertRaises(ValueError):
                    retire_plan(self.store, plan)
                self.assertEqual(self.store.get("services", key), altered)

    def test_stale_record_needs_an_explicit_stop_and_all_peers_must_answer(self):
        c = self.cluster
        plan = self.changed
        save(self.store, plan)
        c.write()
        result = c.pulsar("stop", plan["selected_spec_id"], SERVICE_UNREACHABLE=c.node_id(3))
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(c.recorded(plan))
        result = c.pulsar("stop", plan["selected_spec_id"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(c.recorded(plan))
        self.assertEqual(c.removed(), [])
        self.assertEqual(self.store.get("service-plans", plan["plan_id"]), plan)


class ServiceIndexes(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.store=Store(self.root/'state')
        self.spec,self.facts,self.prepared,self.plan,_,_=fixture()
        save(self.store,self.plan)

    def another_topology(self):
        facts=copy.deepcopy(self.facts);facts['topology_id']='e'*64
        prepared=copy.deepcopy(self.prepared);prepared['topology_id']='e'*64
        return build_plan(self.spec,self.spec['spec_id'],facts,prepared)

    def test_stop_then_new_topology_has_one_active_selector_and_keeps_history(self):
        self.assertEqual(retire(self.store,topology_id=self.plan['topology_id'],
            node_ids=['node-0'],selected_spec_id=self.spec['spec_id']),[self.plan['service_id']])
        next_plan=self.another_topology();save(self.store,next_plan)
        self.assertEqual(locate(self.store,selected_spec_id=self.spec['spec_id']),next_plan)
        self.assertEqual(self.store.get('service-plans',self.plan['plan_id']),self.plan)

    def test_retirement_is_scoped_to_topology_and_fully_stopped_nodes(self):
        next_plan=self.another_topology();save(self.store,next_plan)
        self.assertEqual(retire(self.store,topology_id=self.plan['topology_id'],node_ids=['node-1']),[])
        retire(self.store,topology_id=self.plan['topology_id'],node_ids=['node-0'])
        self.assertIsNotNone(self.store.get('services',next_plan['service_id']))
        _,_,_,multi,_,_=fixture(2);save(self.store,multi)
        self.assertEqual(retire(self.store,topology_id=multi['topology_id'],node_ids=['node-0']),[])
        self.assertIsNotNone(self.store.get('services',multi['service_id']))

    def replacement(self):
        plan = copy.deepcopy(self.plan)
        plan['lifecycle_action'] = 'replace'
        plan['plan_id'] = canonical_json_digest({k:v for k,v in plan.items() if k != 'plan_id'})
        return plan

    def test_exact_retirement_preserves_replacement_and_unrelated_plan(self):
        replacement = self.replacement()
        unrelated = self.another_topology()
        save(self.store, replacement)
        save(self.store, unrelated)
        self.assertFalse(retire_plan(self.store, self.plan))
        self.assertEqual(locate(self.store, service_id=self.plan['service_id']), replacement)
        self.assertEqual(locate(self.store, service_id=unrelated['service_id']), unrelated)
        self.assertTrue(retire_plan(self.store, replacement))
        self.assertFalse(retire_plan(self.store, replacement))
        self.assertEqual(self.store.get('service-plans', self.plan['plan_id']), self.plan)
        self.assertEqual(self.store.get('service-plans', replacement['plan_id']), replacement)

    def test_exact_retirement_and_save_serialize_without_lifecycle_upgrade(self):
        entered = threading.Event()
        release = threading.Event()
        saved = threading.Event()
        errors = []
        remove = self.store.remove
        def paused_remove(namespace, key):
            entered.set()
            if not release.wait(5):
                raise AssertionError('test did not release retirement')
            remove(namespace, key)
        def retire_old():
            try:
                retire_plan(self.store, self.plan)
            except BaseException as exc:
                errors.append(exc)
        def save_new():
            try:
                save(self.store, self.replacement())
                saved.set()
            except BaseException as exc:
                errors.append(exc)
        # The old default lifecycle lock must remain usable and shared. Both
        # record operations proceed without trying to upgrade it.
        with self.store.lock(exclusive=False), patch.object(self.store, 'remove', paused_remove):
            retire_thread = threading.Thread(target=retire_old)
            save_thread = threading.Thread(target=save_new)
            retire_thread.start()
            try:
                self.assertTrue(entered.wait(5))
                save_thread.start()
                self.assertFalse(saved.wait(.1))
            finally:
                release.set()
                retire_thread.join(5)
                if save_thread.ident is not None:
                    save_thread.join(5)
        self.assertFalse(retire_thread.is_alive())
        self.assertFalse(save_thread.is_alive())
        self.assertFalse(errors, errors)
        self.assertTrue(saved.is_set())
        self.assertEqual(locate(self.store, service_id=self.plan['service_id']), self.replacement())

    def test_retirement_record_keeps_compare_remove_lock_through_both_writes(self):
        before = threading.Event()
        remove_allowed = threading.Event()
        after = threading.Event()
        finish_allowed = threading.Event()
        saved = threading.Event()
        errors = []

        @contextmanager
        def record(matching):
            self.assertTrue(matching)
            self.assertIsNotNone(self.store.get('services', self.plan['service_id']))
            before.set()
            if not remove_allowed.wait(5):
                raise AssertionError('test did not release intent write')
            yield
            self.assertIsNone(self.store.get('services', self.plan['service_id']))
            after.set()
            if not finish_allowed.wait(5):
                raise AssertionError('test did not release completion write')

        def retire_old():
            try:
                self.assertTrue(retire_plan(self.store, self.plan, retirement_record=record))
            except BaseException as exc:
                errors.append(exc)

        def save_new():
            try:
                save(self.store, self.replacement())
                saved.set()
            except BaseException as exc:
                errors.append(exc)

        retire_thread = threading.Thread(target=retire_old)
        save_thread = threading.Thread(target=save_new)
        retire_thread.start()
        try:
            self.assertTrue(before.wait(5))
            save_thread.start()
            self.assertFalse(saved.wait(.1))
            remove_allowed.set()
            self.assertTrue(after.wait(5))
            self.assertFalse(saved.wait(.1))
        finally:
            remove_allowed.set()
            finish_allowed.set()
            retire_thread.join(5)
            if save_thread.ident is not None:
                save_thread.join(5)
        self.assertFalse(retire_thread.is_alive())
        self.assertFalse(save_thread.is_alive())
        self.assertFalse(errors, errors)
        self.assertTrue(saved.is_set())
        self.assertEqual(locate(self.store, service_id=self.plan['service_id']), self.replacement())

    def test_public_stop_retires_only_after_success(self):
        envfile=self.root/'environment.sh'
        envfile.write_text(f". '{ROOT}/scripts/lib.sh'\n"+'''
load_cluster_topology() {
 CLUSTER_TOPOLOGY_COUNT="$FIXTURE_NODE_COUNT"; CLUSTER_TOPOLOGY_ID="$FIXTURE_TOPOLOGY"
 CLUSTER_NODE_IDS=(node-0)
 [ "$FIXTURE_NODE_COUNT" = 1 ] || CLUSTER_NODE_IDS+=(node-1)
 CLUSTER_NODE_SSH_HOSTS=(local fixture-peer)
}
stop_named_service_by_labels() { STOP_NAMED_NOTHING_FOUND="${FIXTURE_NOTHING_FOUND:-0}"; return "$FIXTURE_STOP_RC"; }
remove_all_stack_managed_local() { return "$FIXTURE_STOP_RC"; }
remove_all_stack_managed_remote() { return "$FIXTURE_STOP_RC"; }
list_managed_container_ids_local() { return 0; }
list_managed_container_ids_remote() { return 0; }
''')
        env={**os.environ,'BASH_ENV':str(envfile),'PULSAR_MODEL_LIBRARY_DIR':str(self.store.root),
                 'PULSAR_SELFTEST':'1','PULSAR_JOB_TEST_ROOT':str(self.root),
             'FIXTURE_TOPOLOGY':self.plan['topology_id'],'PYTHONDONTWRITEBYTECODE':'1'}
        for nodes in (1,2):
            plan=fixture(nodes)[3]
            for selector in (plan['selected_spec_id'],'--all'):
                save(self.store,plan)
                for rc in (1,0):
                    approval=['--yes'] if selector=='--all' else []
                    result=subprocess.run([str(ROOT/'pulsar'),'stop',selector,*approval,'--json'],
                        env={**env,'FIXTURE_STOP_RC':str(rc),'FIXTURE_NODE_COUNT':str(nodes)},
                        text=True,capture_output=True,timeout=10)
                    with self.subTest(nodes=nodes,selector=selector,rc=rc):
                        self.assertNotIn('without --yes',result.stderr)
                        self.assertEqual(result.returncode==0,rc==0,result.stderr+result.stdout)
                        self.assertEqual(self.store.get('services',plan['service_id']) is None,rc==0)
                        self.assertIsNotNone(self.store.get('service-plans',plan['plan_id']))
                        if rc==0:
                            stopped=None if selector=='--all' else True
                            self.assertEqual(json.loads(result.stdout)['result']['stopped'],stopped)
        # Until CLI contract 2, stop --all without --yes warns once and still runs.
        save(self.store,self.plan)
        result=subprocess.run([str(ROOT/'pulsar'),'stop','--all','--json'],
            env={**env,'FIXTURE_STOP_RC':'0','FIXTURE_NODE_COUNT':'2'},text=True,capture_output=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(result.stderr.count('warning: pulsar stop --all without --yes is deprecated: it stops '
                                             'every Stack-managed service on all 2 confirmed nodes. '
                                             'CLI contract 2 requires --yes.'),1,result.stderr)
        self.assertIsNone(self.store.get('services',self.plan['service_id']))
        result=subprocess.run([str(ROOT/'pulsar'),'stop',self.plan['selected_spec_id'],'--json'],
            env={**env,'FIXTURE_STOP_RC':'0','FIXTURE_NODE_COUNT':'1','FIXTURE_NOTHING_FOUND':'1'},
            text=True,capture_output=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout)['result'],
                         {'completed':True,'spec_id':self.plan['selected_spec_id'],'stopped':False})

    def test_ordinary_stop_stops_nondefault_recorded_pair_on_its_recorded_nodes(self):
        # This scenario was refused while ordinary stop could not prove which
        # containers of a pair recorded off the default order were its own. It
        # now stops the pair on the nodes its record names, retires only that
        # record, and still runs the label stop for anything else of the spec.
        spec, facts, prepared, _, _, _ = fixture(2)
        for slot, physical in enumerate((2, 1)):
            facts['ranks'][slot].update(node_id=f'node-{physical}', hostname=f'rank-{physical}', ssh_host=f'rank-{physical}')
            prepared['ranks'][slot]['node_id'] = f'node-{physical}'
        with patch.dict('os.environ', {'API_KEY': '', 'VLLM_API_KEY': ''}):
            plan = build_plan(spec, spec['spec_id'], facts, prepared)
        save(self.store, plan)
        from scripts.container_runtime import rank_spec
        containers = [{'node': str(physical), 'id': str(physical) * 64, 'name': plan['container_name'],
                       'labels': rank_spec(plan, rank)['labels']} for rank, physical in enumerate((2, 1))]
        (self.root/'containers.json').write_text(json.dumps(containers))
        docker = self.root/'docker-double'
        docker.write_text(DOCKER)
        docker.chmod(0o700)
        marker = self.root/'stopped'
        envfile = self.root/'nondefault-env.sh'
        envfile.write_text(f". '{ROOT}/scripts/lib.sh'\n"+f'''
load_cluster_topology() {{ CLUSTER_TOPOLOGY_COUNT=3; CLUSTER_TOPOLOGY_ID={'c'*64}; CLUSTER_NODE_IDS=(node-0 node-1 node-2);
 CLUSTER_NODE_HOSTNAMES=(rank-0 rank-1 rank-2); CLUSTER_NODE_SSH_HOSTS=(local rank-1 rank-2); }}
reload_cluster_topology() {{ load_cluster_topology; }}
require_topology_ssh_trust() {{ :; }}
list_managed_container_ids_on_node() {{ :; }}
ssh_node() {{ local node="$1"; shift; PULSAR_TEST_NODE="$node" bash -c "${{1/#docker/$PULSAR_DOCKER}}"; }}
container_ownership_inspect_on_node() {{ PULSAR_TEST_NODE="$1" "$PULSAR_DOCKER" inspect --format x "$2"; }}
stop_named_service_by_labels() {{ touch '{marker}'; STOP_NAMED_NOTHING_FOUND=1; }}
''')
        result = subprocess.run([str(ROOT/'pulsar'), 'stop', spec['spec_id'], '--json'],
            env={**os.environ, 'BASH_ENV':str(envfile), 'PULSAR_MODEL_LIBRARY_DIR':str(self.store.root),
                 'PULSAR_SELFTEST':'1','PULSAR_JOB_TEST_ROOT':str(self.root),
                 'PULSAR_DOCKER': str(docker), 'PULSAR_TEST_ROOT': str(self.root), 'PYTHONDONTWRITEBYTECODE': '1'},
            text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['result'],
                         {'completed': True, 'spec_id': spec['spec_id'], 'stopped': True})
        self.assertIn(f"Stopped spec {spec['spec_id'][:12]} on rank-2 (rank 0), rank-1 (rank 1): removed 2 "
                      'container(s) and retired its service record.', result.stderr)
        self.assertEqual(json.loads((self.root/'containers.json').read_text()), [])
        self.assertTrue(marker.exists())
        self.assertIsNone(self.store.get('services', plan['service_id']))
        # The unrelated default-placement record from setUp is untouched.
        self.assertIsNotNone(self.store.get('services', self.plan['service_id']))


# A docker double for one service's containers on numbered nodes: lists by
# name and label filters, inspects for ownership, removes by ID.
DOCKER = '''#!/usr/bin/env python3
import json,os,pathlib,sys
root=pathlib.Path(os.environ['PULSAR_TEST_ROOT'])
node=os.environ.get('PULSAR_TEST_NODE','0')
state=root/'containers.json'
containers=[c for c in json.loads(state.read_text())]
here=[c for c in containers if c['node']==node]
args=sys.argv[1:]
if args[:4]==['container','ls','-aq','--no-trunc']:
    filters=[args[i+1] for i in range(4,len(args),2)]
    def match(c):
        for f in filters:
            key,_,value=f.partition('=')
            if key=='name' and '^/'+c['name']+'$'!=value:return False
            if key=='label' and c['labels'].get(value.partition('=')[0])!=value.partition('=')[2]:return False
        return True
    for c in here:
        if match(c):print(c['id'])
elif args[:2]==['inspect','--format']:
    for c in here:
        if c['id']==args[3]:print(json.dumps({'id':c['id'],'name':'/'+c['name'],'labels':c['labels']}));break
    else:raise SystemExit(1)
elif args==['info']:pass
elif args[:2]==['rm','-f']:
    state.write_text(json.dumps([c for c in containers if not (c['node']==node and c['id']==args[2])]))
else:raise SystemExit(97)
'''


if __name__=='__main__': unittest.main()
