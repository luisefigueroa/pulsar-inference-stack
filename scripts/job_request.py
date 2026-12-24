"""Translate one operator invocation to a controller request. No lifecycle actions."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re

from release_spec.immutable_io import ImmutableDescriptorDirectoryError, read_absolute_file
from scripts.document_cli import UsageError
from scripts.job_store import checked_id, digest, encoded, identity, request_id
from scripts.spec_selector import VALUE_OPTIONS, SPEC_ID, job_option, spec_position

ROOT = Path(__file__).resolve().parents[1]

# This is maximum authority, including calls with both a preview and an apply form.
# Observation and verification-cache refreshes alone do not grant change authority.
CHANGES = {
    'start', 'stop', 'guarded.run', 'guarded.stop', 'guarded.reconcile', 'model.check',
    'model.acquire', 'model.prepare', 'model.restore', 'image.stage', 'job.cancel',
    'evidence.measurement', 'evidence.evaluate',
    # Documented commands awaiting advertisement in the public contract.
    'model.archive.create', 'model.move', 'model.pin', 'model.unpin', 'model.purge', 'model.remove',
    'topology.setup', 'topology.configure', 'topology.forget', 'ssh-trust.enroll',
    'configure.archive-root.set', 'configure.archive-root.disable',
}
DOCUMENTS = {'configure.archive-root.set', 'configure.archive-root.disable', 'topology.forget'}
DETACHABLE = {'model.acquire', 'model.prepare', 'model.restore', 'model.archive.create',
              'model.archive.verify', 'image.stage', 'start', 'guarded.run'}
FULL = {'model.info', 'model.check', 'observe'}
INPUTS = {'--spec-file', '--manifest', '--settings-file', '--override-file', '--memory-estimate-file',
          '--input', '--policy-file', '--draft', '--publisher', '--inspection', '--image-inspection',
          '--seccomp-profile'}
VALUES = VALUE_OPTIONS | INPUTS | {'--plan-id', '--output-dir', '--run-id', '--spec-id', '--candidate',
                                   '--operation', '--out', '--measurements-dir', '--export-tag', '--flare-plan'}
PREVIEWS = {'model.acquire', 'model.prepare', 'model.restore', 'model.archive.create', 'model.move',
            'model.pin', 'model.unpin', 'model.purge', 'model.remove', 'image.stage',
            'topology.configure', 'topology.forget'}


def operation(argv):
    command = argv[0]
    length = (1 if command in ('start', 'stop', 'observe') else
              3 if command == 'configure' or argv[:2] == ['model', 'archive'] else 2)
    name = '.'.join(argv[:length])
    return 'model.check' if name == 'models.check' else name


def parse(argv):
    """Remove only job options, without changing a value into a permission."""
    options = {}
    rest = []
    i = 0
    while i < len(argv):
        word = argv[i]
        i += 1
        option = job_option(word)
        if option:
            if option in options:
                raise UsageError(option, 'supply this option only once')
            if word.startswith('--request-id='):
                options[option] = checked_id(word.partition('=')[2])
            elif word == '--request-id':
                if i == len(argv):
                    raise UsageError(word, 'supply a request ID')
                options[word] = checked_id(argv[i])
                i += 1
            else:
                options[word] = True
        else:
            rest.append(word)
            if word in VALUES and i < len(argv):
                if job_option(argv[i]):
                    raise UsageError(word, 'supply a value before the job options')
                rest.append(argv[i])
                i += 1
    return rest, options


def flags(argv):
    """The public envelope wrapper removes --json before the individual parsers."""
    words = iter(word for word in argv if word != '--json')
    for word in words:
        if word in VALUES:
            yield word, next(words, None)
        elif word.startswith('--') and '=' in word:
            yield tuple(word.split('=', 1))
        elif word.startswith('-'):
            yield word, None


def is_preview(op, argv):
    switches = {word for word, value in flags(argv) if value is None}
    return (op == 'start' and '--dry-run' in switches or
            op in PREVIEWS and '--plan' in switches and not switches.intersection(('--yes', '-y')))


def allowed(op, argv, options):
    switches = {word for word, value in flags(argv) if value is None}
    if '--bind-client' in options and (op != 'guarded.run' or '--detach' not in options):
        raise UsageError('--bind-client', 'use only with guarded run --detach')
    if '--detach' in options:
        if op not in DETACHABLE and not (op in FULL and '--full' in switches):
            raise UsageError('--detach', 'this operation does not support detached execution')
        if op in {'model.acquire', 'model.prepare', 'model.restore', 'model.archive.create',
                  'guarded.run', 'image.stage'} and not switches.intersection(('--yes', '-y')):
            raise UsageError('--detach', 'review the action and supply the required --yes')
        if op == 'model.acquire' and '--discard-acquisition' in argv:
            raise UsageError('--detach', 'discard requires foreground execution')
    elif op not in CHANGES:
        raise UsageError('--request-id', 'use with a change or a detached operation')


def client_host():
    source = os.environ.get('SSH_CONNECTION', '').split()
    if not source:
        return 'local'
    try:
        return str(ipaddress.ip_address(source[0])) if len(source) == 4 else None
    except ValueError:
        return None


def document(path, limit=16 * 1024**2):
    """Bounded input for optional metadata and request binding. Never read a pipe."""
    try:
        return read_absolute_file(path.absolute(), label='controller document', limit=limit)
    except (OSError, ImmutableDescriptorDirectoryError):
        return None


def object_at(path):
    try:
        value = json.loads(document(path) or b'{}')
        return value if isinstance(value, dict) else {}
    except (ValueError, RecursionError):
        return {}


def targets(op, argv):
    """Only use spec digests and node IDs from this controller's membership."""
    if argv[0] == 'reviewed-stop':
        # The first argument is a review fingerprint, not a spec. Only the
        # fresh, approved selection under the lifecycle lock identifies it.
        return None, None
    args = dict(flags(argv))
    i, _ = spec_position(argv[0], argv[1:])
    spec = args.get('--spec-id') or (argv[1+i] if i is not None else '')
    if not isinstance(spec, str) or not SPEC_ID.fullmatch(spec):
        spec = None
    path = args.get('--spec-file')
    if not path and os.environ.get('PULSAR_SPEC_FILE'):
        path = ROOT / os.environ['PULSAR_SPEC_FILE']
    candidate = {}
    if path and op.startswith(('model.', 'guarded.', 'image.', 'start', 'stop')):
        candidate = object_at(Path(path))
        supplied = candidate.get('spec_id')
        if not spec and isinstance(supplied, str) and SPEC_ID.fullmatch(supplied):
            spec = supplied
    topology = object_at(Path(os.environ.get('CLUSTER_TOPOLOGY_FILE') or ROOT/'.cluster-topology.json'))
    try:
        nodes = sorted(topology['nodes'], key=lambda row: row['rank'])
        ids = [node['node_id'] for node in nodes]
        if not all(re.fullmatch('[A-Za-z0-9_.-]{1,128}', name) for name in ids):
            return spec, None
        selector = args.get('--placement-nodes') or args.get('--node')
        if selector:
            by_name = {node['hostname']: node['node_id'] for node in nodes}
            by_name.update({key: key for key in ids})
            return spec, [by_name[name] for name in selector.split(',')]
        if op in ('topology.forget', 'ssh-trust.enroll') or (op == 'stop' and '--all' in argv):
            return spec, ids
        # Overlays and retained bindings can select a different set than the
        # first N members. Do not infer a placement from recipe geometry.
    except (KeyError, TypeError, ValueError):
        pass
    return spec, None


