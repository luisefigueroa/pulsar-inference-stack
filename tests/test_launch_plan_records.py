"""Start builds its launch plan from verified model records of any size.

Storage verification records every file of every prepared copy. Linux refuses
to start a process with one environment entry over 128 KiB, so the records
reach the planner through a pipe and never through its environment or
arguments. These dry runs use the real up.sh and launch-plan helper on a
synthetic four-node cluster (tests/support/service_cluster.py); nothing
contacts a node.
"""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from scripts import container_runtime
from tests.support.service_cluster import ServiceCluster
from tests.test_flare_serving import install as install_flare

# Enough verified files for the four ranks and the home to exceed 1 MiB.
FILES = 1500
ENTRY_LIMIT = 128 * 1024


class Records:
    """Dry runs of one four-node spec with small and large model records."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.prepare()

    def dry_run(self, label, **env):
        plan = self.root / f'plan-{label}.json'
        result = self.cluster.start(self.spec['spec_id'], *self.args, '--dry-run', '--json',
                                    PULSAR_LAUNCH_PLAN_OUT=str(plan), **env)
        return result, plan

    def record_size(self):
        """Bytes of the verified records the fixture reports with FILES files."""
        ids = [rank['node_id'] for rank in json.loads((self.root / 'plan-small.json').read_text())['ranks']]
        env = dict(os.environ, SERVICE_FIXTURE=str(self.root), SERVICE_PREPARED_FILES=str(FILES))
        output = subprocess.run(['python3', str(self.root / 'prepared.py'), str(self.spec_path),
                                 self.cluster.topology_id, *ids], env=env, text=True, capture_output=True,
                                check=True).stdout
        return len(output.encode())

    def assert_no_service(self):
        self.assertFalse(self.cluster.store.records('services'))
        self.assertFalse(self.cluster.remaining())
        self.assertFalse(any(args[0] == 'run' for _, args in self.cluster.calls()['docker']))

    def test_large_records_reach_the_planner_and_give_the_same_plan(self):
        small, small_plan = self.dry_run('small')
        self.assertEqual(small.returncode, 0, small.stderr[-2000:] + small.stdout[-1200:])
        self.assertGreater(self.record_size(), 1024 * 1024)

        large, large_plan = self.dry_run('large', SERVICE_PREPARED_FILES=str(FILES), SERVICE_PLANNER_SIZES='1')
        self.assertEqual(large.returncode, 0, large.stderr[-2000:] + large.stdout[-1200:])
        self.assertNotIn('Argument list too long', large.stderr + large.stdout)
        self.assertEqual(json.loads(large.stdout)['result']['lifecycle_action'], 'dry-run')

        expected = container_runtime.validate_plan(json.loads(small_plan.read_text()))
        actual = container_runtime.validate_plan(json.loads(large_plan.read_text()))
        self.assertEqual(actual['plan_id'], expected['plan_id'])
        self.assertEqual(actual, expected)

        # No process of the planner step received the records in its
        # environment or arguments, whatever this host's limit.
        sizes = [tuple(map(int, line.split())) for line in
                 (self.root / 'planner-sizes').read_text().splitlines()]
        self.assertTrue(sizes)
        for entry, arguments in sizes:
            self.assertLess(entry, ENTRY_LIMIT // 2)
            self.assertLess(arguments, ENTRY_LIMIT // 2)
        self.assert_no_service()

    def test_cut_or_empty_records_block_the_plan(self):
        for record in ('truncated', 'empty'):
            with self.subTest(record=record):
                result, plan = self.dry_run(record, SERVICE_PREPARED_FILES=str(FILES), SERVICE_PLANNER_RECORD=record)
                self.assertNotEqual(result.returncode, 0, result.stdout[-1200:])
                self.assertIn('verified model records could not be read for the launch plan',
                              result.stdout + result.stderr)
                self.assertFalse(plan.exists() and plan.read_text().strip())
                self.assert_no_service()


class VllmRecords(Records, unittest.TestCase):
    def prepare(self):
        # Every pair of the four nodes is cabled, as a vLLM recipe on four nodes needs.
        self.cluster = ServiceCluster(self.root, mesh=4)
        self.spec, _ = self.cluster.spec(4)
        self.cluster.write()
        self.spec_path = self.root / 'releases' / f"{self.spec['spec_id']}.json"
        self.args = ()


class FlareRecords(Records, unittest.TestCase):
    def prepare(self):
        self.cluster = ServiceCluster(self.root)
        self.spec = install_flare(self.cluster)
        self.spec_path = self.root / 'spec.json'
        self.args = ('--spec-file', str(self.spec_path))


if __name__ == '__main__':
    unittest.main()
