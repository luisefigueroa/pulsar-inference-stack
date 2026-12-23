"""Structured node-local filesystem operations, transported by the Bash boundary."""
from __future__ import annotations
import json
import os
from pathlib import Path
from contextlib import nullcontext
import shutil
import sys

from . import node_timing
from .integrity import StorageError, atomic_json, read_json, verify_manifest, verify_tree
from .local import (begin_staging, copy_snapshot, finish_staging, home_record,
                    location, payload, remove_managed_hub, restore, verify_archive)
from .filesystem import require_serving_filesystem
from .state import (Store, checked_id, ensure_directory, validate_home, validate_view,
                    view_record_key, view_destination, shared_view, reconcile_views,
                    copy_references, VIEW_IDENTITY_FIELDS, now)

# Prepare's advice for a folder at a prepared copy's path that no record names.
# Purge acts on records only, so it cannot remove such a folder. Prepare takes
# it over only when asked (--adopt-unrecorded) and every file verifies (D7).
UNRECORDED_DESTINATION_FIX = ('Pulsar has no record of this folder and never deletes files it did not record. '
                              "Inspect it. If it holds this recipe's files, prepare with --adopt-unrecorded, which "
                              'checks every file against the manifest and records the folder only if all of them '
                              'match; if it is not needed, remove it outside Pulsar, then Prepare again.')
# The advice where --adopt-unrecorded was given and the folder does not match.
UNRECORDED_MISMATCH_FIX = ('Pulsar has no record of this folder and never deletes files it did not record. '
                           'Inspect it; if it is not needed, remove it outside Pulsar, then Prepare again.')


def destination_recorded(store: Store, destination: Path) -> bool:
    """Whether a node record names the prepared copy path, a path inside it, or one containing it."""
    def overlaps(value) -> bool:
        if not isinstance(value, str) or not value:
            return False
        path = Path(value)
        return path == destination or destination in path.parents or path in destination.parents
    return (any(overlaps(v.get(field)) for v in store.views() for field in ('hub_path', 'path'))
            or any(overlaps(t.get(field)) for t in store.records('transactions')
                   for field in ('destination', 'stage', 'path')))


def adoption_mismatch(dest: Path, manifest: dict) -> str | None:
    """Why the folder at DEST cannot be taken over as a prepared copy of MANIFEST, without hashing,
    or None when its layout, manifest, file set and sizes match. A prepared copy holds exactly
    manifest.json and snapshots/REVISION, so a later Purge deletes only what was verified."""
    import stat
    from .integrity import directory, file_at, file_names
    try:
        if not stat.S_ISDIR(dest.lstat().st_mode):
            return 'it is not a regular folder'
        with directory(dest) as fd:
            if sorted(os.listdir(fd)) != ['manifest.json', 'snapshots']:
                return 'it holds other files than one prepared copy (manifest.json and snapshots)'
        with directory(dest/'snapshots') as fd:
            if os.listdir(fd) != [manifest['snapshot_revision']]:
                return 'it holds another revision of the model files, or more than one'
        if read_json(dest/'manifest.json') != manifest:
            return "its manifest describes other files than this recipe's"
        with directory(payload(dest, manifest)) as fd:
            if file_names(fd) != [item['path'] for item in manifest['files']]:
                return 'its set of files differs from the manifest'
            for item in manifest['files']:
                with file_at(fd, item['path']) as source:
                    if os.fstat(source).st_size != item['size']:
                        return f"a file's size differs from the manifest: {item['path']}"
    except (OSError, ValueError) as exc:
        return f'it could not be read as a prepared copy: {exc}'
    return None


