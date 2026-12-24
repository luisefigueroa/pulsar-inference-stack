"""Full snapshot verification and metadata stamps using the canonical spec manifest.

Metadata accelerates previously verified reads only. Every file set is checked;
a changed fingerprint requires a full rehash. No receipt or filesystem tree can
supply its own expected identity.
"""
from __future__ import annotations

import contextlib
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from typing import Any, Callable, Iterator

from release_spec import build_snapshot_manifest, pretty_json_bytes
from . import node_timing


class StorageError(ValueError):
    pass


def verify_manifest(value: Any) -> dict:
    if not isinstance(value, dict) or type(value.get('schema_version')) is not int:
        raise StorageError("snapshot manifest must be an object with an integer schema version")
    try:
        expected = build_snapshot_manifest(model_id=value["model_id"],
            snapshot_revision=value["snapshot_revision"], files=value["files"])
    except (KeyError, ValueError, TypeError) as exc:
        raise StorageError(f"invalid snapshot manifest: {exc}") from exc
    if value != expected:
        raise StorageError("snapshot manifest fields or digest do not match the canonical manifest")
    return expected


def metadata(st: os.stat_result) -> list[int]:
    return [st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


@contextlib.contextmanager
def directory(path: Path) -> Iterator[int]:
    """Open every directory component without following links."""
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise StorageError("managed paths must be absolute without parent traversal")
    current = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                          dir_fd=current)
            os.close(current)
            current = nxt
        yield current
    except OSError as exc:
        raise StorageError(f"cannot open managed directory {path}: {exc.strerror}") from exc
    finally:
        os.close(current)


@contextlib.contextmanager
def file_at(root_fd: int, relative: str) -> Iterator[int]:
    parts = Path(relative).parts
    if not parts or Path(relative).is_absolute() or '..' in parts:
        raise StorageError("file name escapes snapshot")
    parent = os.dup(root_fd)
    opened = None
    try:
        for part in parts[:-1]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                          dir_fd=parent)
            os.close(parent)
            parent = nxt
        opened = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=parent)
        if not stat.S_ISREG(os.fstat(opened).st_mode):
            raise StorageError(f"snapshot file is not regular: {relative}")
        yield opened
    except OSError as exc:
        raise StorageError(f"cannot read snapshot file {relative}: {exc.strerror}") from exc
    finally:
        if opened is not None:
            os.close(opened)
        os.close(parent)


def file_names(root_fd: int, *, allowed_directories: set[str] | None = None) -> list[str]:
    result: list[str] = []

    def visit(fd: int, prefix: str) -> None:
        for name in sorted(os.listdir(fd)):
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            relative = f"{prefix}/{name}" if prefix else name
            if stat.S_ISDIR(st.st_mode):
                if allowed_directories is not None and relative not in allowed_directories:
                    raise StorageError(f"unexpected snapshot directory: {relative!a}")
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    visit(child, relative)
                finally:
                    os.close(child)
            elif stat.S_ISREG(st.st_mode):
                result.append(relative)
            else:
                raise StorageError(f"snapshot contains a link or special file: {relative}")
    try:
        visit(root_fd, '')
    except OSError as exc:
        raise StorageError(f"snapshot inventory is unobservable: {exc.strerror}") from exc
    return sorted(result)


def inspect_tree(path: str | Path, manifest: dict) -> dict:
    """Check a snapshot tree's file set and sizes without reading file contents.

    This is not verification. Use it only before a copy whose destination is
    hashed in full before publication, so missing or truncated files fail early.
    """
    manifest = verify_manifest(manifest)
    expected = [f['path'] for f in manifest['files']]
    with directory(Path(path)) as fd:
        actual = file_names(fd)
        if actual != expected:
            missing = sorted(set(expected) - set(actual))
            extra = sorted(set(actual) - set(expected))
            raise StorageError(f"snapshot file set differs: missing={missing[:5]} extra={extra[:5]}")
        for item in manifest['files']:
            with file_at(fd, item['path']) as observed:
                if os.fstat(observed).st_size != item['size']:
                    raise StorageError(f"snapshot size differs: {item['path']}")
    return {'schema_version': 1, 'kind': 'pulsar-snapshot-inspection',
            'snapshot_manifest_id': manifest['manifest_id'], 'path': str(path),
            'contents_checked': False}


