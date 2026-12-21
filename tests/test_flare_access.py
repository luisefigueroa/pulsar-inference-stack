"""Synthetic local files and storage records. No image, network or serving process."""
import base64
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
import struct
import tempfile
import unittest
from unittest.mock import patch

from model_library import flare_access as access, node
from model_library.integrity import StorageError, atomic_json, metadata, verify_tree
from model_library.local import home_record, location, payload, prepared_record
from model_library.planning import preparation_plan
from model_library.state import Store, ensure_directory, view_record_key
from release_spec import build_snapshot_manifest, flare, flare_requirements, pretty_json_bytes
from tests.support.model_library_fixture import Fixture
from tests.test_flare_plan import inputs


def package():
    draft, original, publisher, report = inputs()
    files = {item['path']: b'0123456789' for item in original['files']}
    files['development-publisher.json'] = publisher
    manifest = build_snapshot_manifest(
        model_id=original['model_id'], snapshot_revision=original['snapshot_revision'],
        files=[dict(path=name, size=len(data), sha256=hashlib.sha256(data).hexdigest())
               for name, data in files.items()])
    return flare.freeze(draft, manifest, publisher, report), manifest, files


def private_tree(root, files):
    for name, data in files.items():
        path = root / name
        ensure_directory(path.parent)
        path.write_bytes(data)
        path.chmod(0o600)


def attributes(path):
    return [(name, os.getxattr(path, name)) for name in os.listxattr(path) if name.startswith('system.posix_acl')]


def check_grant(test, path):
    folder = path.is_dir()
    test.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o750 if folder else 0o640)
    [(name, raw)] = attributes(path)
    test.assertEqual(name, 'system.posix_acl_access')
    test.assertEqual(raw[:4], b'\x02\0\0\0')
    rights = 5 if folder else 4
    test.assertEqual(list(struct.iter_unpack('<HHi', raw[4:])), [
        (1, 7 if folder else 6, -1), (2, rights, 10001), (4, 0, -1), (16, rights, -1), (32, 0, -1)])