def adopt_view(request: dict, store: Store, root: Path, manifest: dict, identity: dict) -> dict:
    """Take over the folder at this rank's prepared copy path that no record names (D7).

    Every file is hashed against the manifest, with no earlier verification
    reused, and only a folder that matches completely is recorded, as
    publish-view records a new copy. Nothing is deleted, moved or written in
    the folder. It runs under the node lock, so no record can name the folder
    meanwhile."""
    require_serving_filesystem(root)
    dest = view_destination(root, identity)

    def refuse(reason: str):
        raise StorageError(f'a folder already exists where Prepare would place the prepared copy: {dest}. '
                           f'It was not taken over: {reason}. ' + UNRECORDED_MISMATCH_FIX)
    if not dest.exists() and not dest.is_symlink():
        raise StorageError(f'the folder to take over is gone: {dest}; prepare again')
    key = view_record_key(identity)
    if (destination_recorded(store, dest) or store.get('views', key) is not None
            or store.get('transactions', key) is not None):
        raise StorageError(f'a record on this node now names {dest} or this recipe; prepare again')
    reason = adoption_mismatch(dest, manifest)
    if reason:
        refuse(reason)
    try:
        stamp = verify_tree(payload(dest, manifest), manifest, full=True)
    except StorageError as exc:
        refuse(str(exc))
    from .local import prepared_record
    home = home_record(manifest, request['node_id'], dest, stamp)
    record = prepared_record(home, spec_id=request['spec_id'], topology_id=request['topology_id'],
                             rank=request['rank'], schema_version=request.get('view_schema', 1))
    store.put('views', key, record)
    return {'home': home, 'view': record}


def staged_files(previous, view_identity, request, view_root, manifest, *, prepare):
    """Inspect the recorded stage. Only Prepare can remove an incomplete expected file."""
    import hashlib
    import re
    from .integrity import directory, file_at, file_names, metadata
    if (any(previous.get(k)!=v for k,v in view_identity.items() if k!='schema_version')
            or previous.get('schema_version',1)!=view_identity['schema_version']
            or previous.get('rank')!=request['rank'] or previous.get('topology_id')!=request['topology_id']
            or previous.get('pinned') is not False or previous.get('destination')!=str(view_destination(view_root, view_identity))):
        raise StorageError(f"incomplete preparation differs at {previous.get('stage')!r}; inspect the transaction with "
                               f"./pulsar model purge {view_identity['spec_id']} --plan --json before retrying")
    stage=Path(previous['stage'])
    if stage.parent!=view_root or not re.fullmatch(r'\.pending-[0-9a-f]{32}',stage.name):
        raise StorageError('incomplete preparation escapes managed storage')
    with directory(stage) as fd:
        observed=os.fstat(fd)
        if [observed.st_dev,observed.st_ino]!=previous['hub_identity']:
            raise StorageError('incomplete preparation directory was replaced')
    if previous['path']!=str(payload(stage,manifest)):
        raise StorageError('incomplete preparation snapshot path differs')
    root = payload(stage, manifest)
    if request.get('flare_stage'):
        from .flare_access import check_stage
        check_stage(root, manifest)
    expected = {item['path']: item for item in manifest['files']}
    directories = {str(parent) for name in expected for parent in Path(name).parents}
    complete = []
    incomplete = []
    replace_size = replace_allocated = 0
    with directory(root) as fd:
        try:
            names = file_names(fd, allowed_directories=directories)
        except StorageError as exc:
            raise StorageError(f"pending stage {str(stage)!r}: {exc}") from exc
        unexpected = sorted(set(names) - expected.keys())
        if unexpected:
            examples = ", ".join(ascii(name) for name in unexpected[:5])
            raise StorageError(f"unrecognized files in pending staging at {str(root)!r}: {examples}; inspect before retrying")
        for name in names:
            with file_at(fd, name) as source:
                info = os.fstat(source)
                if info.st_nlink != 1:
                    raise StorageError('pending staging contains a linked file')
                matches = info.st_size == expected[name]['size']
                if matches:
                    with os.fdopen(os.dup(source), 'rb') as handle, node_timing.hashing(info.st_size):
                        matches = hashlib.file_digest(handle, 'sha256').hexdigest() == expected[name]['sha256']
                if metadata(os.fstat(source)) != metadata(info):
                    raise StorageError('pending file changed during verification')
                if matches:
                    complete.append(name)
                else:
                    replace_size += min(info.st_size, expected[name]['size'])
                    replace_allocated += min(info.st_blocks * 512, expected[name]['size'])
                    incomplete.append((name, metadata(info)))
        if prepare:
            for name, fingerprint in incomplete:
                path = root / name
                with directory(path.parent) as parent:
                    if metadata(os.stat(path.name, dir_fd=parent, follow_symlinks=False)) != fingerprint:
                        raise StorageError('pending file changed before retry')
                    os.unlink(path.name, dir_fd=parent)
                    os.fsync(parent)
    return complete, {'replace_size': replace_size, 'replace_allocated': replace_allocated}