def verification_threads() -> int:
    """Bound file hashing within one snapshot independently of node jobs."""
    value = os.environ.get('PULSAR_VERIFY_THREADS', '4')
    return int(value) if value in ('1', '2', '3', '4') else 1


def _slow_cpus() -> set[int]:
    """Restrict workers only when the kernel identifies a slower group."""
    if sys.platform != 'linux' or not hasattr(os, 'sched_getaffinity'):
        return set()
    try:
        allowed = os.sched_getaffinity(0)
        capacities = {int(path.parent.name[3:]): int(path.read_text())
                      for path in Path('/sys/devices/system/cpu').glob('cpu[0-9]*/cpu_capacity')}
    except (OSError, ValueError):
        return set()  # Missing or incomplete topology leaves the inherited mask in place.
    if not allowed.issubset(capacities) or len(set(capacities.values())) < 2:
        return set()
    lowest = min(capacities.values())
    return {cpu for cpu in allowed if capacities[cpu] == lowest} if lowest > 0 else set()


def _schedule_hash_thread(cpus: set[int]) -> None:
    # On Linux, zero targets this calling thread. Never lower the priority of
    # the supervisor or the thread that will publish the verification record.
    if sys.platform != 'linux':
        return
    if cpus and hasattr(os, 'sched_setaffinity'):
        with contextlib.suppress(OSError):  # A cpuset can change after discovery.
            os.sched_setaffinity(0, cpus)
    try:
        os.sched_setscheduler(0, os.SCHED_IDLE, os.sched_param(0))
    except (AttributeError, OSError):
        with contextlib.suppress(AttributeError, OSError):  # Both settings are optional.
            os.setpriority(os.PRIO_PROCESS, 0, 19)


def _hash_snapshot_file(root_fd: int, item: dict, fingerprint: list[int],
                        cancelled: Callable[[], bool]) -> None:
    name = item['path']
    with file_at(root_fd, name) as source:
        before = metadata(os.fstat(source))
        if before != fingerprint:
            raise StorageError(f"snapshot changed during verification: {name}")
        digest = hashlib.sha256()
        advise = getattr(os, 'posix_fadvise', None) if sys.platform == 'linux' else None
        drop = getattr(os, 'POSIX_FADV_DONTNEED', None)
        offset = 0
        with node_timing.hashing(lambda: offset):
            while True:
                if cancelled():
                    return
                chunk = os.read(source, 4 * 1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                if advise is not None and drop is not None:
                    try:
                        advise(source, offset, len(chunk), drop)
                    except OSError as exc:
                        if exc.errno not in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP,
                                             errno.EACCES, errno.EPERM):
                            raise
                        advise = None  # Unsupported filesystem or restricted system call.
                offset += len(chunk)
                del chunk  # Release this buffer before allocating the next one.
        if before != metadata(os.fstat(source)):
            raise StorageError(f"snapshot changed during verification: {name}")
        if digest.hexdigest() != item['sha256']:
            raise StorageError(f"snapshot SHA-256 differs: {name}")


def _hash_snapshot(root_fd: int, files: list[dict], fingerprints: dict[str, list[int]]) -> None:
    # Import and start the pool only after the supervised node has forked,
    # and only for a full hash. Even serial hashing runs in its own thread.
    from concurrent.futures import ThreadPoolExecutor
    from threading import Lock

    workers = min(verification_threads(), len(files))
    cpus = _slow_cpus()
    pending = enumerate(files)
    lock = Lock()
    failure: tuple[int, StorageError] | None = None
    interrupted = False

    def cancelled(index: int) -> bool:
        with lock:
            return interrupted or (failure is not None and failure[0] < index)

    def worker():
        nonlocal failure
        _schedule_hash_thread(cpus)
        while True:
            with lock:
                if interrupted or failure is not None:
                    return
                entry = next(pending, None)
            if entry is None:
                return
            index, item = entry
            try:
                _hash_snapshot_file(root_fd, item, fingerprints[item['path']], lambda: cancelled(index))
            except StorageError as exc:
                # Earlier entries are already assigned. Let them finish so the
                # same manifest failure wins regardless of completion order.
                with lock:
                    if failure is None or index < failure[0]:
                        failure = (index, exc)
                return

    with ThreadPoolExecutor(max_workers=workers) as executor:
        try:
            futures = [executor.submit(worker) for _ in range(workers)]
            for future in futures:
                future.result()
        finally:
            with lock:
                interrupted = True
    if failure is not None:
        raise failure[1]


