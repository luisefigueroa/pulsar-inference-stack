import contextlib
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import time
import unittest
from unittest.mock import patch

from release_spec import build_snapshot_manifest
from model_library.integrity import StorageError, atomic_json, read_json, verify_tree
from model_library.local import (begin_staging, copy_files, copy_snapshot, finish_staging,
                                 location, payload, restore, verify_archive)
from model_library.state import Store, ensure_directory



def renameat2_rejected(rejected):
    """Run publication as on a filesystem without RENAME_NOREPLACE, such as NFSv3."""
    return (patch('model_library.integrity._renameat2_no_replace', return_value=False)
            if rejected else contextlib.nullcontext())


class IntegrityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.source = self.base / 'source'
        self.source.mkdir()
        (self.source/'config.json').write_bytes(b'{"model_type":"fixture"}\n')
        (self.source/'weights.bin').write_bytes(b'fixture weights')
        self.manifest = build_snapshot_manifest(model_id='test/model', snapshot_revision='a'*40,
            files=[{'path': p.name, 'size': p.stat().st_size, 'sha256': hashlib.sha256(p.read_bytes()).hexdigest()}
                   for p in self.source.iterdir()])

    def test_full_verify_and_metadata_fast_path(self):
        stamp = verify_tree(self.source, self.manifest)
        self.assertEqual(stamp['method'], 'sha256')
        self.assertEqual(verify_tree(self.source, self.manifest, stamp=stamp, full=False)['method'], 'metadata')

    def staging(self):
        stage = begin_staging(self.base / 'views')
        copy_files(self.source, payload(stage, self.manifest), self.manifest)
        return stage, stage.parent / 'accepted'

    def test_staging_rename_reuses_one_hash_and_binds_final_path(self):
        stage, destination = self.staging()
        from model_library import integrity
        with patch.object(integrity.os, 'read', wraps=os.read) as reads:
            checked = finish_staging(stage, destination, self.manifest, reuse_verification=True)
        # Each small file is read once for bytes and once for EOF.
        self.assertEqual(reads.call_count, 2 * self.manifest['file_count'])
        self.assertEqual(checked['method'], 'metadata')
        self.assertEqual(checked['path'], str(payload(destination, self.manifest)))
        self.assertEqual(verify_tree(checked['path'], self.manifest, stamp=checked,
                                     full=False)['method'], 'metadata')

    def test_staging_mutation_or_replacement_during_rename_is_rejected(self):
        from model_library.integrity import rename_no_replace
        import shutil
        for replace, fallback in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(replace=replace, fallback=fallback), renameat2_rejected(fallback):
                stage, destination = self.staging()
                destination = destination.with_name(f"{'replace' if replace else 'modify'}-{fallback}")

                def changed_rename(source, target):
                    rename_no_replace(source, target)
                    tree = payload(target, self.manifest)
                    if replace:
                        tree.rename(tree.with_name('displaced'))
                        shutil.copytree(tree.with_name('displaced'), tree)
                    weights = tree / 'weights.bin'
                    original = weights.stat()
                    weights.write_bytes(b'Fixture weights')
                    os.utime(weights, ns=(original.st_atime_ns, original.st_mtime_ns))

                with patch('model_library.local.rename_no_replace', side_effect=changed_rename):
                    with self.assertRaisesRegex(StorageError, 'SHA-256'):
                        finish_staging(stage, destination, self.manifest, reuse_verification=True)

    def test_staging_fallback_keeps_the_verified_tree_identity(self):
        stage, destination = self.staging()
        staged = os.stat(payload(stage, self.manifest))
        with patch('model_library.integrity._renameat2_no_replace', return_value=False):
            checked = finish_staging(stage, destination, self.manifest, reuse_verification=True)
        published = os.stat(payload(destination, self.manifest))
        self.assertEqual((published.st_ino, published.st_ctime_ns), (staged.st_ino, staged.st_ctime_ns))
        self.assertEqual(checked['method'], 'metadata')
        self.assertFalse(stage.exists())
        self.assertEqual(read_json(destination / 'manifest.json'), self.manifest)

    def test_archive_copy_reuses_the_staged_hash_after_publication(self):
        for fallback in (False, True):
            with self.subTest(fallback=fallback), renameat2_rejected(fallback):
                _, stamp = copy_snapshot(self.source, self.base/f'archive-{fallback}', self.manifest, archive=True)
                self.assertEqual(stamp['method'], 'metadata')
        _, stamp = copy_snapshot(self.source, self.base/'home', self.manifest)
        self.assertEqual(stamp['method'], 'sha256')

    def test_publish_archive_reuses_the_staged_hash_after_publication(self):
        from model_library import integrity, node
        archive = self.base/'archive'
        archive.mkdir()
        request = dict(manifest=self.manifest, home_root=str(self.base/'home'),
                       view_root=str(self.base/'views'), archive_root=str(archive))
        stage = node.run({**request, 'operation': 'begin-archive'})
        copy_files(self.source, Path(stage['path']), self.manifest, archive=True)
        methods = []

        def verify(*args, **kwargs):
            result = integrity.verify_tree(*args, **kwargs)
            methods.append(result['method'])
            return result
        with patch('model_library.integrity._renameat2_no_replace', return_value=False), \
                patch('model_library.local.verify_tree', new=verify):
            self.assertTrue(node.run({**request, 'operation': 'publish-archive', 'stage': stage['stage']})['verified'])
        self.assertEqual(methods[:2], ['sha256', 'metadata'])

    def test_full_audit_reads_again_despite_valid_stamp(self):
        stamp = verify_tree(self.source, self.manifest)
        from model_library import integrity
        with patch.object(integrity.os, 'read', wraps=os.read) as reads:
            checked = verify_tree(self.source, self.manifest, stamp=stamp, full=True)
        self.assertEqual(reads.call_count, 2 * self.manifest['file_count'])
        self.assertEqual(checked['method'], 'sha256')

    def test_same_size_corruption_refuses_even_with_previous_stamp(self):
        stamp = verify_tree(self.source, self.manifest)
        (self.source/'weights.bin').write_bytes(b'Fixture weights')
        with self.assertRaisesRegex(StorageError, 'SHA-256'):
            verify_tree(self.source, self.manifest, stamp=stamp, full=False)

    def test_extra_or_missing_file_refuses(self):
        (self.source/'extra').write_bytes(b'x')
        with self.assertRaisesRegex(StorageError, 'file set'):
            verify_tree(self.source, self.manifest)
        (self.source/'extra').unlink()
        (self.source/'weights.bin').unlink()
        with self.assertRaisesRegex(StorageError, 'file set'):
            verify_tree(self.source, self.manifest)

    def test_symlink_file_and_directory_refuse(self):
        (self.source/'weights.bin').unlink()
        (self.source/'weights.bin').symlink_to('/etc/passwd')
        with self.assertRaisesRegex(StorageError, 'link or special'):
            verify_tree(self.source, self.manifest)
        linked = self.base/'linked'
        linked.symlink_to(self.source)
        with self.assertRaises(StorageError):
            verify_tree(linked, self.manifest)

    def test_replaced_tree_does_not_use_old_stamp(self):
        stamp = verify_tree(self.source, self.manifest)
        moved = self.base/'old'
        self.source.rename(moved)
        import shutil
        shutil.copytree(moved, self.source)
        checked = verify_tree(self.source, self.manifest, stamp=stamp, full=False)
        self.assertEqual(checked['method'], 'sha256')

    def test_archive_restore_without_receipt_controller_or_hub(self):
        archive = self.base/'archive'
        hub, _ = copy_snapshot(self.source, archive, self.manifest, archive=True)
        self.assertTrue(verify_archive(archive, self.manifest)['verified'])
        target, stamp = restore(archive, self.base/'new-home', self.manifest)
        self.assertEqual((payload(target,self.manifest)/'weights.bin').read_bytes(), b'fixture weights')
        self.assertEqual(stamp['snapshot_manifest_id'], self.manifest['manifest_id'])
        self.assertTrue(hub.exists())

    def test_archive_fallback_publishes_complete_manifest_last_tree(self):
        from unittest.mock import patch
        archive = self.base / 'fallback-archive'
        with patch('model_library.integrity._renameat2_no_replace', return_value=False):
            hub, _ = copy_snapshot(self.source, archive, self.manifest, archive=True)
        self.assertEqual(read_json(hub / 'manifest.json'), self.manifest)
        self.assertTrue(verify_archive(archive, self.manifest)['verified'])
        self.assertFalse(any(path.name.startswith('.pending-')
                             for path in (archive / 'pulsar-snapshots').iterdir()))

    def test_existing_archive_is_reverified_never_overwritten(self):
        archive = self.base/'archive'
        hub, _ = copy_snapshot(self.source, archive, self.manifest, archive=True)
        (payload(hub,self.manifest)/'weights.bin').write_bytes(b'bad')
        with self.assertRaises(StorageError):
            copy_snapshot(self.source, archive, self.manifest, archive=True)
        self.assertEqual((payload(hub,self.manifest)/'weights.bin').read_bytes(), b'bad')

    def test_archive_cannot_be_nested_in_removable_home_metadata(self):
        hub, _ = copy_snapshot(self.source, self.base/'home', self.manifest)
        with self.assertRaisesRegex(StorageError, 'overlap'):
            copy_snapshot(payload(hub,self.manifest),hub,self.manifest,archive=True)
        self.assertFalse((hub/'pulsar-snapshots').exists())

    def test_removal_refuses_nested_recovery_files_even_if_created_externally(self):
        from model_library.local import remove_managed_hub
        hub, stamp = copy_snapshot(self.source,self.base/'home',self.manifest)
        archive=hub/'operator-data'/'pulsar-snapshots'
        archive.mkdir(parents=True)
        recovery=archive/'keep.bin'; recovery.write_bytes(b'recovery data')
        with self.assertRaisesRegex(StorageError, 'archive namespace'):
            remove_managed_hub(hub,self.base/'home',self.manifest,verification=stamp)
        self.assertEqual(recovery.read_bytes(),b'recovery data')
        self.assertTrue(payload(hub,self.manifest).is_dir())

    def test_removal_refuses_nested_mount_before_deleting_files(self):
        from model_library.local import remove_managed_hub
        from unittest.mock import patch
        hub, stamp = copy_snapshot(self.source,self.base/'home',self.manifest)
        fake=f'1 0 8:1 / {hub}/mounted rw - ext4 /dev/example rw\n'
        with patch.object(Path,'read_text',return_value=fake):
            with self.assertRaisesRegex(StorageError,'mounted storage'):
                remove_managed_hub(hub,self.base/'home',self.manifest,verification=stamp)
        self.assertTrue(payload(hub,self.manifest).is_dir())

    def test_bad_copy_never_publishes_home(self):
        (self.source/'weights.bin').write_bytes(b'corrupt')
        with self.assertRaises(StorageError):
            copy_snapshot(self.source, self.base/'home', self.manifest)
        self.assertFalse(location(self.base/'home',self.manifest).exists())

    def test_atomic_json_refuses_symlink_and_duplicate_fields(self):
        p=self.base/'record.json'
        p.write_text('{"a":1,"a":2}')
        with self.assertRaisesRegex(StorageError,'duplicate'):
            read_json(p)
        p.unlink(); p.symlink_to(self.source/'config.json')
        with self.assertRaises(StorageError):
            atomic_json(p,{'a':3})
        self.assertEqual((self.source/'config.json').read_bytes(),b'{"model_type":"fixture"}\n')

    def test_store_does_not_follow_internal_namespace_links(self):
        root=self.base/'state'; root.mkdir()
        (root/'homes').symlink_to(self.source)
        with self.assertRaises(StorageError):
            Store(root).put('homes','b'*64,{'unsafe':True})

    def test_rename_no_replace_fallback_publishes_absent_destination(self):
        from unittest.mock import patch
        from model_library.integrity import rename_no_replace
        parent = self.base / 'publish'
        parent.mkdir()
        stage = parent / '.pending-stage'
        dest = parent / 'published'
        stage.mkdir()
        (stage / 'marker').write_bytes(b'ok')
        with patch('model_library.integrity._renameat2_no_replace', return_value=False):
            rename_no_replace(stage, dest)
        self.assertFalse(stage.exists())
        self.assertEqual((dest / 'marker').read_bytes(), b'ok')

    def test_rename_no_replace_fallback_refuses_existing_destination(self):
        from unittest.mock import patch
        from model_library.integrity import rename_no_replace
        parent = self.base / 'occupied'
        parent.mkdir()
        stage = parent / '.pending-stage'
        dest = parent / 'published'
        stage.mkdir()
        dest.mkdir()
        (dest / 'keep').write_bytes(b'original')
        with patch('model_library.integrity._renameat2_no_replace', return_value=False):
            with self.assertRaisesRegex(StorageError, 'without replacement'):
                rename_no_replace(stage, dest)
        self.assertTrue(stage.is_dir())
        self.assertEqual((dest / 'keep').read_bytes(), b'original')

    def test_rename_no_replace_fallback_never_replaces_a_directory_inside_the_reservation(self):
        from model_library import integrity
        for content in (False, True):
            with self.subTest(content=content):
                parent = self.base / f'intruder-{content}'
                parent.mkdir()
                stage = parent / '.pending-stage'
                dest = parent / 'published'
                (stage / 'snapshots').mkdir(parents=True)
                (stage / 'snapshots' / 'payload').write_bytes(b'candidate')
                real_mkdir = os.mkdir

                def intruding_mkdir(name, mode=0o777, *, dir_fd=None):
                    real_mkdir(name, mode, dir_fd=dir_fd)
                    if name == dest.name:
                        # Another writer creates the same subdirectory inside the reservation.
                        (dest / 'snapshots').mkdir()
                        if content:
                            (dest / 'snapshots' / 'keep').write_bytes(b'intruder')

                with patch.object(integrity, '_renameat2_no_replace', return_value=False), \
                        patch.object(integrity.os, 'mkdir', side_effect=intruding_mkdir):
                    with self.assertRaisesRegex(StorageError, 'without replacement'):
                        integrity.rename_no_replace(stage, dest)
                self.assertEqual((stage / 'snapshots' / 'payload').read_bytes(), b'candidate')
                self.assertEqual(sorted(p.name for p in (dest / 'snapshots').iterdir()),
                                 ['keep'] if content else [])

    def test_rename_no_replace_fallback_keeps_a_directory_created_after_the_check(self):
        from model_library import integrity
        parent = self.base / 'late-intruder'
        parent.mkdir()
        stage = parent / '.pending-stage'
        dest = parent / 'published'
        (stage / 'snapshots').mkdir(parents=True)
        (stage / 'snapshots' / 'payload').write_bytes(b'candidate')
        os.chmod(stage, 0o755)
        real_rename = os.rename
        modes = []

        def late_rename(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
            # Another writer fills the name after the absence check.
            modes.append(stat.S_IMODE(os.stat(dest).st_mode))
            (dest / 'snapshots').mkdir()
            (dest / 'snapshots' / 'keep').write_bytes(b'intruder')
            return real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

        with patch.object(integrity, '_renameat2_no_replace', return_value=False), \
                patch.object(integrity.os, 'rename', side_effect=late_rename):
            with self.assertRaisesRegex(StorageError, 'without replacement'):
                integrity.rename_no_replace(stage, dest)
        self.assertEqual(modes, [0o700])
        self.assertEqual((dest / 'snapshots' / 'keep').read_bytes(), b'intruder')
        self.assertEqual((stage / 'snapshots' / 'payload').read_bytes(), b'candidate')

    def test_rename_no_replace_fallback_restores_the_staged_mode_before_the_manifest(self):
        from model_library import integrity
        parent = self.base / 'mode'
        parent.mkdir()
        stage = parent / '.pending-stage'
        dest = parent / 'published'
        (stage / 'snapshots').mkdir(parents=True)
        (stage / 'manifest.json').write_bytes(b'{}')
        os.chmod(stage, 0o775)
        real_link = os.link
        modes = {}

        def recording_link(src, dst, **kwargs):
            modes[dst] = stat.S_IMODE(os.stat(dest).st_mode)
            return real_link(src, dst, **kwargs)
        with patch.object(integrity, '_renameat2_no_replace', return_value=False), \
                patch.object(integrity.os, 'link', side_effect=recording_link):
            integrity.rename_no_replace(stage, dest)
        self.assertEqual(modes, {'manifest.json': 0o775})
        self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o775)
        self.assertTrue((dest / 'snapshots').is_dir())

    def test_rename_no_replace_fallback_without_the_staged_mode_never_looks_published(self):
        from model_library import integrity
        parent = self.base / 'mode-failure'
        parent.mkdir()
        stage = parent / '.pending-stage'
        dest = parent / 'published'
        (stage / 'snapshots').mkdir(parents=True)
        (stage / 'manifest.json').write_bytes(b'{}')
        with patch.object(integrity, '_renameat2_no_replace', return_value=False), \
                patch.object(integrity.os, 'fchmod', side_effect=PermissionError(1, 'Operation not permitted')):
            with self.assertRaisesRegex(StorageError, 'without replacement'):
                integrity.rename_no_replace(stage, dest)
        self.assertFalse((dest / 'manifest.json').exists())
        self.assertEqual((stage / 'manifest.json').read_bytes(), b'{}')

    def test_rename_no_replace_fallback_refuses_concurrent_destination(self):
        from unittest.mock import patch
        from model_library import integrity
        parent = self.base / 'racing-publish'
        parent.mkdir()
        stage = parent / '.pending-stage'
        dest = parent / 'published'
        stage.mkdir()
        (stage / 'payload').write_bytes(b'candidate')
        real_mkdir = os.mkdir
        raced = False

        def competing_mkdir(name, mode=0o777, *, dir_fd=None):
            nonlocal raced
            if name == dest.name and dir_fd is not None and not raced:
                raced = True
                real_mkdir(name, mode, dir_fd=dir_fd)
                destination_fd = os.open(
                    name, os.O_RDONLY | os.O_DIRECTORY, dir_fd=dir_fd)
                try:
                    fd = os.open('keep', os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                                 0o600, dir_fd=destination_fd)
                    try:
                        os.write(fd, b'concurrent')
                    finally:
                        os.close(fd)
                finally:
                    os.close(destination_fd)
            return real_mkdir(name, mode, dir_fd=dir_fd)

        with patch.object(integrity, '_renameat2_no_replace', return_value=False), \
                patch.object(integrity.os, 'mkdir', side_effect=competing_mkdir):
            with self.assertRaisesRegex(StorageError, 'without replacement'):
                integrity.rename_no_replace(stage, dest)
        self.assertTrue(stage.is_dir())
        self.assertEqual((stage / 'payload').read_bytes(), b'candidate')
        self.assertEqual((dest / 'keep').read_bytes(), b'concurrent')