class SnapshotAccess(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.files = {'model.safetensors': b'header', 'weights/rank-2/layer.bin': b'layer'}
        self.manifest = build_snapshot_manifest(
            model_id='example/prepared', snapshot_revision='a' * 40,
            files=[dict(path=name, size=len(data), sha256=hashlib.sha256(data).hexdigest())
                   for name, data in self.files.items()])
        self.path = payload(self.base / 'package', self.manifest)
        private_tree(self.path, self.files)
        self.paths = [self.path, *self.path.rglob('*')]
        self.stamp = verify_tree(self.path, self.manifest)
        self.header = self.path / 'model.safetensors'
        self.layer = self.path / 'weights/rank-2/layer.bin'

    def assert_private(self):
        for path in self.paths:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700 if path.is_dir() else 0o600)
            self.assertEqual(attributes(path), [])

    def test_private_allowed_for_staging_but_never_ready(self):
        access.check_stage(self.path, self.manifest)
        self.assertTrue(access.access_needed(self.path, self.manifest, stamp=self.stamp))
        with self.assertRaisesRegex(StorageError, '--grant-flare-access'):
            access.require_access(self.path, self.manifest)
        self.assert_private()

    def test_staging_checks_retained_files_empty_directories_and_foreign_entries(self):
        partial = payload(self.base / 'stage', self.manifest)
        private_tree(partial, {'model.safetensors': b'partial'})
        folder = ensure_directory(partial / 'weights/rank-2')
        access.check_stage(partial, self.manifest)
        for entry, unsafe in [(folder, 0o750), (partial / 'model.safetensors', 0o640)]:
            mode = stat.S_IMODE(entry.stat().st_mode)
            entry.chmod(unsafe)
            with self.assertRaisesRegex(StorageError, 'Unexpected Flare permissions'):
                access.check_stage(partial, self.manifest)
            entry.chmod(mode)
        (partial / 'foreign').mkdir(mode=0o700)
        with self.assertRaisesRegex(StorageError, 'unexpected snapshot directory'):
            access.check_stage(partial, self.manifest)

    def test_default_acl_masked_entry_and_unavailable_acl_are_never_replaced(self):
        for name, value in [(access.DEFAULT, b'existing'), (access.ACCESS, b'masked')]:
            with self.subTest(name=name), patch.object(os, 'getxattr', side_effect=lambda fd, key: value if key == name else None), \
                    patch.object(os, 'setxattr') as write, self.assertRaises(StorageError):
                access._grant(self.path, self.manifest, self.stamp)
            write.assert_not_called()
        with patch.object(os, 'getxattr', side_effect=OSError(errno.ENOTSUP, 'unsupported')), \
                self.assertRaisesRegex(StorageError, 'ACL support'):
            access.check_stage(self.path, self.manifest)
        self.assert_private()

    def test_wrong_owner_special_bits_links_and_mounts_fail_before_grant(self):
        with patch.object(os, 'geteuid', return_value=os.geteuid() + 1), self.assertRaisesRegex(StorageError, 'owned'):
            access.access_needed(self.path, self.manifest)
        self.layer.chmod(0o4600)
        with self.assertRaisesRegex(StorageError, 'permissions'):
            access._grant(self.path, self.manifest, self.stamp)
        self.layer.chmod(0o600)
        os.link(self.layer, self.base / 'another')
        with self.assertRaisesRegex(StorageError, 'linked'):
            access._grant(self.path, self.manifest, self.stamp)
        self.assert_private()
        (self.path / 'alias').symlink_to(self.header)
        with self.assertRaisesRegex(StorageError, 'link'):
            access.check_stage(self.path, self.manifest)

    def test_snapshot_mount_checks_cover_the_whole_package(self):
        for point in (self.path.parent.parent, self.path.parent, self.path, self.layer.parent, self.layer):
            mounts = f'1 0 0:1 / / rw - ext4 tmp rw\n2 1 0:1 / {point} rw - ext4 tmp rw'
            with self.subTest(point=point), patch.object(Path, 'read_text', return_value=mounts), \
                    self.assertRaisesRegex(StorageError, 'mount'):
                access.access_needed(self.path, self.manifest)
        with self.assertRaisesRegex(StorageError, 'revision'):
            access.access_needed(self.path.with_name('b' * 40), self.manifest)

    def test_stale_verification_cannot_authorize_a_changed_file(self):
        self.layer.write_bytes(b'other')
        with patch.object(os, 'setxattr') as write, self.assertRaisesRegex(StorageError, 'content verification'):
            access._grant(self.path, self.manifest, self.stamp)
        write.assert_not_called()

    def test_grant_is_exact_root_last_rehashed_then_idempotent(self):
        written = []
        apply = os.setxattr

        def trace(fd, *args):
            written.append(os.fstat(fd).st_ino)
            apply(fd, *args)

        with patch.object(os, 'setxattr', side_effect=trace):
            stamp = access._grant(self.path, self.manifest, self.stamp)
            self.assertEqual(access._grant(self.path, self.manifest, stamp), stamp)
        self.assertEqual(len(written), len(self.paths))
        self.assertEqual(written[-1], self.path.stat().st_ino)
        self.assertLess(written.index(self.layer.stat().st_ino), written.index(self.layer.parent.stat().st_ino))
        self.assertEqual(stamp['method'], 'sha256')
        for path in self.paths:
            check_grant(self, path)
        access.require_access(self.path, self.manifest, stamp=stamp)
        with self.assertRaisesRegex(StorageError, 'private staging'):
            access.check_stage(self.path, self.manifest)
        # A nested directory has no row in the content stamp.
        os.setxattr(self.layer.parent, access.ACCESS, access._acl(True, private=True))
        self.assertEqual(verify_tree(self.path, self.manifest, stamp=stamp, full=False)['method'], 'metadata')
        with self.assertRaisesRegex(StorageError, '--grant-flare-access'):
            access.require_access(self.path, self.manifest, stamp=stamp)
        with patch.object(os, 'setxattr', wraps=apply) as change:
            access._grant(self.path, self.manifest, stamp)
        self.assertEqual(change.call_count, 1)

    def test_failed_grant_rolls_back_only_this_pass_and_never_opens_the_group(self):
        os.setxattr(self.header, access.ACCESS, access._acl(False))
        stamp = verify_tree(self.path, self.manifest)
        apply = os.setxattr

        def denied(fd, *args):
            if os.fstat(fd).st_ino == self.path.stat().st_ino:
                raise OSError(errno.EPERM, 'denied')
            apply(fd, *args)

        with patch.object(os, 'setxattr', side_effect=denied), self.assertRaisesRegex(StorageError, 'Cannot grant'):
            access._grant(self.path, self.manifest, stamp)
        check_grant(self, self.header)
        for path in set(self.paths) - {self.header}:
            self.assertEqual(attributes(path), [])
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700 if path.is_dir() else 0o600)

    def test_replacement_after_grant_never_receives_a_permission_change(self):
        original = self.base / 'displaced'
        real_verify = verify_tree

        def replace(path, manifest, **options):
            self.header.rename(original)
            self.header.write_bytes(self.files['model.safetensors'])
            self.header.chmod(0o600)
            return real_verify(path, manifest, **options)

        with patch.object(access, 'verify_tree', side_effect=replace), \
                self.assertRaisesRegex(StorageError, 'changed while granting'):
            access._grant(self.path, self.manifest, self.stamp)
        self.assertEqual(attributes(original), [])
        self.assertEqual(stat.S_IMODE(original.stat().st_mode), 0o600)
        self.assert_private()

    def test_incomplete_rollback_reports_the_affected_path_and_restores_other_entries(self):
        apply = os.setxattr

        def partial(fd, name, value, flags):
            if flags == os.XATTR_REPLACE and os.fstat(fd).st_ino == self.header.stat().st_ino:
                raise OSError(errno.EPERM, 'denied')
            apply(fd, name, value, flags)

        with patch.object(os, 'setxattr', side_effect=partial), \
                patch.object(access, 'verify_tree', side_effect=StorageError('hash failure')), \
                self.assertRaisesRegex(StorageError, 'rollback incomplete.*model.safetensors'):
            access._grant(self.path, self.manifest, self.stamp)
        check_grant(self, self.header)
        self.assertEqual([path for path in self.paths if attributes(path)], [self.header])
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o700)

    def test_post_grant_hash_failure_restores_the_root_first(self):
        restored = []
        apply = os.setxattr

        def trace(fd, name, value, flags):
            if flags == os.XATTR_REPLACE:
                restored.append(os.fstat(fd).st_ino)
            apply(fd, name, value, flags)

        with patch.object(os, 'setxattr', side_effect=trace), \
                patch.object(access, 'verify_tree', side_effect=StorageError('hash failure')), \
                self.assertRaisesRegex(StorageError, 'hash failure'):
            access._grant(self.path, self.manifest, self.stamp)
        self.assertEqual(restored[0], self.path.stat().st_ino)
        self.assert_private()


