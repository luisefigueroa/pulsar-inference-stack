"""Synthetic full snapshot audits. Keep file reads real even when scheduling is mocked."""
import errno
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from model_library import integrity
from release_spec import build_snapshot_manifest


class SnapshotHashing(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'snapshot'
        self.root.mkdir()
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop('PULSAR_VERIFY_THREADS', None)

    def snapshot(self, *contents):
        files = []
        for index, data in enumerate(contents):
            name = f'part-{index}'
            (self.root / name).write_bytes(data)
            files.append({'path': name, 'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()})
        return build_snapshot_manifest(model_id='test/snapshot', snapshot_revision='b' * 40, files=files)

    def test_worker_bound_exact_stamp_and_metadata_reuse(self):
        manifest = self.snapshot(b'abc', b'def', b'g', b'hi', b'', b'j')
        expected = {
            'schema_version': 1, 'kind': 'pulsar-verification-stamp',
            'snapshot_manifest_id': manifest['manifest_id'], 'path': str(self.root),
            'root': integrity.metadata(self.root.stat()),
            'files': {row['path']: integrity.metadata((self.root / row['path']).stat())
                      for row in manifest['files']}, 'method': 'sha256'}
        read = os.read
        for value, limit in ((None, 4), ('3', 3), ('2', 2), ('1', 1), ('0', 1), ('5', 1), ('', 1), ('bad', 1)):
            with self.subTest(value=value):
                if value is not None:
                    os.environ['PULSAR_VERIFY_THREADS'] = value
                barrier = threading.Barrier(limit, timeout=5)
                lock = threading.Lock()
                readers = set()

                def tracked(fd, size):
                    with lock:
                        first = threading.current_thread() not in readers
                        readers.add(threading.current_thread())
                    if first:
                        barrier.wait()
                    return read(fd, size)

                with patch.object(os, 'read', tracked):
                    stamp = integrity.verify_tree(self.root, manifest)
                self.assertEqual(len(readers), limit)
                self.assertNotIn(threading.current_thread(), readers)
                self.assertTrue(all(not thread.is_alive() for thread in readers))
                self.assertEqual(json.dumps(stamp), json.dumps(expected))
        with patch.object(os, 'read', side_effect=AssertionError('metadata hit read data')):
            reused = integrity.verify_tree(self.root, manifest, full=False, stamp=stamp)
        self.assertEqual(json.dumps(reused), json.dumps({**expected, 'method': 'metadata'}))

    def test_chunk_advice_covers_exact_reads_including_short_tail_and_empty_file(self):
        limit = 4 * 1024 * 1024
        manifest = self.snapshot(b'a' * (limit + 7), b'')
        calls = []

        def advise(fd, offset, length, advice):
            calls.append((os.fstat(fd).st_ino, offset, length, advice))

        with patch.object(os, 'posix_fadvise', advise):
            integrity.verify_tree(self.root, manifest)
        inode = (self.root / 'part-0').stat().st_ino
        self.assertEqual(calls, [(inode, 0, limit, os.POSIX_FADV_DONTNEED),
                                 (inode, limit, 7, os.POSIX_FADV_DONTNEED)])

    def test_unsupported_advice_does_not_bypass_integrity_or_mask_read_errors(self):
        manifest = self.snapshot(b'abc', b'def')
        with patch.object(os, 'posix_fadvise', side_effect=OSError(errno.EOPNOTSUPP, 'unsupported')):
            integrity.verify_tree(self.root, manifest)
            (self.root / 'part-1').write_bytes(b'bad')
            with self.assertRaisesRegex(integrity.StorageError, 'SHA-256 differs: part-1'):
                integrity.verify_tree(self.root, manifest)
        with patch.object(os, 'read', side_effect=OSError(errno.EIO, 'failed read')):
            with self.assertRaisesRegex(integrity.StorageError, 'part-0: failed read'):
                integrity.verify_tree(self.root, manifest)

    def test_workers_request_idle_and_only_the_allowed_slow_cpus(self):
        manifest = self.snapshot(b'a', b'b')
        topology = self.root.parent / 'topology'
        for cpu, capacity in ((2, 500), (4, 500), (6, 500), (9, 1000)):
            directory = topology / f'cpu{cpu}'
            directory.mkdir(parents=True)
            (directory / 'cpu_capacity').write_text(str(capacity))
        cpus = list(topology.glob('cpu*/cpu_capacity'))
        changes = []

        def record(*args):
            self.assertIsNot(threading.current_thread(), threading.main_thread())
            changes.append(args)

        with patch.object(Path, 'glob', return_value=cpus), \
                patch.object(os, 'sched_getaffinity', return_value={2, 6, 9}), \
                patch.object(os, 'sched_setaffinity', record), \
                patch.object(os, 'sched_setscheduler', record):
            integrity.verify_tree(self.root, manifest)
            self.assertEqual(changes.count((0, {2, 6})), 2)
            self.assertEqual(changes.count((0, os.SCHED_IDLE, os.sched_param(0))), 2)
            (topology / 'cpu2' / 'cpu_capacity').write_text('unknown')
            self.assertEqual(integrity._slow_cpus(), set())

    def test_restricted_scheduler_and_missing_advice_still_verify(self):
        manifest = self.snapshot(b'abc')
        with patch.object(integrity, '_slow_cpus', return_value={3}), \
                patch.object(os, 'sched_setaffinity', side_effect=PermissionError), \
                patch.object(os, 'sched_setscheduler', side_effect=PermissionError), \
                patch.object(os, 'setpriority', side_effect=PermissionError) as nice, \
                patch.object(os, 'posix_fadvise', None):
            self.assertEqual(integrity.verify_tree(self.root, manifest)['method'], 'sha256')
            nice.assert_called_once_with(os.PRIO_PROCESS, 0, 19)
            (self.root / 'part-0').write_bytes(b'bad')
            with self.assertRaisesRegex(integrity.StorageError, 'SHA-256 differs: part-0'):
                integrity.verify_tree(self.root, manifest)

    def test_in_place_mutation_after_read_is_rejected_even_when_read_digest_matches(self):
        manifest = self.snapshot(b'abc', b'def')
        target = self.root / 'part-1'
        before = target.stat()
        read = os.read

        def mutate(fd, size):
            data = read(fd, size)
            if data and os.fstat(fd).st_ino == before.st_ino:
                target.write_bytes(b'bad')
                os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
            return data

        with patch.object(os, 'read', mutate):
            with self.assertRaisesRegex(integrity.StorageError, 'changed during verification: part-1'):
                integrity.verify_tree(self.root, manifest)

    def test_replacement_after_a_worker_finishes_is_rejected_on_reopen(self):
        manifest = self.snapshot(b'abc', b'def')
        checked = integrity._hash_snapshot_file

        def replace(root_fd, item, fingerprint, cancelled):
            checked(root_fd, item, fingerprint, cancelled)
            if item['path'] == 'part-0':
                new = self.root.parent / 'replacement'
                new.write_bytes(b'abc')
                new.replace(self.root / 'part-0')

        with patch.object(integrity, '_hash_snapshot_file', replace):
            with self.assertRaisesRegex(integrity.StorageError, 'changed during verification: part-0'):
                integrity.verify_tree(self.root, manifest)

    def test_first_manifest_error_wins_and_stops_queued_work(self):
        manifest = self.snapshot(b'abc', b'def', b'ghi')
        os.environ['PULSAR_VERIFY_THREADS'] = '2'
        for name in ('part-0', 'part-1'):
            (self.root / name).write_bytes(b'bad')
        checked = integrity._hash_snapshot_file
        second_failed = threading.Event()
        completed = []

        def reversed_order(root_fd, item, fingerprint, cancelled):
            if item['path'] == 'part-0':
                self.assertTrue(second_failed.wait(5))
            try:
                checked(root_fd, item, fingerprint, cancelled)
            finally:
                completed.append(item['path'])
                second_failed.set()

        with patch.object(integrity, '_hash_snapshot_file', reversed_order):
            with self.assertRaisesRegex(integrity.StorageError, 'SHA-256 differs: part-0'):
                integrity.verify_tree(self.root, manifest)
        self.assertEqual(completed, ['part-1', 'part-0'])