def missing_overlay(path):
    """Only an absent overlay selects defaults. Never mask an unsafe input."""
    if '..' in path.parts:
        return False
    try:
        path.lstat()
    except FileNotFoundError:
        return not any(parent.is_symlink() for parent in path.parents)
    except OSError:
        pass
    return False


def binding(argv, options, *, folder=None):
    """Fingerprint the exact buffer staged for execution, without reopening the source."""
    documents = []
    args = list(argv)
    staged = {}
    pairs = dict(flags(argv))
    op = operation(argv)
    settings = {name: os.environ.get(name) for name in (
        'PULSAR_MODEL_LIBRARY_DIR', 'PULSAR_COLD_ROOT', 'PULSAR_HOT_ROOT', 'PULSAR_HOME_ROOT',
        'PULSAR_SPEC_FILE', 'PULSAR_RELEASES_ROOT', 'CLUSTER_TOPOLOGY_FILE', 'PULSAR_OVERLAY_PATH',
        'PULSAR_SETUP_ROOT', '_PULSAR_STORAGE_REVIEW', '_PULSAR_IMAGE_REVIEW', '_PULSAR_SERVE_TOPOLOGY',
        'PULSAR_OVERRIDE_FILE', '_PULSAR_SETTINGS_JSON', '_PULSAR_SETTINGS_ID')}

    def read(option, value, *, stage=False, optional=False):
        if stage and '--detach' in options and (not value or str(value).startswith('-')):
            raise UsageError(option, 'supply a document path')
        data = document(Path(value))
        if (data is None and stage and '--detach' in options
                and not (optional and missing_overlay(Path(value)))):
            raise UsageError(option, 'detached inputs must be readable regular files up to 16 MiB')
        documents.append([option, hashlib.sha256(data).hexdigest() if data is not None else None])
        if folder and stage:
            path = Path(folder) / f'{len(documents)}.json'
            # A missing overlay stays absent even if the operator creates it later.
            if data is not None:
                path.write_bytes(data)
            return str(path)
        return value

    def environment_input(label, name, *, default=None):
        # Unlike flags, the shell reads environment paths from the checkout.
        path = ROOT / (settings[name] or default)
        value = read(label, path, stage=True, optional=default is not None)
        if folder:
            staged[name] = value
            staged['_PULSAR_JOB_SOURCE_' + name] = settings[name]
            staged['_PULSAR_JOB_STAGED_' + name] = value

    exported = {'--spec-file': 'PULSAR_SPEC_FILE', '--override-file': 'PULSAR_OVERRIDE_FILE'}
    for index, word in enumerate(argv):
        option, equal, value = word.partition('=')
        if option in INPUTS and op != 'observe' and (equal or index + 1 < len(argv)):
            value = read(option, value if equal else argv[index + 1], stage=True)
            args[index if equal else index+1] = option + '=' + value if equal else value
            if folder and option in exported:
                # Only the option parser can select this path for a nested command.
                staged['_PULSAR_JOB_FLAG_' + exported[option]] = value
    if op.startswith(('model.', 'image.', 'guarded.run')) or op == 'start':
        if '--spec-file' not in pairs:
            selector, _ = spec_position(argv[0], argv[1:])
            spec = argv[1+selector] if selector is not None else ''
            implicit = settings['PULSAR_SPEC_FILE']
            if implicit:
                environment_input('implicit spec', 'PULSAR_SPEC_FILE')
            elif SPEC_ID.fullmatch(spec):
                read('catalog spec', Path(settings['PULSAR_RELEASES_ROOT'] or ROOT/'releases') / f'{spec}.json')
        environment_input('overlay', 'PULSAR_OVERLAY_PATH', default='.pulsar-overlay.json')
        if settings['PULSAR_OVERRIDE_FILE'] and '--override-file' not in pairs:
            environment_input('implicit override', 'PULSAR_OVERRIDE_FILE')
        read('site settings', ROOT/'.env')
    if op == 'evidence.evaluate' and pairs.get('--measurements-dir'):
        path = Path(pairs['--measurements-dir'])
        for item in sorted(path.glob('*.json')):
            read(item.name, item)
    fingerprint = digest(encoded([argv, options, documents, settings, os.getcwd()]))
    return fingerprint, args, staged


def make_record(op, argv, options):
    spec, nodes = targets(op, argv)
    detached = '--detach' in options
    return dict(job_id=options.get('--request-id') or request_id(), op=op, spec=spec, nodes=nodes,
                client_host=client_host(), fingerprint=binding(argv, options)[0], owner=identity(),
                document=not detached and (op in DOCUMENTS or argv[:2] == ['models', 'check']),
                result_required=detached or ('--json' in argv and '--request-id' in options),
                detached=detached, change=op in CHANGES, state='starting' if detached else 'running',
                exit_status=None)