class FlarePreparation(unittest.TestCase):
    def setUp(self):
        self.spec, self.manifest, self.files = package()
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home_root, self.view_root = self.base / 'homes', self.base / 'views'
        self.hub = location(self.home_root, self.manifest)
        self.path = payload(self.hub, self.manifest)
        private_tree(self.path, self.files)
        atomic_json(self.hub / 'manifest.json', self.manifest)
        self.home = home_record(self.manifest, 'n0', self.hub, verify_tree(self.path, self.manifest))
        self.view = prepared_record(self.home, spec_id=self.spec['spec_id'], topology_id='ring',
                                    rank=0, is_home_view=True)
        self.store = Store(self.view_root / '.pulsar-node')
        self.store.put('views', view_record_key(self.view), self.view)
        self.observed = {'node_id': 'n0', 'observable': True, 'containers': []}

    def request(self, **changes):
        request = dict(operation='grant-flare-view', spec=self.spec, view=self.view,
                       home_root=str(self.home_root), view_root=str(self.view_root),
                       observation=self.observed, allow_grant=True, manifest=self.manifest)
        return node.run({**request, **changes})

    def test_masked_foreign_user_added_after_review_is_preserved_and_blocks_every_write(self):
        self.assertEqual(self.request(operation='review-flare-view'), {'needs_grant': True})
        folder = self.path / 'weights/tp4/rank-2'
        # A different named user has read and search bits hidden behind a zero mask.
        entries = [(1, 7, -1), (2, 5, 10002), (4, 0, -1), (16, 0, -1), (32, 0, -1)]
        masked = struct.pack('<I', 2) + b''.join(struct.pack('<HHi', *row) for row in entries)
        os.setxattr(folder, access.ACCESS, masked)
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        with patch.object(os, 'setxattr') as write, self.assertRaisesRegex(StorageError, 'Unexpected Flare permissions'):
            self.request()
        write.assert_not_called()
        self.assertEqual(attributes(folder), [(access.ACCESS, masked)])
        self.assertEqual(attributes(self.path), [])

    def test_uid_mapping_distinguishes_missing_shifted_conflicting_and_unreadable(self):
        for text, expected in [
                ('0 0 4294967295', 'ok'), ('0 100000 10001\n10001 10001 1', 'ok'),
                ('1000 0 1', 'uid_unmapped'), ('0 0 10001', 'uid_unmapped'),
                ('0 100000 65536', 'uid_remapped'), ('10001 10002 1', 'uid_remapped'),
                ('0 0 4294967295\nbad', 'observation_unavailable'), ('0 0 0', 'observation_unavailable'),
                ('0 1 4294967295', 'observation_unavailable'), ('0 0 12345\n10001 0 1', 'observation_unavailable')]:
            with self.subTest(text=text):
                self.assertEqual(flare_requirements.uid_mapping(text, 1000), expected)
        self.assertEqual(flare_requirements.uid_mapping('0 0 4294967295', 10001), 'uid_conflict')
        with patch.object(os, 'geteuid', return_value=10001), self.assertRaisesRegex(StorageError, 'cannot also own'):
            access.require_grant_identity()
        for failure in (OSError('unavailable'), 'invalid'):
            with patch.object(Path, 'read_text', side_effect=[failure]), self.assertRaisesRegex(StorageError, 'Cannot check'):
                access.require_grant_identity()

    def test_missing_or_shifted_host_uid_blocks_the_home_and_new_copy_before_transfer(self):
        request = dict(operation='view-destination', manifest=self.manifest, view_root=str(self.view_root),
                       spec_id=self.spec['spec_id'], node_id='n1', flare_stage=True)
        for mapping in ('1000 0 1', '0 100000 65536', '0 0 10001', ''):
            with self.subTest(mapping=mapping), patch.object(Path, 'read_text', return_value=mapping):
                with self.assertRaisesRegex(StorageError, 'remapping'):
                    node.run(request)
                with self.assertRaisesRegex(StorageError, 'remapping'):
                    access.require_grant_identity()
        with patch.object(Path, 'read_text', return_value='0 100000 10001\n10001 10001 1'):
            access.require_grant_identity()
        with patch.object(access, 'require_grant_identity', side_effect=StorageError('unmapped')):
            with self.assertRaisesRegex(StorageError, 'unmapped'):
                self.request(operation='review-flare-view')
            with self.assertRaisesRegex(StorageError, 'unmapped'):
                self.request()
        self.assertEqual(attributes(self.path), [])

    def test_missing_destination_checked_at_preview_and_again_before_transfer(self):
        request = dict(manifest=self.manifest, view_root=str(self.view_root),
                       spec_id=self.spec['spec_id'], node_id='n1', flare_stage=True)
        for op in ('view-destination', 'begin-view'):
            with self.subTest(operation=op), patch.object(node, 'begin_staging') as stage:
                with patch.object(node, 'require_serving_filesystem', side_effect=StorageError('network storage')):
                    with self.assertRaisesRegex(StorageError, 'network storage'):
                        node.run(dict(request, operation=op))
                with patch.object(os, 'statvfs') as space:
                    space.return_value.f_flag = os.ST_RDONLY
                    with self.assertRaisesRegex(StorageError, 'read-only'):
                        node.run(dict(request, operation=op))
                with patch.object(os, 'access', return_value=False):
                    with self.assertRaisesRegex(StorageError, 'Cannot create'):
                        node.run(dict(request, operation=op))
                stage.assert_not_called()

    def test_grant_needs_explicit_authority_and_current_ownership(self):
        with patch.object(os, 'setxattr') as write:
            self.assertEqual(self.request(operation='review-flare-view'), {'needs_grant': True})
            with self.assertRaisesRegex(StorageError, 'Preview preparation'):
                self.request(allow_grant=False)
            with self.assertRaisesRegex(StorageError, 'ownership'):
                self.request(view={**self.view, 'rank': 1})
            with self.assertRaisesRegex(StorageError, 'exact selected'):
                self.request(view={**self.view, 'spec_id': 'c' * 64})
            with self.assertRaisesRegex(StorageError, 'managed home'):
                self.request(home_root=str(self.base / 'different'))
            with self.assertRaisesRegex(StorageError, 'observation'):
                self.request(observation=None)
            for source in (self.hub.parent, self.path, self.path / 'weights'):
                with self.subTest(source=source), self.assertRaisesRegex(StorageError, 'container mounts'):
                    self.request(observation={**self.observed, 'containers': [{'mounts': [str(source)]}]})
            another = {**self.view, 'spec_id': 'f' * 64}
            self.store.put('views', view_record_key(another), another)
            with self.assertRaisesRegex(StorageError, 'shared'):
                self.request()
            write.assert_not_called()

    def test_retry_plans_a_home_grant_only_for_an_exclusive_unmounted_copy(self):
        nodes = ['n0', 'n1', 'n2', 'n3']
        obs = [{**self.observed, 'view_verified': True, 'flare_access': {'needs_grant': True}}]
        obs.extend(dict(node_id=n, observable=True, containers=[], destination={'path': '/' + n, 'state': 'missing'})
                   for n in nodes[1:])
        budget = dict(available=100000, used=0, reserve=0, limit=100000)
        args = dict(spec=self.spec, home=self.home, node_ids=nodes, topology_id='ring', observations=obs,
                    views=[self.view], budgets={n: budget for n in nodes})
        preview = preparation_plan(**args)
        self.assertFalse(preview['eligible'])
        self.assertIn('--grant-flare-access', preview['blockers'][0])
        self.assertEqual([a['flare_access'] for a in preview['actions']], ['grant'] * 4)
        self.assertEqual(preview['actions'][0]['flare_grant'],
                         dict(path=self.home['path'], is_home_view=True, uid=10001, files='r--', directories='r-x'))
        for i in range(1, 4):
            self.assertEqual(preview['actions'][i]['flare_grant'],
                             dict(path=str(payload(Path(f'/n{i}'), self.manifest)), is_home_view=False,
                                  uid=10001, files='r--', directories='r-x'))
        args['grant_flare_access'] = True
        self.assertTrue(preparation_plan(**args)['eligible'])
        obs[1]['containers'] = [{'mounts': ['/n1']}]
        self.assertIn('container mounts', preparation_plan(**args)['blockers'][0])
        self.assertNotIn('flare_grant', preparation_plan(**args)['actions'][1])
        obs[1]['containers'] = []
        obs[1]['destination']['recorded'] = True
        self.assertFalse(preparation_plan(**args)['eligible'])
        obs[1]['destination']['retained_bytes'] = 0
        self.assertTrue(preparation_plan(**args)['eligible'])
        obs[1]['destination']['recorded'] = False
        args['views'].append({**self.view, 'spec_id': 'f' * 64})
        self.assertIn('shared', preparation_plan(**args)['blockers'][0])
        obs[0]['flare_access'] = {'needs_grant': False}
        self.assertEqual(preparation_plan(**args)['actions'][0]['flare_access'], 'verify')
        self.assertNotIn('flare_grant', preparation_plan(**args)['actions'][0])
        obs[0]['flare_access'] = {'error': 'unexpected permission'}
        self.assertIn('unexpected permission', preparation_plan(**args)['blockers'][0])

    def test_node_checks_retained_staging_before_removing_partial_files(self):
        request = dict(operation='begin-view', home_root=str(self.home_root), view_root=str(self.view_root),
                       manifest=self.manifest, spec_id=self.spec['spec_id'], node_id='n1', topology_id='ring',
                       rank=1, flare_stage=True)
        stage = Path(node.run(request)['path'])
        partial = stage / 'model.safetensors'
        partial.write_bytes(b'incomplete')
        partial.chmod(0o640)
        for op in ('view-destination', 'begin-view'):
            with self.assertRaisesRegex(StorageError, 'permissions'):
                node.run({**request, 'operation': op})
            self.assertEqual(partial.read_bytes(), b'incomplete')

    def test_valid_copy_cannot_fall_through_to_a_grant_if_a_directory_changes(self):
        view = {**self.view, **self.request()}
        folder = self.path / 'weights/tp4/rank-2'
        apply = os.setxattr

        def changed(path, manifest, **options):
            apply(folder, access.ACCESS, access._acl(True, private=True))
            return verify_tree(path, manifest, **options)

        with patch.object(access, 'verify_tree', side_effect=changed), patch.object(os, 'setxattr') as writes, \
                self.assertRaisesRegex(StorageError, '--grant-flare-access'):
            self.request(view=view, observation=None)
        writes.assert_not_called()
        self.assertEqual(attributes(folder), [])

    def test_home_grant_matches_exact_manifest_and_does_not_touch_other_paths(self):
        original = metadata((self.hub / 'manifest.json').stat())
        result = self.request()
        self.assertEqual(result['verification']['method'], 'sha256')
        self.assertEqual(metadata((self.hub / 'manifest.json').stat()), original)
        self.assertEqual(attributes(self.path.parent), [])
        for path in (self.path, *self.path.rglob('*')):
            check_grant(self, path)
        view = {**self.view, **result}
        self.assertEqual(self.request(operation='review-flare-view', view=view, allow_grant=False),
                         {'needs_grant': False})
        with self.assertRaisesRegex(StorageError, 'not requested'):
            self.request(view=view, allow_grant=False)


