"""Public controller job commands. Keep the original lifecycle scripts authoritative."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import io
import json
import os
from pathlib import Path
import re
import select
import signal
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from model_library.verification_process import cancellation_signals, parent_death_guard
from scripts.document_cli import ERROR_CODES, UsageError, emit, failure
from scripts.job_request import (CHANGES, allowed, binding, flags, is_preview,
                                 make_record, operation, parse)
from scripts.job_store import (ACTIVE, MAX_OUTPUT, MissingRequest, Store, StoreBusy, Unknown,
                               UnsafeControllerDirectory, checked_id, encoded)
from scripts.terminal_format import TerminalWriter, emit_help

HELP = """\
usage: pulsar job list [--json]
       pulsar job show ID [--json]
       pulsar job follow ID [--json]
       pulsar job cancel ID [--request-id NEW_ID] [--json]

Use the request ID to inspect a controller job.

  list       List the recorded jobs.
  show       Check one job and its exit status.
  follow     Wait for the final result. Ctrl-C leaves the job running.
  cancel     Request interruption. Check the final result for cleanup.

Use --detach for acquire, prepare, restore, archive, full verification, image stage, start or guarded run.
Use --bind-client with guarded run --detach to end the trial on client disconnect.
A request ID starts with eight lowercase hexadecimal Unix time digits followed by 24 random hexadecimal digits.
"""
STORE_ERRORS = (Unknown, OSError, sqlite3.Error, ValueError, KeyError, TypeError, IndexError, RecursionError)
UNCERTAIN = 'Cannot confirm the controller job record. Inspect the affected files or services before retrying.'
EMERGENCY = {'stop', 'guarded.stop'}


def controller_store():
    root = ROOT
    if os.environ.get('PULSAR_SELFTEST') == '1' and 'PULSAR_JOB_TEST_ROOT' in os.environ:
        root = Path(os.environ['PULSAR_JOB_TEST_ROOT'])
        if not root.is_absolute():
            raise Unknown('Use an absolute test directory.')
    warned = False

    def warn_pending():
        nonlocal warned
        if not warned:
            TerminalWriter(stream=sys.stderr).emit(
                'Warning: The controller saved the change record. Its change log entry is pending. '
                'Check the log directory before submitting another change.', role='warn')
            warned = True

    return Store(root, warn_pending=warn_pending)


def command(argv, *, menu=False):
    """Fixed executable choices only. No command string or inherited dispatch bypass."""
    scripts = ROOT / 'scripts'
    if menu:
        name = argv[0]
        if name == 'reviewed-stop':
            return [str(scripts/'stop-reviewed.sh'), 'reviewed-apply', *argv[1:]]
        if name == 'model':
            return [str(scripts/'model-library.sh'), *argv[1:]]
        if name == 'stop':
            return [str(scripts/'down.sh'), *argv[1:]]
        raise UsageError('command', 'invalid menu operation')
    if argv[0] in ('topology', 'ssh-trust', 'models'):
        path = {'topology': 'topology.sh', 'ssh-trust': 'topology-ssh-trust.sh', 'models': 'model-storage.sh'}
        return [str(scripts/path[argv[0]]), *argv[1:]]
    if argv[:2] == ['configure', 'archive-root']:
        return [str(scripts/'configure-archive-root.sh'), *argv[2:]]
    return [sys.executable, str(scripts/'public_cli.py'), *argv]


def summary(job):
    return {name: job[name] for name in ('job_id', 'op', 'state', 'spec', 'nodes', 'exit_status', 'detached')}


def display(rows, machine, *, listing=False):
    if machine:
        emit({'jobs': rows} if listing else rows[0], json_output=True)
    else:
        out = TerminalWriter()
        if not rows:
            out.emit('No controller jobs recorded.')
        for row in rows:
            out.emit(row['op'].replace('.', ' '), role='heading')
            if out.width < 42:
                out.emit(row['job_id'])
            else:
                out.field('Job', row['job_id'])
            out.field('State', row['state'].replace('_', ' '))
            if row['exit_status'] is not None:
                out.field('Exit status', str(row['exit_status']))
    return 0


POLL_INTERVAL = .25


def poll_status(read):
    """Contention postpones a poll. Missing or damaged state is still an error."""
    try:
        return read()
    except StoreBusy:
        return None


def follow(store, key, machine, *, bound=None, replay=False):
    if bound:
        os.set_blocking(bound.fileno(), False)
    with cancellation_signals() as interrupted, store.reader(key) as read:
        while True:
            job = poll_status(read)
            if job is not None and job['state'] not in ACTIVE:
                break
            signum = interrupted['signal']
            if signum:
                return failure(RuntimeError('Stopped waiting for the job.'), json_output=machine,
                               code='cancelled', exit_code=128 + signum)
            # SSH can disappear without signaling the process. Disconnecting
            # an ordinary observer must not leave a polling process behind.
            if lost_channel(sys.stdout.fileno()):
                return 129
            if bound:
                try:
                    os.write(bound.fileno(), b'.')
                except BlockingIOError:
                    # A queued heartbeat already exists. Never block the client.
                    time.sleep(POLL_INTERVAL)
                    continue
                except BrokenPipeError:
                    bound = None
            time.sleep(POLL_INTERVAL)
    if job['state'] == 'unknown':
        raise Unknown(UNCERTAIN)
    output = job['output']
    if output:
        if machine:
            if job['document'] and not replay:
                if job['exit_status']:
                    code = 'check_incomplete' if job['exit_status'] == 3 else 'prerequisite_failed'
                    exc = RuntimeError(ERROR_CODES[code][1])
                    exc.envelope_details = [json.loads(output)]
                    return failure(exc, json_output=True, code=code, exit_code=job['exit_status'])
                emit(json.loads(output), json_output=True)
            else:
                print(output)
        else:
            print(json.dumps(json.loads(output), indent=2))
    elif job['result_required']:
        raise Unknown('The complete result is unavailable. Inspect the operation before submitting another request.')
    elif machine:
        if job['exit_status']:
            return failure(RuntimeError('The recorded command failed. Inspect its original output.'),
                           json_output=True, code='prerequisite_failed', exit_code=job['exit_status'])
        emit(summary(job), json_output=True)
    else:
        display([summary(job)], False)
    return job['exit_status']


def lost_channel(fd):
    poll = select.poll()
    poll.register(fd, select.POLLERR | select.POLLHUP)
    return bool(poll.poll(0))


def job_command(store, argv, options, machine):
    words = [word for word in argv[1:] if word != '--json']
    if '-h' in words or '--help' in words:
        emit_help(HELP)
        return 0
    if words == ['list'] and not options:
        return display([summary(j) for j in store.inspect()], machine, listing=True)
    if len(words) != 2 or words[0] not in ('show', 'follow', 'cancel'):
        raise UsageError('command', 'use pulsar job list, show ID, follow ID or cancel ID')
    action, key = words
    checked_id(key)
    if action == 'cancel':
        if options.get('--request-id') == key:
            raise UsageError('--request-id', 'use a separate request ID for cancellation')
        return submit(store, argv, options, machine)
    if options:
        raise UsageError('command', 'job inspection accepts only --json')
    return follow(store, key, machine) if action == 'follow' else display([summary(store.inspect(key))], machine)


def cancellation(store, argv):
    key = next(word for word in argv[2:] if word != '--json')
    # Only fixed, argument-free diagnostics may be retained verbatim.
    try:
        record = store.inspect(key, cancel=True)
    except MissingRequest:
        return 3, error_output('check_incomplete', MissingRequest.message)
    except Unknown:
        return 3, error_output('check_incomplete', UNCERTAIN)
    if not record['detached']:
        return 2, error_output('usage_error', 'job: interrupt a foreground command in its terminal')
    if record['state'] == 'unknown':
        return 3, error_output('check_incomplete', UNCERTAIN)
    result = dict(summary(record), cancellation_requested=record['state'] == 'cancelling')
    return 0, safe_result(encoded({'schema_version': 1, 'ok': True, 'result': result}), 0)


def error_output(code, message):
    return encoded({'schema_version': 1, 'ok': False,
                    'error': {'code': code, 'message': message, 'details': []}})


# Diagnostics may contain another command's complete argv, including
# lock-holder descriptions from /proc. An error can also be truncated before
# the command name. Persist typed facts and a fixed explanation, never try
# to recover argument boundaries from a free-form diagnostic.
PRIVATE_FIELDS = re.compile(
    r'(?i)(?:^|[_-])(?:api[_-]?key|authorization|token|password|secret|credentials?|env|environ(?:ment)?|'
    r'cmd(?:line)?|command(?:[_-]?line)?|argv|arguments|stdout|stderr|traceback)$')
DIAGNOSTICS = {'message', 'detail', 'details', 'diagnostic', 'diagnostics', 'reason', 'error', 'errors',
               'blockers', 'note', 'fix', 'warning', 'warnings', 'failure', 'log', 'logs'}


def stored_text(text, field, explanation):
    words = ' '.join(text.split()).lower()
    for busy in ('the model library is busy', 'the prepared model files are busy'):
        if busy in words:
            return busy + '. Check the active operation before retrying.'
    if field in DIAGNOSTICS or 'left behind by ' in words or re.search(
            r'(?i)(?:^|[ /])pulsar\s+[-a-z]|\bpids? [0-9]+, started ', words):
        return explanation
    from scripts.public_cli import redact_diagnostic
    return re.sub(r'(?i)(--review-token(?:=|\s+))\S+', r'\1<redacted>', redact_diagnostic(text))


def safe_result(raw, status, *, standalone=False):
    """Only persist a bounded JSON result. No traces, raw streams or process arguments."""
    if not raw or len(raw) > MAX_OUTPUT:
        return None
    try:
        value = json.loads(raw)
        if not isinstance(value, dict):
            return None
        if not standalone:
            if value.get('schema_version') != 1 or value.get('ok') is not (status == 0):
                return None
            if not isinstance(value.get('result' if status == 0 else 'error'), dict):
                return None
        error = value.get('error')
        code = error.get('code') if isinstance(error, dict) else None
        explanation = ERROR_CODES.get(code, (None, 'Diagnostic text omitted from the stored result.'))[1]

        def clean(item, field=''):
            if isinstance(item, list):
                return [clean(x, field) for x in item]
            if isinstance(item, dict):
                return {stored_text(k, '', explanation): '<redacted>' if PRIVATE_FIELDS.search(k)
                        else clean(v, k.lower()) for k, v in item.items()}
            if isinstance(item, str):
                return stored_text(item, field, explanation)
            return item

        result = encoded(clean(value))
        return result if len(result) <= MAX_OUTPUT else None
    except (ValueError, TypeError, RecursionError):
        return None


@contextmanager
def menu_interrupts(notice_fd):
    """Retain the sender of a menu SIGINT until the child can be identified."""
    if notice_fd is None:
        yield None
        return
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
    try:
        yield previous
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def cancellation_requested(read, job):
    current = poll_status(read)
    if current is None:
        return None
    if current['owner'] != job['owner'] or current['state'] not in ('running', 'cancelling'):
        raise Unknown('The controller cannot confirm job ownership.')
    return current['state'] == 'cancelling'


def run(store, job, cmd, *, detached=False, bound=False, spool=None, notice_fd=None, pass_fds=()):
    """Signal only our still-unreaped child. Its public wrapper owns node cleanup."""
    env = os.environ.copy()
    if detached:
        for key in ('PULSAR_VERIFICATION_OWNER', 'PULSAR_VERIFICATION_REPORT', 'PULSAR_VERIFICATION_REPORT_FD',
                    'PULSAR_MODEL_LIBRARY_LOCK_FD', 'PULSAR_ARCHIVE_CONFIG_LOCKED', 'PULSAR_TRACE_TIMING',
                    '_PULSAR_TRACE_DIR'):
            env.pop(key, None)
        env['PULSAR_COMMAND_LINE'] = 'pulsar job ' + job['job_id']
        env['PULSAR_COMMAND_PID'] = str(os.getpid())
    parent = os.getpid()
    memory_reply = isinstance(spool, io.BytesIO)
    reader = store.reader(job['job_id']) if detached else nullcontext()
    with cancellation_signals() as interrupted, menu_interrupts(notice_fd) as child_mask, reader as read:
        def prepare_child():
            parent_death_guard(parent)
            if child_mask is not None:
                signal.signal(signal.SIGINT, signal.SIG_DFL)
                signal.pthread_sigmask(signal.SIG_SETMASK, child_mask)

        if detached:
            # Never start on an unconfirmed reservation. Once running, a busy
            # index delays only the next cancellation check, not the command.
            until = time.monotonic() + 5
            while True:
                cancel = cancellation_requested(read, job)
                if cancel or interrupted['signal'] or (bound and lost_channel(0)):
                    signum = interrupted['signal'] or signal.SIGTERM
                    return 128 + signum, error_output('cancelled', 'Cancelled before dispatch.')
                if cancel is not None:
                    break
                if time.monotonic() >= until:
                    return 3, error_output('check_incomplete', 'Request store busy. Nothing was dispatched.')
                time.sleep(POLL_INTERVAL)
        worker = subprocess.Popen(cmd, env=env, close_fds=True, pass_fds=pass_fds,
                                  stdin=subprocess.DEVNULL if detached else None,
                                  stdout=subprocess.PIPE if detached or memory_reply else spool,
                                  stderr=subprocess.DEVNULL if detached else None,
                                  preexec_fn=prepare_child)
        deadline = time.monotonic() + 15
        next_poll = time.monotonic() + POLL_INTERVAL
        pending = bytearray()
        sent = False
        try:
            while True:
                readers = [worker.stdout] if worker.stdout else []
                if bound:
                    readers.append(0)
                if readers:
                    ready = select.select(readers, [], [], .1)[0]
                    if 0 in ready:
                        if os.read(0, 4096):
                            deadline = time.monotonic() + 15
                        else:
                            deadline = 0
                            bound = False
                    if worker.stdout in ready:
                        block = os.read(worker.stdout.fileno(), 65536)
                        if not block:
                            worker.stdout.close()
                            worker.stdout = None
                        elif memory_reply:
                            spool.write(block)
                        elif len(pending) <= MAX_OUTPUT:
                            pending.extend(block)
                elif worker.poll() is None:
                    time.sleep(.05)
                code = worker.poll()
                if notice_fd is not None:
                    # Poll first so a child that signals its waiter immediately
                    # before exiting cannot race past the notification.
                    info = signal.sigtimedwait({signal.SIGINT}, 0)
                    if info is not None:
                        os.write(notice_fd, b'!')
                        # Terminal Ctrl-C already reaches our whole foreground
                        # group. Do not echo a child's own notification either.
                        if info.si_pid not in (0, worker.pid):
                            interrupted['signal'] = signal.SIGINT
                if code is not None and not worker.stdout:
                    break
                if sent or code is not None:
                    continue
                lost_client = not detached and 'SSH_CONNECTION' in env and lost_channel(sys.stdout.fileno())
                now = time.monotonic()
                stop = interrupted['signal'] or lost_client or (bound and now >= deadline) or not deadline
                if detached and not stop and now >= next_poll:
                    next_poll = now + POLL_INTERVAL
                    stop = cancellation_requested(read, job)
                if stop:
                    worker.send_signal(interrupted['signal'] or signal.SIGTERM)
                    sent = True
        finally:
            if worker.poll() is None:
                worker.terminate()
                worker.wait()
            if worker.stdout:
                worker.stdout.close()
    if code < 0:
        code = 128 - code
    if spool:
        spool.seek(0)
        if not job['result_required']:
            return code, None
        pending = spool.read(MAX_OUTPUT + 1)
        spool.seek(0)
    result = safe_result(pending, code, standalone=job['document'])
    if detached and not result:
        if 128 < code <= 160:
            return code, error_output('cleanup_incomplete', 'Worker cleanup could not be confirmed.')
        return 3, error_output('check_incomplete', 'Cannot confirm a bounded operation result. Inspect its effects.')
    return code, result


def frozen_inputs(argv, options, folder, job, *, environment=None):
    """Stage input documents before the submitter can disconnect or remove them."""
    fingerprint, args, staged = binding(argv, options, folder=folder)
    if fingerprint != job['fingerprint']:
        raise Unknown('Input documents changed during submission.')
    if environment is not None:
        for name, value in staged.items():
            if value is None:
                environment.pop(name, None)
            else:
                environment[name] = value
    if args[:2] == ['models', 'check']:
        args[0] = 'model'
    if '--json' not in args:
        args.append('--json')
    return args


def worker_main():
    # The worker command line contains no operator arguments or credentials.
    store = controller_store()
    argv, options, key, previous = json.loads(sys.stdin.buffer.readline())
    # Strict readers reject symlinks in every component of a staged path.
    base = Path(tempfile.gettempdir()).resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix='pulsar-job-', dir=base) as folder:
        record = store.inspect(key)
        args = frozen_inputs(argv, options, folder, record, environment=os.environ)
        os.environ['TMPDIR'] = str(base)
        job = store.take(key, previous)
        code, output = run(store, job, command(args), detached=True, bound='--bind-client' in options)
        store.finish(job, code, output)
    return code


def awaiting_transfer(job):
    return job['state'] == 'starting' or (job['state'] == 'cancelling' and not job.get('worker_owned'))


def wait_for_worker(store, key, worker=None):
    """Both submitters and duplicate requests acknowledge the same handoff."""
    deadline = time.monotonic() + 30
    with store.reader(key) as read:
        while True:
            # Observe exit before checking the durable receipt. A fast worker
            # can finish and publish its result between two consecutive polls.
            exited = worker is not None and worker.poll() is not None
            current = poll_status(read)
            if current is not None:
                if current['state'] == 'unknown':
                    raise Unknown(UNCERTAIN)
                if not awaiting_transfer(current):
                    return current
                if exited:
                    raise Unknown(UNCERTAIN)
            if time.monotonic() >= deadline:
                raise Unknown(UNCERTAIN)
            time.sleep(.05)


def start_worker(store, job, argv, options, machine):
    environment = dict(os.environ, PULSAR_COMMAND_LINE='pulsar job ' + job['job_id'])
    worker = subprocess.Popen([sys.executable, __file__, '_worker'], start_new_session=True,
                              close_fds=True, stdin=subprocess.PIPE, env=environment,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        worker.stdin.write((encoded([argv, options, job['job_id'], job['owner']]) + '\n').encode())
        worker.stdin.flush()
        current = wait_for_worker(store, job['job_id'], worker)
        if '--bind-client' in options:
            return follow(store, job['job_id'], machine, bound=worker.stdin)
        return display([summary(current)], machine)
    finally:
        worker.stdin.close()


@contextmanager
def stop_target_pipe():
    """Optional accounting must never prevent an emergency Stop."""
    try:
        reader, writer = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        yield None
        return
    with os.fdopen(reader, 'rb', buffering=0) as receipt, os.fdopen(writer, 'wb'):
        # Never repurpose a standard stream that the caller closed.
        yield (receipt, writer) if writer >= 3 else None


def reviewed_stop(store, job, cmd, notice_fd):
    """Receive only the approved spec and machine IDs, separately from menu output."""
    warning = 'Warning: Stop target details are unavailable for the change log.'
    targets = None
    with stop_target_pipe() as pipe:
        if pipe is None:
            TerminalWriter(stream=sys.stderr).emit(warning, role='warn')
            code, _ = run(store, job, cmd, notice_fd=notice_fd)
        else:
            receipt, writer = pipe
            cmd[2:2] = ['--targets-fd', str(writer)]
            code, _ = run(store, job, cmd, notice_fd=notice_fd, pass_fds=(writer,))
            # A refusal before the locked review produces no receipt. Never
            # wait for a descriptor inherited by another process to close.
            try:
                raw = receipt.read(4096)
                if raw or code == 0:
                    spec, nodes = json.loads(raw or b'')
                    if (spec is not None and not re.fullmatch('[a-f0-9]{64}', spec)
                            or not isinstance(nodes, list) or not nodes
                            or not all(re.fullmatch('[A-Za-z0-9_.-]{1,128}', node) for node in nodes)):
                        raise ValueError('Invalid reviewed Stop targets')
                    targets = spec, nodes
            except (OSError, ValueError, TypeError, RecursionError):
                TerminalWriter(stream=sys.stderr).emit(warning, role='warn')
    store.finish(job, code, targets=targets)
    return code


def submit(store, argv, options, machine, *, menu=False, notice_fd=None):
    op = 'stop' if menu and argv[0] == 'reviewed-stop' else operation(argv)
    help_requested = any(flag in ('-h', '--help') and value is None for flag, value in flags(argv))
    # The draft image stage parser accepts --help instead of the required plan ID.
    if argv[:3] == ['image', 'stage', '--flare-plan'] and ('--help' in argv or '-h' in argv):
        help_requested = True
    if not menu and (op not in CHANGES and not options or is_preview(op, argv) or help_requested):
        if options:
            raise UsageError('command', 'job options require an action or full verification')
        cmd = command(argv)
        os.execv(cmd[0], cmd)
    if not menu:
        allowed(op, argv, options)
        if machine and argv[0] in ('start', 'stop', 'model', 'image'):
            from scripts.public_cli import require_complete_spec_id
            require_complete_spec_id(argv[0], [word for word in argv[1:] if word != '--json'])
    record = make_record(op, argv, options)
    try:
        job, new = store.reserve(record, immediate=op in EMERGENCY and not options)
    except UsageError:
        raise
    except STORE_ERRORS as exc:
        if op not in EMERGENCY or options:
            if isinstance(exc, UnsafeControllerDirectory):
                raise
            raise Unknown(UNCERTAIN) from None
        TerminalWriter(stream=sys.stderr).emit('Warning: Stop will run without a request record. '
                                               'Inspect the service before repeating Stop.', role='warn')
        cmd = command(argv, menu=menu)
        os.execv(cmd[0], cmd)
    if not new:
        if job['state'] == 'unknown':
            raise Unknown(UNCERTAIN)
        if job['detached']:
            if awaiting_transfer(job):
                job = wait_for_worker(store, job['job_id'])
            return display([summary(job)], machine)
        return follow(store, job['job_id'], machine, replay=True)
    if job['detached']:
        return start_worker(store, job, argv, options, machine)
    if op == 'job.cancel':
        code, output = cancellation(store, argv)
        store.finish(job, code, output)
        return follow(store, job['job_id'], machine)
    cmd = command(argv, menu=menu)
    if menu and argv[0] == 'reviewed-stop':
        return reviewed_stop(store, job, cmd, notice_fd)
    if machine or job['result_required']:
        # Emit exactly one JSON document, even if the terminal record fails
        # to commit. Unkeyed commands do not retain their spool in the index.
        # The two unkeyed Stop replies are compact. Never make emergency
        # dispatch depend on allocating a temporary file for the receipt.
        with (io.BytesIO() if op in EMERGENCY and not options else tempfile.TemporaryFile()) as spool:
            code, output = run(store, job, cmd, spool=spool, notice_fd=notice_fd)
            store.finish(job, code, output)
            shutil.copyfileobj(spool, sys.stdout.buffer)
        return code
    code, _ = run(store, job, cmd, notice_fd=notice_fd)
    store.finish(job, code)
    return code


def main(argv):
    machine = '--json' in argv
    try:
        store = controller_store()
        if argv[0] == '_menu-wait':
            return submit(store, argv[2:], {}, machine, menu=True, notice_fd=int(argv[1]))
        if argv[0] == '_menu':
            return submit(store, argv[1:], {}, machine, menu=True)
        # These families accept --json anywhere, including before a subcommand.
        if machine and argv[0] in ('guarded', 'model', 'evidence', 'image', 'start', 'stop', 'observe', 'job'):
            argv = [word for word in argv if word != '--json'] + ['--json']
        argv, options = parse(argv)
        if argv[0] == 'job':
            return job_command(store, argv, options, machine)
        return submit(store, argv, options, machine)
    except UsageError as exc:
        return failure(exc, json_output=machine)
    except STORE_ERRORS as exc:
        return failure(exc if isinstance(exc, Unknown) else Unknown(UNCERTAIN),
                       json_output=machine, code='check_incomplete')


if __name__ == '__main__':
    raise SystemExit(worker_main() if sys.argv[1:] == ['_worker'] else main(sys.argv[1:]))