def verify_tree(path: str | Path, manifest: dict, *, stamp: dict | None = None,
                full: bool = True) -> dict:
    manifest = verify_manifest(manifest)
    path = Path(path)
    expected = [f['path'] for f in manifest['files']]
    with directory(path) as fd:
        root_before = metadata(os.fstat(fd))
        actual = file_names(fd)
        if actual != expected:
            missing = sorted(set(expected) - set(actual))
            extra = sorted(set(actual) - set(expected))
            raise StorageError(f"snapshot file set differs: missing={missing[:5]} extra={extra[:5]}")
        fingerprints: dict[str, list[int]] = {}
        for item in manifest['files']:
            with file_at(fd, item['path']) as source:
                observed = os.fstat(source)
                if observed.st_size != item['size']:
                    raise StorageError(f"snapshot size differs: {item['path']}")
                fingerprints[item['path']] = metadata(observed)
        fast = (not full and isinstance(stamp, dict)
                and stamp.get('kind') == 'pulsar-verification-stamp'
                and type(stamp.get('schema_version')) is int and stamp['schema_version'] == 1
                and stamp.get('snapshot_manifest_id') == manifest['manifest_id']
                and stamp.get('path') == str(path)
                and stamp.get('root') == root_before
                and stamp.get('files') == fingerprints)
        if not fast:
            _hash_snapshot(fd, manifest['files'], fingerprints)
        # Re-open paths: replacement after reading an open descriptor is not verification.
        for item in manifest['files']:
            with file_at(fd, item['path']) as source:
                if metadata(os.fstat(source)) != fingerprints[item['path']]:
                    raise StorageError(f"snapshot changed during verification: {item['path']}")
        if file_names(fd) != expected or metadata(os.fstat(fd)) != root_before:
            raise StorageError("snapshot directory changed during verification")
        with directory(path) as current:
            if metadata(os.fstat(current)) != root_before:
                raise StorageError("snapshot directory was replaced during verification")
        return {'schema_version': 1, 'kind': 'pulsar-verification-stamp',
                'snapshot_manifest_id': manifest['manifest_id'], 'path': str(path),
                'root': root_before, 'files': fingerprints, 'method': 'metadata' if fast else 'sha256'}


def read_json(path: str | Path) -> Any:
    path = Path(path)
    with directory(path.parent) as root:
        with file_at(root, path.name) as fd:
            try:
                with os.fdopen(os.dup(fd), 'r', encoding='utf-8') as stream:
                    def unique(pairs: list) -> dict:
                        result: dict = {}
                        for key, value in pairs:
                            if key in result:
                                raise StorageError(f"duplicate JSON field: {key}")
                            result[key] = value
                        return result
                    return json.load(stream, object_pairs_hook=unique,
                                     parse_constant=lambda v: (_ for _ in ()).throw(StorageError(f"invalid JSON number {v}")))
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise StorageError(f"invalid JSON in {path.name}: {exc}") from exc


