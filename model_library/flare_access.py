"""Exact Linux access rules for the read-only Flare snapshot mount.

The only accepted states are private owner permissions and those same
permissions plus the pinned user. Never widen the mask of an existing ACL.
"""
from __future__ import annotations

from contextlib import ExitStack
import errno
import os
from pathlib import Path
import stat
import struct

from release_spec.flare_requirements import DIRECTORY_RIGHTS, FILE_RIGHTS, UID, uid_mapping

from .filesystem import mount_rows, require_serving_filesystem
from .integrity import StorageError, directory, file_at, file_names, metadata, read_json, verify_tree
from .local import location, payload
from .planning import container_references, require_observations
from .state import VIEW_IDENTITY_FIELDS, copy_references, validate_view, view_destination, view_record_key

ACCESS = 'system.posix_acl_access'
DEFAULT = 'system.posix_acl_default'


def require_grant_identity() -> None:
    """Reject a missing or shifted host UID before copying to a new node."""
    try:
        result = uid_mapping(Path('/proc/self/uid_map').read_text(), os.geteuid())
    except (OSError, ValueError) as exc:
        raise StorageError('Cannot check the Flare host user mapping') from exc
    if result == 'uid_conflict':
        raise StorageError(f'Flare user {UID} cannot also own the prepared files')
    if result == 'observation_unavailable':
        raise StorageError('Cannot check the Flare host user mapping')
    if result != 'ok':
        raise StorageError(f'Flare requires host user {UID} without user ID remapping')


def _acl(folder: bool, *, private=False) -> bytes:
    # Linux UAPI linux/posix_acl{,_xattr}.h. Version 2, little endian.
    # Owner, named user, owning group, group-class mask, everyone else.
    none = 0xffffffff
    rights = DIRECTORY_RIGHTS if folder else FILE_RIGHTS
    entries = [(1, 7 if folder else 6, none), (4, 0, none), (32, 0, none)]
    if not private:
        entries.insert(1, (2, rights, UID))
        entries.insert(3, (16, rights, none))
    return struct.pack('<I', 2) + b''.join(struct.pack('<HHI', *row) for row in entries)


def _attribute(fd: int, name: str) -> bytes | None:
    try:
        return os.getxattr(fd, name)
    except OSError as exc:
        if exc.errno == errno.ENODATA:
            return None
        raise StorageError(f'Cannot inspect Flare access rules. Check Linux ACL support ({exc.strerror}).') from exc


def _entry(fd: int, folder: bool, name: str) -> tuple[list[int], bool]:
    st = os.fstat(fd)
    if st.st_uid != os.geteuid() or st.st_uid == UID:
        raise StorageError(f'Flare needs a private snapshot owned by the preparation account at {name!a}')
    if folder:
        if _attribute(fd, DEFAULT) is not None:
            raise StorageError(f'Flare refuses a default access list at {name!a}')
    elif st.st_nlink != 1:
        raise StorageError(f'Flare refuses a linked file at {name!a}')
    access = _attribute(fd, ACCESS)
    mode = stat.S_IMODE(st.st_mode)
    private = 0o700 if folder else 0o600
    mask = DIRECTORY_RIGHTS if folder else FILE_RIGHTS
    granted = access == _acl(folder) and mode == private | (mask << 3)
    if not granted and (access is not None or mode != private):
        raise StorageError(f'Unexpected Flare permissions at {name!a}. Review ownership, mode and access lists.')
    if metadata(os.fstat(fd)) != metadata(st):
        raise StorageError(f'Flare permissions changed during inspection at {name!a}')
    return metadata(st), granted


def _scan(path: Path, manifest: dict, *, staging=False, stamp=None) -> dict:
    """Check all manifest entries, including every directory omitted by a content stamp."""
    hub = path.parent.parent
    if path != payload(hub, manifest):
        raise StorageError('Flare snapshot path does not match the selected revision')
    try:
        mountinfo = Path('/proc/self/mountinfo').read_text()
    except OSError as exc:
        raise StorageError('Cannot inspect Flare storage mounts') from exc
    require_serving_filesystem(path, mountinfo=mountinfo)
    if any(point == hub or hub in point.parents for point, _ in mount_rows(mountinfo)):
        raise StorageError('A Flare package must not cross a mount boundary')
    files = {row['path'] for row in manifest['files']}
    folders = {str(d) for name in files for d in Path(name).parents}
    with directory(path) as root:
        top = _entry(root, True, '.')
        names = set(file_names(root, allowed_directories=folders))
        if names - files or (not staging and names != files):
            raise StorageError('Flare snapshot files differ from the selected manifest')
        entries = {}
        for name in sorted(names):
            with file_at(root, name) as fd:
                entries[name] = _entry(fd, False, name)
        # Staging may contain an empty directory left by an interrupted stream.
        for name in sorted(folders - {'.'}, key=lambda n: (-len(Path(n).parts), n)):
            if staging:
                try:
                    (path / name).lstat()
                except FileNotFoundError:
                    continue
            with directory(path / name) as fd:
                entries[name] = _entry(fd, True, name)
        with directory(path) as current:
            if top != _entry(current, True, '.'):
                raise StorageError('Flare snapshot changed during access inspection')
        entries['.'] = top
    if staging and any(granted for _, granted in entries.values()):
        raise StorageError('Flare requires private staging. Inspect retained files before retrying.')
    if stamp is not None and (stamp.get('snapshot_manifest_id') != manifest['manifest_id']
                              or stamp.get('path') != str(path) or stamp.get('root') != top[0]
                              or stamp.get('files') != {name: entries[name][0] for name in names}):
        raise StorageError('Flare snapshot changed since content verification')
    return entries