def record_hashes(*modules):
    """Record the method of every tree verification made through these modules."""
    from model_library import integrity
    methods = []

    def verify(*args, **kwargs):
        result = integrity.verify_tree(*args, **kwargs)
        methods.append(result['method'])
        return result
    patches = [patch(f'{module}.verify_tree', new=verify) for module in modules]
    return methods, patches


class ArchiveHashPasses(unittest.TestCase):
    """Publishing an archive hashes the destination tree in full once, before the
    rename; the check after it and the archive verification result reuse it."""

    def request(self, operation, **extra):
        return dict(operation=operation, manifest=self.manifest, home_root=str(self.base/'home'),
                    view_root=str(self.base/'views'), archive_root=str(self.archive), **extra)

    def run_counted(self, request):
        from model_library import node
        methods, patches = record_hashes('model_library.local')
        with contextlib.ExitStack() as stack:
            for active in patches:
                stack.enter_context(active)
            return node.run(request), methods

    def setUp(self):
        IntegrityTests.setUp(self)
        self.archive = self.base/'archive'
        self.archive.mkdir()

    def check_result(self, result):
        self.assertEqual({k: result[k] for k in ('schema_version', 'kind', 'snapshot_manifest_id', 'verified',
                                                 'file_count', 'total_bytes')},
                         {'schema_version': 1, 'kind': 'pulsar-archive-verification',
                          'snapshot_manifest_id': self.manifest['manifest_id'], 'verified': True,
                          'file_count': self.manifest['file_count'],
                          'total_bytes': self.manifest['total_bytes']})

    def test_archive_operation_does_not_hash_the_published_archive_again(self):
        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                if fallback:
                    self.archive = self.base/'fallback-archive'
                    self.archive.mkdir()
                with (patch('model_library.integrity._renameat2_no_replace', return_value=False)
                      if fallback else contextlib.nullcontext()):
                    result, methods = self.run_counted(self.request('archive', path=str(self.source)))
                self.assertEqual(methods, ['sha256', 'metadata', 'metadata'])
                self.check_result(result)
                self.assertEqual(result['hub_path'], str(location(self.archive, self.manifest, archive=True)))

    def test_existing_archive_is_hashed_once(self):
        copy_snapshot(self.source, self.archive, self.manifest, archive=True)
        result, methods = self.run_counted(self.request('archive', path=str(self.source)))
        self.assertEqual(methods, ['sha256', 'metadata'])
        self.check_result(result)

    def test_publish_archive_does_not_hash_the_published_archive_again(self):
        from model_library import node
        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                self.archive = self.base/f'archive-{fallback}'
                self.archive.mkdir()
                stage = node.run(self.request('begin-archive'))
                copy_files(self.source, Path(stage['path']), self.manifest, archive=True)
                with (patch('model_library.integrity._renameat2_no_replace', return_value=False)
                      if fallback else contextlib.nullcontext()):
                    result, methods = self.run_counted(self.request('publish-archive', stage=stage['stage']))
                self.assertEqual(methods, ['sha256', 'metadata', 'metadata'])
                self.check_result(result)

    def test_archive_check_without_a_stamp_is_a_full_audit(self):
        copy_snapshot(self.source, self.archive, self.manifest, archive=True)
        result, methods = self.run_counted(self.request('archive-verify'))
        self.assertEqual(methods, ['sha256'])
        self.check_result(result)

    def test_change_after_the_stamp_is_hashed_and_refused(self):
        hub, stamp = copy_snapshot(self.source, self.archive, self.manifest, archive=True)
        weights = payload(hub, self.manifest)/'weights.bin'
        original = weights.stat()
        time.sleep(0.05)  # let ctime advance past a coarse filesystem clock
        weights.write_bytes(b'Fixture weights')
        os.utime(weights, ns=(original.st_atime_ns, original.st_mtime_ns))
        with self.assertRaisesRegex(StorageError, 'SHA-256'):
            verify_archive(self.archive, self.manifest, stamp=stamp)