def atomic_json(path: Path, value: Any, *, replace: bool = True, private: bool = True) -> None:
    """Publish a regular file through an anchored parent directory; fsync both."""
    payload = pretty_json_bytes(value)
    path = Path(path)
    with directory(path.parent) as parent:
        name = f'.{path.name}.{os.urandom(12).hex()}.tmp'
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600 if private else 0o666, dir_fd=parent)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            if replace:
                try:
                    st = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                    if not stat.S_ISREG(st.st_mode):
                        raise StorageError("refusing to replace non-regular state file")
                except FileNotFoundError:
                    pass
                os.replace(name, path.name, src_dir_fd=parent, dst_dir_fd=parent)
            else:
                os.link(name, path.name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                os.unlink(name, dir_fd=parent)
            os.fsync(parent)
        finally:
            try:
                os.unlink(name, dir_fd=parent)
            except FileNotFoundError:
                pass


_RENAME_NOREPLACE = 1
_UNSUPPORTED_RENAMEAT2 = {errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP}


def _renameat2_no_replace(src_fd: int, src_name: bytes, dest_fd: int, dest_name: bytes) -> bool:
    """Return True if published. False if this filesystem rejected RENAME_NOREPLACE."""
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        rename = libc.renameat2
    except AttributeError:
        return False
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    ctypes.set_errno(0)
    if rename(src_fd, src_name, dest_fd, dest_name, _RENAME_NOREPLACE) == 0:
        return True
    code = ctypes.get_errno()
    if code in _UNSUPPORTED_RENAMEAT2:
        return False
    raise StorageError(f"cannot publish snapshot without replacement: {os.strerror(code)}")


def _move_tree_without_replacement(source_fd: int, destination_fd: int, *,
                                   before_manifest=None) -> None:
    """Move an owned tree's entries into a directory this publication reserved.

    Directories move by rename, so each one and everything below it keep their
    inodes and change times: a verification stamp of the staged tree still
    matches after publication. Files move by exclusive link.

    No content is replaced: the destination was just created exclusively and
    owner-only, each name is checked absent first, and a rename onto a
    non-empty directory fails. Without RENAME_NOREPLACE no rename is atomic
    against replacement, so one limit remains: a process running as the same
    user that creates an empty directory of the same name inside the
    reservation, between the check and the rename, has that empty directory
    replaced.

    ``before_manifest`` runs after every other entry has moved and before
    ``manifest.json``, which makes the destination look published.
    """
    names = sorted(os.listdir(source_fd), key=lambda name: (name == 'manifest.json', name))
    for name in names:
        if name == 'manifest.json' and before_manifest is not None:
            before_manifest()
            before_manifest = None
        observed = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
        if stat.S_ISDIR(observed.st_mode):
            try:
                os.stat(name, dir_fd=destination_fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise StorageError("cannot publish snapshot without replacement: File exists")
            os.rename(name, name, src_dir_fd=source_fd, dst_dir_fd=destination_fd)
        elif stat.S_ISREG(observed.st_mode):
            os.link(
                name, name, src_dir_fd=source_fd, dst_dir_fd=destination_fd,
                follow_symlinks=False,
            )
            os.unlink(name, dir_fd=source_fd)
        else:
            raise StorageError(f"staging contains a link or special file: {name}")
        os.fsync(destination_fd)
        os.fsync(source_fd)
    if before_manifest is not None:
        before_manifest()


def _publish_reserved_destination(src_fd: int, src_name: str, dest_fd: int, dest_name: str) -> None:
    """Reserve an absent directory, then publish without replacing any entry.

    The canonical ``manifest.json`` is moved last. A failed move can leave a
    reserved but incomplete destination, which readers reject because the
    manifest is absent; explicit recovery can inspect both owned locations.
    """
    source = os.open(
        src_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
        dir_fd=src_fd,
    )
    try:
        mode = stat.S_IMODE(os.fstat(source).st_mode)
        try:
            # Owner-only while directories move in: other users cannot create
            # names inside the reservation meanwhile. The staged mode returns
            # before manifest.json makes the destination look published.
            os.mkdir(dest_name, 0o700, dir_fd=dest_fd)
        except FileExistsError as exc:
            raise StorageError(
                "cannot publish snapshot without replacement: File exists"
            ) from exc
        destination = os.open(
            dest_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=dest_fd,
        )
        def restore_mode():
            os.fchmod(destination, mode)
            os.fsync(destination)
        try:
            _move_tree_without_replacement(source, destination, before_manifest=restore_mode)
        finally:
            os.close(destination)
        os.rmdir(src_name, dir_fd=src_fd)
    except StorageError:
        raise
    except OSError as exc:
        raise StorageError(
            f"cannot publish snapshot without replacement: {exc.strerror}"
        ) from exc
    finally:
        os.close(source)


def rename_no_replace(source: Path, destination: Path) -> None:
    """Publish a directory without replacing an existing destination.

    Prefer Linux renameat2(RENAME_NOREPLACE). Filesystems that reject that
    flag (NFSv3 EINVAL) fall back to an exclusive destination reservation and
    per-entry no-replace moves that keep the staged directories' identity. The
    manifest moves last, so incomplete reserved destinations never look
    published.
    """
    with directory(source.parent) as src, directory(destination.parent) as dest:
        if _renameat2_no_replace(src, os.fsencode(source.name), dest, os.fsencode(destination.name)):
            os.fsync(dest)
            os.fsync(src)
            return
        _publish_reserved_destination(src, source.name, dest, destination.name)
        os.fsync(dest)
        os.fsync(src)