class FlarePreparationCLI(unittest.TestCase):
    def setUp(self):
        # The synthetic Hub writes private source files. The transfer double
        # records the exact mode option independently of this mask.
        self.addCleanup(os.umask, os.umask(0o077))
        self.f = Fixture(self.enterContext(tempfile.TemporaryDirectory()), 4)
        f = self.f
        from tests.test_copy_route import ring_topology, routes
        f.topology = ring_topology(self)
        for item, saved in zip(f.cfg['nodes'], f.topology['nodes']):
            item.update(node_id=saved['node_id'], alias=saved['ssh_host'], control_ip=saved['control']['ip'],
                        fabric_ip=saved['rdma'][0]['cidrs'][0].split('/')[0])
        f.cfg['routes'] = routes(f.topology)
        (f.root / 'topology.json').write_text(json.dumps(f.topology))
        f.write_env()
        f.spec, manifest, files = package()
        f.cfg.update(model_id=manifest['model_id'], revision=manifest['snapshot_revision'],
                     files={k: dict(data=base64.b64encode(v).decode(), lfs=True) for k, v in files.items()})
        f.save()
        overlay = json.loads((f.root / 'overlay.json').read_text())
        overlay['defaults']['served_name'] = f.spec['recipe']['engine']['core']['model_id']
        (f.root / 'overlay.json').write_text(json.dumps(overlay))
        f.spec_path.write_bytes(pretty_json_bytes(f.spec))
        # Acquisition and Prepare depend on storage access, even with no site files.
        f.env['PULSAR_FLARE_DIR'] = str(f.root / 'missing-parent' / 'site')
        result = f.acquire()
        self.assertFalse((f.root / 'missing-parent').exists())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(f.manifest_path.read_text()), manifest)
        self.home = Path(Store(f.state).home(manifest['manifest_id'])['path'])

    def public(self, operation, *flags):
        import subprocess
        import sys
        f = self.f
        return subprocess.run([sys.executable, str(f.repo / 'scripts/public_cli.py'), 'model', operation,
                               f.spec['spec_id'], '--spec-file', str(f.spec_path), *flags, '--json'],
                              cwd=f.repo, env=f.env, text=True, capture_output=True, timeout=240)

    def test_reordered_placement_and_wrong_operation_are_rejected_before_copy(self):
        f = self.f
        option = '--grant-flare-access'
        for operation, flags, message in [
                ('prepare', ['--placement-nodes', '0,3,2,1', '--yes'], 'original order'),
                ('info', [], 'applies only to prepare')]:
            rejected = f.run(operation, option, *flags, spec=True)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn(message, rejected.stderr)
        self.assertEqual(f.events('transfer'), [])
        self.assertEqual(attributes(self.home), [])

    def test_four_rank_permission_approval_review_interruption_and_recovery(self):
        f = self.f
        option = '--grant-flare-access'
        preview = self.public('prepare', '--plan')
        self.assertEqual(preview.returncode, 0, preview.stderr)
        blocked = json.loads(preview.stdout)['result']
        self.assertFalse(blocked['eligible'])
        self.assertIn(option, blocked['blockers'][0])
        self.assertEqual([a['flare_access'] for a in blocked['actions']], ['grant'] * 4)
        denied = self.public('prepare', '--yes')
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn(option, denied.stderr + denied.stdout)
        self.assertEqual(f.events('transfer'), [])
        self.assertEqual(attributes(self.home), [])
        preview = self.public('prepare', '--plan', option)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        reviewed = json.loads(preview.stdout)['result']
        self.assertTrue(reviewed['eligible'])
        self.assertEqual([a['flare_grant'] for a in reviewed['actions']],
                         [a['flare_grant'] for a in blocked['actions']])
        self.assertEqual(reviewed['actions'][0]['flare_grant']['path'], str(self.home))
        self.assertEqual(f.events('transfer'), [])
        self.assertEqual(attributes(self.home), [])
        self.assertNotIn('review_token', blocked)
        token = reviewed['review_token']
        self.assertRegex(token, '^[a-f0-9]{64}$')
        for args in (['--plan', option], ['--yes'], ['--yes', option, '--review-token', token]):
            error = self.public('prepare', *args, '--review-token', token)
            self.assertEqual(error.returncode, 2, error.stderr)
        drift = self.public('prepare', '--yes', option, '--review-token', 'a' * 64)
        self.assertNotEqual(drift.returncode, 0)
        self.assertIn('changed after review', drift.stderr + drift.stdout)
        self.assertEqual(f.events('transfer'), [])
        self.assertEqual(attributes(self.home), [])
        f.cfg['node_fault'] = dict(operation='review-flare-view', rank=3)
        f.save()
        failed = f.run('prepare', '--yes', option, '--review-token', token, spec=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn('Cannot verify Flare access', failed.stderr)
        self.assertNotIn('grant-flare-view', [e['operation'] for e in f.events('node-operation')])
        self.assertEqual(attributes(self.home), [])
        transfers = f.events('transfer')
        self.assertTrue(transfers)
        self.assertTrue(all('--chmod=Du=rwx,Dgo=,Fu=rw,Fgo=' in e['options'] for e in transfers))
        stale = self.public('prepare', '--yes', option, '--review-token', token)
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn('changed after review', stale.stderr + stale.stdout)
        self.assertEqual(attributes(self.home), [])
        f.cfg['node_fault'] = dict(operation='grant-flare-view', rank=2)
        f.save()
        failed = f.run('prepare', '--yes', option, spec=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn('Earlier grants may remain', failed.stderr)
        check_grant(self, self.home)
        self.assertNotEqual(f.run('info', '--for-launch', spec=True).returncode, 0)
        del f.cfg['node_fault']
        f.save()
        ready = self.public('prepare', '--yes', option)
        self.assertEqual(ready.returncode, 0, ready.stderr)
        self.assertEqual(json.loads(ready.stdout)['result'], {'prepared': 4, 'spec_id': f.spec['spec_id']})
        info = self.public('info', '--for-launch')
        self.assertEqual(info.returncode, 0, info.stderr)
        ranks = json.loads(info.stdout)['result']['ranks']
        self.assertEqual(len(ranks), 4)
        self.assertEqual([item['flare_grant']['path'] for item in reviewed['actions']], [r['path'] for r in ranks])
        for row in ranks:
            root = Path(row['path'])
            for path in (root, *root.rglob('*')):
                check_grant(self, path)
        self.assertEqual(f.events('transfer'), transfers)
        self.assertFalse((f.root / 'missing-parent').exists())
        self.assertEqual([e['rank'] for e in f.events('node-operation')
                          if e['operation'] == 'grant-flare-view'], [0, 1, 2, 2, 3])
        missing = Path(ranks[2]['path']) / 'weights/tp4/rank-2'
        os.setxattr(missing, access.ACCESS, access._acl(True, private=True))
        for args in [('info', '--for-launch'), ('check', '--full')]:
            rejected = f.run(*args, spec=True)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn(option, rejected.stderr + rejected.stdout)
            self.assertEqual(attributes(missing), [])