def run(request: dict) -> dict:
    if sys.version_info < (3, 11):
        raise StorageError('node storage operations require Python 3.11 or newer')
    op = request['operation']
    home_root = Path(os.path.realpath(request.get('home_root') or os.environ.get('PULSAR_HOME_ROOT') or Path.home()/'.cache/pulsar-inference-stack'))
    view_root = Path(os.path.realpath(request.get('view_root') or os.environ.get('PULSAR_HOT_ROOT') or Path.home()/'.cache/pulsar-inference-stack/views'))
    if op == 'path-state':
        path=Path(request['path'])
        if not path.is_absolute() or '..' in path.parts: raise StorageError('invalid managed path')
        try:
            value=path.lstat()
        except FileNotFoundError:
            return {'state':'missing'}
        import stat
        if not stat.S_ISDIR(value.st_mode): raise StorageError('managed path is not a regular directory')
        return {'state':'present'}
    if op == 'roots':
        return {'home_root': str(home_root), 'view_root': str(view_root)}
    if op == 'inventory-files':
        from .file_discovery import inspect_files
        return inspect_files(request, home_root, view_root)
    if (view_root/'.pulsar-node').is_symlink():
        raise StorageError('node state must not be an internal symlink')
    node_store = Store(view_root/'.pulsar-node')
    read_operations = {'view-records', 'view-destination', 'review-flare-view', 'inspect-flare-copy'}
    owned_operations = {*read_operations, 'refresh-view', 'save-view', 'pin-view',
                        'forget-view', 'remove-staging', 'begin-view', 'publish-view',
                        'bind-view', 'remove-view', 'adopt-view', 'grant-flare-view'}
    # Serialize sharing and final deletion on the physical node, including calls
    # from different controllers. A read of absent state must stay read-only.
    lock = (node_store.lock(exclusive=op not in read_operations) if op in owned_operations
            and (op not in read_operations or node_store.root.exists()) else nullcontext())
    with lock:
        return run_node(request, node_store, home_root, view_root)


def check_flare_destination(root: Path):
    """Check a new copy before any rank transfers bytes. Recheck at staging."""
    from .flare_access import require_grant_identity
    require_grant_identity()
    require_serving_filesystem(root)
    parent = root
    while True:
        try:
            flags = os.statvfs(parent).f_flag
            break
        except FileNotFoundError:
            if parent == parent.parent:
                raise StorageError('Cannot inspect the Flare destination filesystem') from None
            parent = parent.parent
    if flags & os.ST_RDONLY:
        raise StorageError('The Flare destination filesystem is read-only')
    if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK, effective_ids=True):
        raise StorageError('Cannot create a prepared copy in the Flare destination directory')