def check_stage(path: Path, manifest: dict) -> None:
    _scan(path, manifest, staging=True)


def access_needed(path: Path, manifest: dict, *, stamp=None) -> bool:
    entries = _scan(path, manifest, stamp=stamp)
    return any(not granted for _, granted in entries.values())


def require_access(path: Path, manifest: dict, *, stamp=None) -> None:
    if access_needed(path, manifest, stamp=stamp):
        raise StorageError(f'Flare user {UID} needs read access. Preview model prepare with --grant-flare-access.')
    require_grant_identity()


def _grant(path: Path, manifest: dict, stamp: dict) -> dict:
    """Validate the entire set first. Grant children first and the mount root last."""
    before = _scan(path, manifest, stamp=stamp)
    if all(granted for _, granted in before.values()):
        return stamp
    changed = []
    with ExitStack() as opened:
        root = opened.enter_context(directory(path))
        try:
            for name, (previous, granted) in before.items():
                if granted:
                    continue
                folder = stat.S_ISDIR(previous[2])
                handle = directory(path / name) if folder else file_at(root, name)
                fd = opened.enter_context(handle)
                if _entry(fd, folder, name) != (previous, False):
                    raise StorageError(f'Flare entry changed before applying access at {name!a}')
                os.setxattr(fd, ACCESS, _acl(folder), os.XATTR_CREATE)
                changed.append((fd, folder, name))
                if not _entry(fd, folder, name)[1]:
                    raise StorageError(f'Could not verify Flare access at {name!a}')
            verified = verify_tree(path, manifest, full=True)
            after = _scan(path, manifest, stamp=verified)
            for name, (original, _) in before.items():
                current, granted = after[name]
                if not granted or current[:2] != original[:2] or current[3:5] != original[3:5]:
                    raise StorageError(f'Flare entry changed while granting access at {name!a}')
            return verified
        except BaseException as exc:
            # Never remove an earlier grant or touch a replacement pathname.
            failures = []
            for fd, folder, name in reversed(changed):
                try:
                    if _attribute(fd, ACCESS) != _acl(folder):
                        raise StorageError('access changed')
                    # Removing the xattr alone leaves its mask as real group permissions.
                    os.setxattr(fd, ACCESS, _acl(folder, private=True), os.XATTR_REPLACE)
                    if _entry(fd, folder, name)[1]:
                        raise StorageError('access remains')
                except (OSError, StorageError):
                    failures.append(name)
            if failures:
                raise StorageError(f'Flare rollback incomplete. Inspect access at {failures[0]!a}.') from exc
            if isinstance(exc, OSError):
                raise StorageError(f'Cannot grant Flare access. Check Linux ACL support ({exc.strerror}).') from exc
            raise


def review(record: dict, manifest: dict, home_root: Path, view_root: Path) -> bool:
    """Check the manifest-bound location before a grant, including the home."""
    path = Path(record['path'])
    if record['snapshot_manifest_id'] != manifest['manifest_id']:
        raise StorageError('Flare record and manifest differ')
    if record['kind'] == 'pulsar-home' or record.get('is_home_view'):
        expected = location(home_root, manifest)
    else:
        expected = view_destination(view_root, record)
    if path != payload(Path(record['hub_path']), manifest) or read_json(Path(record['hub_path']) / 'manifest.json') != manifest:
        raise StorageError('Flare snapshot location or manifest changed')
    needed = access_needed(path, manifest, stamp=record['verification'])
    if needed and Path(record['hub_path']) != expected:
        raise StorageError('Only the selected managed home or prepared copy can receive Flare access')
    require_grant_identity()
    return needed


def prepare(request, store, home_root, view_root, manifest):
    """Run under the node lock. A read-only review never accepts a grant."""
    from release_spec import verify_spec

    spec = verify_spec(request['spec'])
    view = validate_view(request['view'])
    if (spec['recipe'].get('engine', {}).get('name') != 'flare'
            or spec['spec_id'] != view['spec_id'] or spec['recipe']['model']['snapshot_manifest'] != manifest):
        raise StorageError('Flare access requires the exact selected Flare spec and manifest')
    previous = store.get('views', view_record_key(view))
    if previous is None or any(previous[key] != view[key] for key in VIEW_IDENTITY_FIELDS):
        raise StorageError('Flare prepared copy ownership changed. Preview preparation again.')
    needed = review(view, manifest, home_root, view_root)
    if needed:
        if request.get('allow_grant') is not True:
            raise StorageError('Flare permissions changed. Preview preparation again.')
        observed = require_observations([view['node_id']], [request.get('observation') or {}])
        if container_references(view, observed):
            raise StorageError('A container mounts the snapshot that needs Flare access')
        if any(owner['spec_id'] != view['spec_id'] for owner in copy_references(view, store.views())):
            raise StorageError('Flare cannot change permissions on a copy shared by another recipe')
    if request['operation'] == 'review-flare-view':
        return {'needs_grant': needed}
    if request['operation'] != 'grant-flare-view' or request.get('allow_grant') is not True:
        raise StorageError('Flare access was not requested')
    stamp = verify_tree(view['path'], manifest, stamp=view['verification'], full=False)
    # A copy that needed no grant skipped the mutation checks. Never turn
    # a later permission change into a write on that path.
    if not needed:
        require_access(Path(view['path']), manifest, stamp=stamp)
        return {'verification': stamp}
    return {'verification': _grant(Path(view['path']), manifest, stamp)}