class RestoreReadsTheArchiveOnce(unittest.TestCase):
    setUp = IntegrityTests.setUp

    def archived(self):
        archive = self.base/'archive'
        hub, _ = copy_snapshot(self.source, archive, self.manifest, archive=True)
        return archive, payload(hub, self.manifest)

    def test_inspection_checks_files_and_sizes_without_reading_contents(self):
        from model_library.local import inspect_archive
        archive, _ = self.archived()
        with patch('model_library.integrity.os.read', side_effect=AssertionError('file contents read')):
            result = inspect_archive(archive, self.manifest)
        self.assertEqual((result['kind'], result['contents_checked']), ('pulsar-archive-inspection', False))

    def test_inspection_refuses_a_wrong_file_set_size_or_manifest(self):
        from model_library.local import inspect_archive
        archive, files = self.archived()
        weights = files/'weights.bin'
        cases = (
            ('file set', lambda: (files/'extra').write_bytes(b'x'), lambda: (files/'extra').unlink()),
            ('file set', lambda: weights.rename(files/'moved'), lambda: (files/'moved').rename(weights)),
            ('size differs', lambda: weights.write_bytes(b'short'), lambda: weights.write_bytes(b'fixture weights')),
        )
        for message, damage, repair in cases:
            with self.subTest(message=message):
                weights.chmod(0o644)
                damage()
                with self.assertRaisesRegex(StorageError, message):
                    inspect_archive(archive, self.manifest)
                repair()
        other = dict(self.manifest, model_id='other/model')
        with self.assertRaises(StorageError):
            inspect_archive(archive, other)

    def test_restore_hashes_the_archive_only_while_copying(self):
        from model_library import integrity
        archive, files = self.archived()
        hashed = []

        def verify(path, *args, **kwargs):
            result = integrity.verify_tree(path, *args, **kwargs)
            hashed.append((str(path), result['method']))
            return result
        with patch('model_library.local.verify_tree', new=verify):
            target, stamp = restore(archive, self.base/'home', self.manifest)
        self.assertFalse([path for path, method in hashed if path == str(files) and method == 'sha256'])
        self.assertEqual(stamp['method'], 'sha256')
        verify_tree(payload(target, self.manifest), self.manifest)

    def test_restore_refuses_same_size_damage_and_publishes_no_home(self):
        archive, files = self.archived()
        weights = files/'weights.bin'
        weights.chmod(0o644)
        weights.write_bytes(b'Fixture weights')
        with self.assertRaisesRegex(StorageError, 'hash differs'):
            restore(archive, self.base/'home', self.manifest)
        self.assertFalse(location(self.base/'home', self.manifest).exists())

if __name__=='__main__':
    unittest.main()