def run_node(request: dict, node_store: Store, home_root: Path, view_root: Path) -> dict:
    op = request['operation']
    if op == 'view-records':
        return {'views': node_store.views(spec_id=request.get('spec_id'),manifest_id=request.get('snapshot_manifest_id')),
                'transactions': [v for v in node_store.records('transactions')
                    if (not request.get('spec_id') or v.get('spec_id')==request['spec_id'])
                    and (not request.get('snapshot_manifest_id') or v.get('snapshot_manifest_id')==request['snapshot_manifest_id'])]}
    if op == 'refresh-view':
        record=validate_view(request['view'])
        key=view_record_key(record)
        previous=node_store.get('views',key)
        if previous is None: return {'refreshed':False}
        if any(previous[f]!=record[f] for f in ('spec_id','node_id','path','hub_path','snapshot_manifest_id')):
            raise StorageError('node record changed during verification')
        previous['verification']=record['verification']
        previous['verified_at']=record['verified_at']
        node_store.put('views',key,previous)
        return {'refreshed':True}
    if op in {'save-view', 'pin-view', 'forget-view'}:
        record=validate_view(request['view'])
        key=view_record_key(record)
        previous=node_store.get('views',key)
        if op=='forget-view':
            fields=('spec_id','node_id','rank','topology_id','hub_path','path','snapshot_manifest_id','pinned','is_home_view')
            if previous is not None and any(previous[f]!=record[f] for f in fields):
                raise StorageError('node view changed before cleanup')
            node_store.remove('views',key)
            return {'removed':True}
        if previous and previous.get('pinned') is True and record['pinned'] is False and op!='pin-view':
            raise StorageError('preparation cannot clear an existing pin')
        if previous and previous['schema_version'] == 3:
            record = shared_view(record)
        node_store.put('views',key,record)
        node_store.remove('transactions',key)
        return {'saved':True}
    if op == 'remove-staging':
        import re
        from .integrity import directory
        transaction=request['transaction']
        key=view_record_key(transaction)
        if node_store.get('transactions',key)!=transaction or transaction.get('pinned') is not False:
            raise StorageError('incomplete preparation ownership is not proven')
        if transaction['snapshot_manifest_id']!=request['manifest']['manifest_id']:
            raise StorageError('incomplete preparation identity differs')
        stage=Path(transaction['stage']); destination=Path(transaction['destination'])
        if stage.parent!=view_root or not re.fullmatch(r'\.pending-[0-9a-f]{32}',stage.name) or destination!=view_destination(view_root,transaction):
            raise StorageError('incomplete preparation path escapes managed view root')
        if not shutil.rmtree.avoids_symlink_attacks:
            raise StorageError('platform cannot safely remove staging')
        for path in (stage,destination):
            if not path.exists() and not path.is_symlink(): continue
            with directory(path.parent) as parent:
                info=os.stat(path.name,dir_fd=parent,follow_symlinks=False)
                if [info.st_dev,info.st_ino]!=transaction['hub_identity']:
                    raise StorageError('staging directory was replaced')
                shutil.rmtree(path.name,dir_fd=parent)
                os.fsync(parent)
        node_store.remove('transactions',key)
        return {'removed':True}
    if op == 'space':
        root = Path(request['path'])
        while not root.exists() and root != root.parent:
            root = root.parent
        usage = shutil.disk_usage(root)
        used=0
        target=Path(request['path'])
        if target.exists():
            from .integrity import directory, file_names, file_at
            with directory(target) as fd:
                for name in file_names(fd):
                    with file_at(fd,name) as source: used+=os.fstat(source).st_size
        return {'available': usage.free, 'total': usage.total, 'used':used}
    if op == 'find-source':
        homes=[]
        parent=home_root/'pulsar-homes'
        if not parent.exists() and not parent.is_symlink():
            return {'homes': []}
        from .integrity import directory
        with directory(parent) as fd:
            for name in sorted(os.listdir(fd)):
                if name.startswith('.pending-'):
                    continue
                checked_id(name)
                hub=parent/name
                existing=verify_manifest(read_json(hub/'manifest.json'))
                if existing['manifest_id'] != name:
                    raise StorageError('managed home name and manifest differ')
                if existing['model_id'] == request['model_id'] and existing['snapshot_revision'] == request['snapshot_revision']:
                    require_serving_filesystem(hub)
                    previous = next((validate_home(record) for record in request.get('known_homes', [])
                        if record.get('snapshot_manifest_id') == existing['manifest_id']
                        and record.get('node_id') == request['node_id']
                        and record.get('hub_path') == str(hub)
                        and record.get('path') == str(payload(hub, existing))), None)
                    stamp=verify_tree(payload(hub,existing),existing,
                        stamp=previous['verification'] if previous else None,
                        full=request.get('full', False))
                    home=home_record(existing,request['node_id'],hub,stamp)
                    if stamp['method'] == 'metadata':
                        home['verified_at'] = previous['verified_at']
                    homes.append({'manifest':existing,'home':home})
        return {'homes':homes}
    if op == 'source-verify':
        from .source import verify_download
        result = verify_download(Path(request['path']), request['source'], expected_manifest=request.get('manifest'))
        return {'manifest': result}
    if op in ('begin-source', 'acquisition-record', 'acquisition-transfer', 'acquisition-publish'):
        from .acquisition import operate
        return operate(request, home_root, node_store)
    manifest = verify_manifest(request['manifest'])
    if op == 'inspect-flare-copy':
        from .flare_access import review
        record = request['record']
        if record.get('kind') == 'pulsar-home':
            validate_home(record)
        else:
            validate_view(record)
        try:
            needed = review(record, manifest, home_root, view_root)
        except StorageError as exc:
            return {'error': str(exc)}
        return {'needs_grant': needed}
    if op in ('review-flare-view', 'grant-flare-view'):
        from .flare_access import prepare
        return prepare(request, node_store, home_root, view_root, manifest)
    view_identity = {'schema_version':request.get('view_schema',1), 'spec_id':request.get('spec_id'),
                     'node_id':request.get('node_id'), 'snapshot_manifest_id':manifest['manifest_id']}
    if op == 'view-destination':
        # Read-only: where begin-view would place this rank's prepared copy, and
        # whether something is already there that no node record names.
        # With adopt (Prepare's --adopt-unrecorded), a present folder that no
        # record names also says whether it could be taken over, without hashing.
        dest = view_destination(view_root, view_identity)
        try:
            dest.lstat()
        except FileNotFoundError:
            if request.get('flare_stage'):
                check_flare_destination(view_root)
            result = {'path': str(dest), 'state': 'missing', 'recorded': destination_recorded(node_store, dest)}
            previous = node_store.get('transactions', view_record_key(view_identity))
            if previous and 'rank' in request:
                complete, sizes = staged_files(previous, view_identity, request, view_root, manifest, prepare=False)
                complete = set(complete)
                result.update(sizes)
                result['retained_bytes'] = sum(item['size'] for item in manifest['files'] if item['path'] in complete)
            return result
        result = {'path': str(dest), 'state': 'present', 'recorded': destination_recorded(node_store, dest)}
        if request.get('adopt') is True and not result['recorded']:
            reason = adoption_mismatch(dest, manifest)
            if not reason and request.get('flare_stage'):
                from .flare_access import access_needed, require_grant_identity
                require_grant_identity()
                result['needs_grant'] = access_needed(payload(dest, manifest), manifest)
            result['adoptable'] = reason is None
            if reason:
                result['mismatch'] = reason
        return result
    if op == 'exists':
        require_serving_filesystem(home_root)
        hub = location(home_root, manifest)
        if not hub.exists() and not hub.is_symlink():
            return {'exists': False, 'hub_path': str(hub)}
        if read_json(hub/'manifest.json')!=manifest: raise StorageError('existing home manifest differs')
        return {'exists': True, 'hub_path': str(hub),
                'verification': verify_tree(payload(hub,manifest), manifest, full=True)}
    if op == 'inspect':
        # File set and sizes only; the caller's publication hashes the copy.
        from .integrity import inspect_tree
        return {'inspection': inspect_tree(request['path'], manifest)}
    if op == 'verify':
        if request.get('for_runtime') is True: require_serving_filesystem(request['path'])
        stamp = verify_tree(request['path'], manifest,
                            stamp=request.get('stamp'), full=request.get('full', True))
        if request.get('flare_access'):
            from .flare_access import require_access
            require_access(Path(request['path']), manifest, stamp=stamp)
        return {'verification': stamp}
    if op == 'begin-home':
        require_serving_filesystem(home_root)
        dest = location(home_root,manifest)
        if dest.exists() or dest.is_symlink():
            raise StorageError('home destination already exists; verify and reuse explicitly')
        stage = begin_staging(dest.parent)
        ensure_directory(payload(stage,manifest))
        return {'stage':str(stage),'destination':str(dest),'path':str(payload(stage,manifest))}
    if op == 'publish-home':
        require_serving_filesystem(home_root)
        destination = location(home_root, manifest)
        checked = finish_staging(Path(request['stage']), destination, manifest)
        return {'home': home_record(manifest, request['node_id'], destination, checked)}
    if op == 'begin-view':
        if request.get('flare_stage'):
            check_flare_destination(view_root)
        else:
            require_serving_filesystem(view_root)
        dest = view_destination(view_root,view_identity)
        if dest.exists() or dest.is_symlink():
            if destination_recorded(node_store, dest):
                raise StorageError('prepared-view destination exists; inspect and explicitly purge first')
            raise StorageError(f'a folder already exists where Prepare would place the prepared copy: {dest}. '
                               + UNRECORDED_DESTINATION_FIX)
        previous = node_store.get('transactions',view_record_key(view_identity))
        if previous is not None:
            complete, _ = staged_files(previous, view_identity, request, view_root, manifest, prepare=True)
            return {**previous, 'complete_files': complete}
        stage=begin_staging(dest.parent)
        ensure_directory(payload(stage,manifest))
        result={**({'schema_version':2} if request.get('view_schema')==2 else {}),
                'stage':str(stage),'destination':str(dest),'path':str(payload(stage,manifest)),
                'spec_id':request['spec_id'],'snapshot_manifest_id':manifest['manifest_id'],
                'node_id':request['node_id'],'rank':request['rank'],'topology_id':request['topology_id'],
                'pinned':False,'kind':'pulsar-preparation-staging',
                'hub_identity':[stage.stat().st_dev,stage.stat().st_ino]}
        node_store.put('transactions',view_record_key(view_identity),result)
        if request.get('flare_stage'):
            from .flare_access import check_stage
            check_stage(payload(stage, manifest), manifest)
        return result
    if op == 'publish-view':
        require_serving_filesystem(view_root)
        dest=view_destination(view_root,view_identity)
        if request.get('flare_stage'):
            from .flare_access import check_stage
            check_stage(payload(Path(request['stage']), manifest), manifest)
        checked=finish_staging(Path(request['stage']),dest,manifest,reuse_verification=True)
        from .local import prepared_record
        home=home_record(manifest,request['node_id'],dest,checked)
        record=prepared_record(home,spec_id=request['spec_id'],topology_id=request['topology_id'],rank=request['rank'],schema_version=request.get('view_schema',1))
        node_store.put('views',view_record_key(record),record)
        node_store.remove('transactions',view_record_key(record))
        return {'home':home,'view':record}
    if op in {'begin-archive', 'archive'}:
        from .local import _overlap
        archive_target=location(request['archive_root'],manifest,archive=True)
        if any(_overlap(archive_target, boundary) for boundary in (home_root/'pulsar-homes',view_root)):
            raise StorageError('archive location overlaps a managed home or working-copy namespace')
    if op == 'begin-archive':
        root=Path(request['archive_root'])
        if not root.is_dir(): raise StorageError('configured archive location must already exist')
        dest=location(root,manifest,archive=True)
        if dest.exists() or dest.is_symlink(): raise StorageError('archive destination already exists')
        stage=begin_staging(dest.parent,archive=True)
        ensure_directory(payload(stage,manifest),private=False)
        return {'stage':str(stage),'destination':str(dest),'path':str(payload(stage,manifest))}
    if op == 'publish-archive':
        dest=location(request['archive_root'],manifest,archive=True)
        # Publication hashes the archive before the rename and confirms it after.
        stamp=finish_staging(Path(request['stage']),dest,manifest,archive=True,reuse_verification=True)
        return verify_archive(request['archive_root'],manifest,stamp=stamp)
    if op == 'archive':
        root = Path(request['archive_root'])
        if not root.is_dir():
            raise StorageError('configured archive location must already exist')
        # copy_snapshot has already hashed the published or existing archive.
        hub,stamp=copy_snapshot(Path(request['path']),root,manifest,archive=True)
        return {**verify_archive(root,manifest,stamp=stamp),'hub_path':str(hub)}
    if op == 'archive-verify':
        return verify_archive(request['archive_root'],manifest)
    if op == 'archive-inspect':
        from .local import inspect_archive
        return inspect_archive(request['archive_root'],manifest)
    if op == 'restore':
        hub,stamp=restore(request['archive_root'],home_root,manifest)
        return {'home':home_record(manifest,request['node_id'],hub,stamp)}
    if op == 'remove-home':
        remove_managed_hub(Path(request['hub_path']),home_root,manifest,verification=request['verification'])
        return {'removed':True}
    if op == 'remove-view':
        return release_view(request, node_store, view_root, manifest)
    if op == 'bind-view':
        return bind_view(request, node_store, view_root, manifest)
    if op == 'adopt-view':
        return adopt_view(request, node_store, view_root, manifest, view_identity)
    raise StorageError(f'unknown node operation {op}')


def bind_view(request: dict, store: Store, root: Path, manifest: dict) -> dict:
    source = validate_view(request['source_view'])
    previous = store.get('views', view_record_key(source))
    if previous is None or any(previous[f] != source[f] for f in VIEW_IDENTITY_FIELDS):
        raise StorageError('prepared source ownership changed before binding')
    if source['is_home_view'] or source['snapshot_manifest_id'] != manifest['manifest_id']:
        raise StorageError('binding requires the exact working-copy manifest')
    if source['node_id'] != request['node_id'] or not Path(source['hub_path']).is_relative_to(root) or Path(source['hub_path']) == root:
        raise StorageError('prepared source is outside this node working-copy storage')
    if source['path'] != str(payload(Path(source['hub_path']), manifest)) or read_json(Path(source['hub_path'])/'manifest.json') != manifest:
        raise StorageError('prepared source hub differs from its manifest')
    require_serving_filesystem(source['path'])
    stamp = verify_tree(source['path'], manifest, stamp=source['verification'], full=False)
    source = {**source, 'verification': stamp,
              'verified_at': now() if stamp['method'] == 'sha256' else source['verified_at']}
    target = {k: v for k, v in source.items() if k != 'binding_schema'}
    record = shared_view({**target, 'schema_version': request.get('view_schema', 1),
                          'spec_id': request['spec_id'], 'rank': request['rank'],
                          'topology_id': request['topology_id'], 'pinned': False})
    key = view_record_key(record)
    existing = store.get('views', key)
    if existing and any(existing[f] != record[f] for f in VIEW_IDENTITY_FIELDS):
        raise StorageError('target recipe already owns a different prepared copy')
    if store.get('transactions', key) is not None:
        raise StorageError('target recipe has an incomplete preparation; resume or purge it first')
    # Upgrade every old owner before adding an alias. A failed upgrade leaves
    # protected records and the original files; retry completes the conversion.
    for owner in copy_references(source, store.views()):
        store.put('views', view_record_key(owner), shared_view(owner))
    if existing:
        record['pinned'] = existing['pinned']
    store.put('views', key, record)
    return {'view': record}


def release_view(request: dict, store: Store, root: Path, manifest: dict) -> dict:
    record = validate_view(request['view'])
    if record['is_home_view'] or record['snapshot_manifest_id'] != manifest['manifest_id']:
        raise StorageError('working-copy release requires the exact manifest')
    key = view_record_key(record)
    current = store.get('views', key)
    if current and any(current[f] != record[f] for f in VIEW_IDENTITY_FIELDS):
        raise StorageError('prepared ownership changed before release')
    records = reconcile_views([*request['all_views'], *store.views()])
    owners = copy_references(record, records)
    if record['pinned'] or any(v['pinned'] for v in owners if view_record_key(v) == key):
        raise StorageError('prepared binding is pinned')
    remaining = [v for v in owners if view_record_key(v) != key]
    hub = Path(record['hub_path'])
    removed = False
    if not remaining and (hub.exists() or hub.is_symlink()):
        if current is None:
            raise StorageError('node ownership is missing; refusing physical deletion')
        for pending in store.records('transactions'):
            for field in ('stage', 'destination', 'path'):
                path = Path(pending[field])
                if path == hub or hub in path.parents or path in hub.parents:
                    raise StorageError('an incomplete preparation still references the copy')
        remove_managed_hub(hub, root, manifest, verification=record['verification'])
        removed = True
    # Retain node ownership until the controller has acknowledged forgetting
    # this binding. Lost replies must leave proof for a safe cleanup retry.
    return {'removed': removed, 'release_ready': True, 'retained_bindings': len(remaining)}


def main() -> int:
    try:
        request=json.load(sys.stdin)
        print(json.dumps(run(request),sort_keys=True))
        return 0
    except (StorageError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 2

if __name__=='__main__':
    raise SystemExit(main())
