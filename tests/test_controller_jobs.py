"""Durability, approval and supervision tests. No network, Docker or live model."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import signal
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from scripts import controller_jobs as jobs, job_request, job_store
from scripts.document_cli import UsageError
from scripts.job_store import Store, Unknown, request_id

ROOT = Path(__file__).resolve().parents[1]
SPEC = 'a' * 64


class JobRecords(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(self.root)

    def record(self, key=None):
        return job_request.make_record('start', ['start', SPEC], {'--request-id': key or request_id()})

    def lines(self):
        return [json.loads(line) for line in self.store.log.read_text().splitlines()]

    def test_first_request_interrupted_before_schema_commit_can_retry(self):
        job = self.record()
        with patch.object(job_store.sqlite3, 'connect', side_effect=OSError('interrupted setup')):
            with self.assertRaises(OSError):
                self.store.reserve(job)
        self.assertFalse(self.store.index.exists())
        # A killed process can leave a private staging directory, which never
        # becomes a second index or a reason to overwrite existing files.
        abandoned = self.store.root.parent/'.controller-jobs-unpublished'
        abandoned.mkdir(mode=0o700)
        scratch = abandoned/self.store.index.name
        scratch.write_bytes(b'partial')
        with patch.object(job_store.os, 'rename', side_effect=OSError('publication interrupted')):
            with self.assertRaises(OSError):
                self.store.reserve(job)
        self.assertFalse(self.store.index.exists())
        self.assertTrue(self.store.reserve(job)[1])
        self.store.finish(job, 0)
        self.assertEqual(self.lines()[0]['req_id'], job['job_id'])
        self.assertEqual(scratch.read_bytes(), b'partial')

    def test_an_existing_schemaless_index_is_not_reinitialized(self):
        self.store.root.parent.mkdir(mode=0o700)
        self.store.root.mkdir(mode=0o700)
        self.store.index.touch(mode=0o600)
        self.store.log.write_text('prior history\n')
        before = self.store.index.stat().st_ino
        with self.assertRaises(sqlite3.DatabaseError):
            self.store.reserve(self.record())
        self.assertEqual(self.store.index.stat().st_ino, before)
        self.assertEqual(self.store.index.read_bytes(), b'')
        self.assertEqual(self.store.log.read_text(), 'prior history\n')

    def test_unconfirmed_terminal_commit_is_not_a_pending_log_warning(self):
        warnings = []
        store = Store(self.root, warn_pending=lambda: warnings.append(True))
        job = self.record()
        store.reserve(job)
        with patch.object(store, '_terminal', side_effect=OSError('write failed')), self.assertRaises(OSError):
            store.finish(job, 0)
        self.assertEqual(warnings, [])
        self.assertEqual(store.inspect(job['job_id'])['state'], 'running')

    def test_log_transaction_contention_preserves_a_confirmed_terminal_result(self):
        warnings = []
        store = Store(self.root, warn_pending=lambda: warnings.append(True))
        job = self.record()
        store.reserve(job)
        with patch.object(store, '_flush', side_effect=job_store.StoreBusy('lock timeout')):
            result = store.finish(job, 1)
        self.assertEqual(result['exit_status'], 1)
        self.assertEqual(warnings, [True])
        self.assertEqual(store.inspect(job['job_id'])['state'], 'failed')
        self.assertEqual(self.lines()[0]['exit_status'], 1)

    def test_clock_window_and_rollback_cannot_reopen_an_id(self):
        now = int(time.time())
        clock = self.enterContext(patch.object(job_store.time, 'time', return_value=now))
        for delta in (-job_store.WINDOW-1, 301):
            with self.assertRaises(UsageError):
                self.store.reserve(self.record(f'{now+delta:08x}' + 'f'*24))
            # A rejected first call must leave a usable request index.
        job = self.record()
        self.store.reserve(job)
        self.store.finish(job, 0)
        clock.return_value += job_store.WINDOW + 1
        self.store.reserve(self.record())
        self.assertEqual(self.lines(), [])
        with self.assertRaises(UsageError):
            self.store.reserve(job)
        clock.return_value = now
        with self.assertRaises(Unknown):
            self.store.reserve(job)

    def test_rotation_retains_active_and_replay_records(self):
        self.enterContext(patch.object(job_store, 'MAX_LINES', 2))
        first, active = self.record(), self.record()
        self.store.reserve(active)
        for job in (first, self.record(), self.record()):
            self.store.reserve(job)
            self.store.finish(job, 1)
        self.assertEqual(len(self.lines()), 2)
        self.assertNotIn(first['job_id'], {r['req_id'] for r in self.lines()})
        self.assertFalse(self.store.reserve(first)[1])
        with patch.object(job_store.time, 'time', return_value=time.time() + job_store.WINDOW + 1):
            self.store.reserve(self.record())
            self.assertEqual(self.store.inspect(active['job_id'])['state'], 'running')
        self.assertEqual(self.store.root.stat().st_mode & 0o777, 0o700)
        for path in self.store.root.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_polling_reuses_a_read_only_connection_and_checks_identity_and_damage(self):
        job = self.record()
        self.store.reserve(job)
        with patch.object(sqlite3, 'connect', wraps=sqlite3.connect) as connect:
            with self.store.reader(job['job_id']) as read:
                for _ in range(4):
                    self.assertEqual(read()['state'], 'running')
                self.assertEqual(connect.call_count, 1)
                self.assertTrue(connect.call_args.args[0].endswith('?mode=ro'))
                # A transient SQLite lock is retryable. Damaged state is not.
                with self.store.transaction() as db:
                    db.commit()
                    db.execute('BEGIN EXCLUSIVE')
                    with self.assertRaises(job_store.StoreBusy):
                        read()
                self.assertEqual(read()['state'], 'running')
                with self.store.transaction() as db:
                    db.execute("UPDATE jobs SET record='{}'")
                with self.assertRaisesRegex(Unknown, 'Damaged'):
                    jobs.poll_status(read)
                self.store.index.rename(self.store.root/'original')
                with self.assertRaises(FileNotFoundError):
                    jobs.poll_status(read)
                self.assertFalse(self.store.index.exists())
                self.store.index.touch(mode=0o600)
                with self.assertRaisesRegex(Unknown, 'index changed'):
                    jobs.poll_status(read)

    def test_only_a_vanishing_private_rollback_journal_may_have_zero_links(self):
        job = self.record()
        self.store.reserve(job)
        journal = Path(str(self.store.index) + '-journal')
        lstat = Path.lstat
        with self.store.reader(job['job_id']) as read, tempfile.TemporaryFile(dir=self.root) as unlinked:
            info = os.fstat(unlinked.fileno())
            self.assertEqual(info.st_nlink, 0)
            with patch.object(Path, 'lstat', lambda p: info if p == journal else lstat(p)):
                self.assertEqual(read()['state'], 'running')
            for target in (self.store.index, Path(str(self.store.index) + '-wal'), Path(str(self.store.index) + '-shm')):
                with self.subTest(target=target.name), patch.object(
                        Path, 'lstat', lambda p: info if p == target else lstat(p)):
                    with self.assertRaisesRegex(Unknown, 'Unsafe controller job file'):
                        jobs.poll_status(read)

    def test_linked_and_nonprivate_journals_still_fail_polling(self):
        job = self.record()
        self.store.reserve(job)
        journal = Path(str(self.store.index) + '-journal')
        source = self.root/'other'
        source.touch(mode=0o600)
        with self.store.reader(job['job_id']) as read:
            os.link(source, journal)
            with self.assertRaisesRegex(Unknown, 'Unsafe controller job file'):
                jobs.poll_status(read)
            journal.unlink()
            journal.symlink_to(source)
            with self.assertRaisesRegex(Unknown, 'Unsafe controller job file'):
                jobs.poll_status(read)
            journal.unlink()
            journal.touch()
            journal.chmod(0o644)
            with self.assertRaisesRegex(Unknown, 'Unsafe controller job file'):
                jobs.poll_status(read)

    def test_stdout_activity_does_not_control_poll_rate_or_take_the_writer_lock(self):
        import sys

        job = job_request.make_record('start', ['start', SPEC], {'--detach': True})
        self.store.reserve(job)
        job = self.store.take(job['job_id'], job['owner'])
        stream = """import sqlite3, sys, time
db = sqlite3.connect(sys.argv[1])
db.execute('BEGIN EXCLUSIVE')
for n in range(160):
    if n == 80:
        db.commit()
        db.close()
    print(' ', end='', flush=True)
    time.sleep(.008)
print('{"schema_version":1,"ok":true,"result":{"ready":true}}')
"""
        states = []
        check = jobs.cancellation_requested

        def observe(read, record):
            states.append(check(read, record))
            return states[-1]

        with patch.object(self.store, 'transaction', side_effect=AssertionError('writer lock')), \
                patch.object(jobs, 'cancellation_requested', side_effect=observe) as polls:
            start = time.monotonic()
            code, output = jobs.run(self.store, job, [sys.executable, '-c', stream, self.store.index], detached=True)
            elapsed = time.monotonic() - start
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(output)['result']['ready'])
        self.assertIn(None, states)
        self.assertIs(states[-1], False)
        self.assertLessEqual(polls.call_count, 1 + int(elapsed / jobs.POLL_INTERVAL))
        self.store.finish(job, code, output)

    def test_transfer_timeout_preserves_the_reservation_and_does_not_start_work(self):
        job = job_request.make_record('start', ['start', SPEC], {'--detach': True})
        self.store.reserve(job)
        with patch.object(jobs.time, 'monotonic', side_effect=[0, 31]), self.assertRaises(Unknown):
            jobs.wait_for_worker(self.store, job['job_id'])
        self.assertEqual(self.store.inspect(job['job_id'])['state'], 'starting')
        self.assertFalse(self.store.reserve(job)[1])
        self.assertEqual(self.lines(), [])

    def test_follow_reads_live_then_completed_record_without_a_writer_lock(self):
        job = self.record()
        self.store.reserve(job)
        writer = Store(self.root)
        result = job_store.encoded({'schema_version': 1, 'ok': True, 'result': {'ready': True}})
        with tempfile.TemporaryFile(mode='w+t') as stream, patch.object(jobs.sys, 'stdout', stream), \
                patch.object(self.store, 'transaction', side_effect=AssertionError('writer lock')), \
                patch.object(jobs.time, 'sleep', side_effect=lambda _: writer.finish(job, 0, result)):
            self.assertEqual(jobs.follow(self.store, job['job_id'], True), 0)
            stream.seek(0)
            self.assertTrue(json.load(stream)['result']['ready'])

    def test_failed_rotation_keeps_original_log_and_retries_without_temp_files(self):
        self.enterContext(patch.object(job_store, 'MAX_LINES', 1))
        first = self.record()
        self.store.reserve(first)
        self.store.finish(first, 0)
        for operation in ('fsync', 'replace'):
            with self.subTest(operation=operation):
                job = self.record()
                self.store.reserve(job)
                before = self.store.log.read_bytes()
                names = set(self.store.root.iterdir())
                with patch.object(job_store.os, operation, side_effect=OSError('simulated disk failure')), \
                        self.assertRaises(job_store.LogPending):
                    self.store.finish(job, 1)
                self.assertEqual(self.store.log.read_bytes(), before)
                self.assertEqual(set(self.store.root.iterdir()), names)
                self.assertEqual(self.store.inspect(job['job_id'])['exit_status'], 1)
                self.assertEqual([row['req_id'] for row in self.lines()], [job['job_id']])

    def test_lost_owner_or_lost_log_acknowledgement_never_replays(self):
        job = self.record()
        job['owner'][2] = '0'
        self.store.reserve(job)
        self.assertEqual(self.store.inspect(job['job_id'])['state'], 'unknown')
        self.assertIsNone(self.lines()[0]['exit_status'])
        with self.store.transaction() as db:
            db.execute('UPDATE jobs SET pending=1')
        self.assertFalse(self.store.reserve(job)[1])
        self.assertEqual(len(self.lines()), 1)
        # A torn append has a durable outbox record and can be repaired.
        other = self.record()
        self.store.reserve(other)
        with patch.object(self.store, '_flush', side_effect=OSError('disk full')), self.assertRaises(OSError):
            self.store.finish(other, 1)
        with self.store.log.open('ab') as stream:
            stream.write(b'{"partial"')
        self.store.inspect()
        self.assertEqual([r['exit_status'] for r in self.lines()], [None, 1])

    def test_damaged_record_and_unsafe_directory_block_work(self):
        job = self.record()
        self.store.reserve(job)
        with self.store.transaction() as db:
            db.execute("UPDATE jobs SET record='{}'")
        with self.assertRaises(Unknown):
            self.store.reserve(job)
        with self.assertRaises(Unknown):
            self.store.inspect(job['job_id'])
        other = self.root / 'other'
        other.mkdir()
        (other/'.pulsar').symlink_to(self.root/'.pulsar')
        with self.assertRaises((ValueError, Unknown)):
            Store(other).reserve(self.record())

    def test_missing_index_entry_refuses_to_dispatch_again(self):
        job = self.record()
        self.store.reserve(job)
        self.store.finish(job, 0)
        with self.store.transaction() as db:
            db.execute('DELETE FROM jobs')
        with self.assertRaises(Unknown):
            self.store.reserve(job)

    def test_detached_request_binds_the_exact_bytes_staged(self):
        source = self.root / 'candidate'
        source.write_text('{"a":1}')
        words = ['model', 'prepare', '--yes', '--spec-file', str(source)]
        options = {'--detach': True}
        record = job_request.make_record('model.prepare', words, options)
        with patch.object(job_request, 'document', side_effect=lambda path: b'{}' if path == source else None):
            with self.assertRaises(Unknown):
                jobs.frozen_inputs(words, options, self.root, record)
        saved = jobs.frozen_inputs(words, options, self.root, record)
        source.write_text('{"a":2}')
        self.assertEqual(Path(saved[4]).read_text(), '{"a":1}')
        overlay = self.root/'overlay'
        overlay.write_text('{}')
        with patch.dict(os.environ, PULSAR_OVERLAY_PATH=str(overlay), PULSAR_SPEC_FILE=str(source)):
            original = job_request.binding(['start', SPEC], options)
            source.write_text('{"a":3}')
            changed = job_request.binding(['start', SPEC], options)
            self.assertNotEqual(original, changed)
            overlay.write_text('{"placement":"other"}')
            self.assertNotEqual(changed, job_request.binding(['start', SPEC], options))

    def test_attachments_require_an_unchanged_bounded_regular_file(self):
        from release_spec import immutable_io

        path = self.root/'input'
        path.write_bytes(b'1234')
        self.assertEqual(job_request.document(path, limit=4), b'1234')
        self.assertIsNone(job_request.document(path, limit=3))
        fifo = self.root/'fifo'
        os.mkfifo(fifo)
        self.assertIsNone(job_request.document(fifo))
        with patch.object(immutable_io, 'READ_STABILITY_HOOK', lambda _: path.write_bytes(b'2345')):
            self.assertIsNone(job_request.document(path, limit=4))
        with patch.object(immutable_io, 'READ_STABILITY_HOOK', lambda _: path.write_bytes(b'12345')):
            self.assertIsNone(job_request.document(path, limit=4))

    def test_saved_diagnostics_keep_typed_fields_and_exclude_commands_and_fragments(self):
        marker = 'synthetic-private-argument'
        command = f'pulsar model prepare abc --spec-file {marker}.json --yes'
        for text in (
                f'the model library is busy: {command} (pid 123, started less than a minute ago)',
                f'the prepared model files are busy: pid 123 (sleep 60), left behind by {command}',
                f'error: the model library is busy: flock -x lifecycle.lock -c {marker}',
                f'...{marker} --yes (pid 123, started less than a minute ago)',
                f'private tool --argument {marker}'):
            detail = dict(field='blocker', blocker='start_interrupted', stage='launch', service_id=SPEC,
                          cleanup='unconfirmed', rank=1, message=text, fix=command, note=text,
                          verify_command=command)
            checks = [dict(id='service', outcome='fail', message=text)]
            raw = {"schema_version": 1, "ok": False, "error": dict(
                code='cleanup_incomplete', message=text, details=[detail], checks=checks)}
            stored = jobs.safe_result(json.dumps(raw), 143)
            self.assertNotIn(marker, stored)
            error = json.loads(stored)['error']
            self.assertEqual(error['code'], 'cleanup_incomplete')
            for key in ('field', 'blocker', 'stage', 'service_id', 'cleanup', 'rank'):
                self.assertEqual(error['details'][0][key], detail[key])
            self.assertEqual(error['checks'][0]['outcome'], 'fail')
            # A successful check may carry a diagnostic in an observation.
            report = {"observation": {"blockers": [text], "local_state": "unknown"}}
            self.assertNotIn(marker, jobs.safe_result(json.dumps(report), 0, standalone=True))

    def test_contract_and_command_permissions(self):
        from scripts import integration_contract
        contract = integration_contract.contract()
        self.assertEqual(contract['operations'][-4:], ['job.list', 'job.show', 'job.follow', 'job.cancel'])
        self.assertEqual(set(contract['operation_access']), set(contract['operations']))
        self.assertEqual({op for op, grant in contract['operation_access'].items() if grant == 'change'},
                         {'job.cancel', 'guarded.run', 'guarded.stop', 'guarded.reconcile', 'start', 'stop',
                          'model.acquire', 'model.prepare', 'model.check', 'model.restore', 'image.stage',
                          'evidence.measurement', 'evidence.evaluate'})
        for op in job_request.DETACHABLE | job_request.FULL:
            argv = op.split('.') + ['--yes', '--full']
            job_request.allowed(op, argv, {'--detach': True})
        for op in job_request.CHANGES:
            self.assertEqual(job_request.operation(op.split('.')), op)
            job_request.allowed(op, op.split('.'), {'--request-id': request_id()})
        self.assertFalse(job_request.is_preview('model.prepare', ['model', 'prepare', '--node', '--plan']))
        self.assertFalse(job_request.is_preview('start', ['start', SPEC, '--override-file', '--dry-run']))
        self.assertTrue(job_request.is_preview('start', ['start', SPEC, '--dry-run']))


# The real dispatcher, child supervisor and result wrapper with only the final
# storage, Start and Stop scripts replaced. The SSH harness uses the same copy.
COPY = r'''
set -eu
echo requested >> requests
echo "$HF_TOKEN" >&2
printf first > staged
while [ ! -e release ]; do sleep .05; done
printf second >> staged
printf '{"kind":"fixture-copy","complete":true}\n'
'''
LAUNCH = r'''
set -eu
echo started >> starts
trap 'exit 143' TERM
while [ ! -e release ]; do sleep .05; done
printf '{"state":"running"}\n' > "$PULSAR_LAUNCH_RESULT_FILE"
'''


class JobCLI(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for directory in ('scripts', 'model_library', 'release_spec'):
            shutil.copytree(ROOT/directory, self.root/directory, ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copy2(ROOT/'pulsar', self.root/'pulsar')
        self.env = dict(os.environ, HF_TOKEN='synthetic-private-value', PYTHONDONTWRITEBYTECODE='1')
        self.env.pop('PULSAR_JOB_TEST_ROOT', None)
        self.store = Store(self.root)
        (self.root/'scripts/model-library.sh').write_text(COPY)
        (self.root/'scripts/up.sh').write_text(LAUNCH)
        (self.root/'scripts/down.sh').write_text('echo stopped >> stops\n')
        self.key = request_id()
        self.args = ['model', 'prepare', SPEC, '--yes', '--detach', '--request-id', self.key]
        self.addCleanup((self.root/'release').touch)

    def cli(self, *args, rc=0, env=None, timeout=20):
        proc = subprocess.run(['./pulsar', *args, '--json'], cwd=self.root, env=env or self.env,
                              capture_output=True, text=True, timeout=timeout)
        self.assertEqual(proc.returncode, rc, (proc.stdout, proc.stderr))
        return json.loads(proc.stdout)

    def wait(self, name):
        deadline = time.monotonic()+10
        while not (self.root/name).exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.05)

    def menu_interrupt(self, source, expected):
        import fcntl
        import pty
        import sys
        import termios

        # Only this wrapper and its synthetic command own the test terminal.
        def terminal():
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        script = self.root/'scripts/model-library.sh'
        script.write_text("""#!/usr/bin/env python3
import os, signal, time
from pathlib import Path
received = []
signal.signal(signal.SIGINT, lambda *_: received.append('INT'))
Path('ready').touch()
if os.environ['INT_SOURCE'] == 'child':
    os.kill(os.getppid(), signal.SIGINT)
else:
    deadline = time.monotonic() + 5
    while not received and time.monotonic() < deadline:
        time.sleep(.01)
# Remain alive for multiple polls to catch any duplicated or reflected signal.
time.sleep(.2)
print(len(received))
raise SystemExit(130 if received else 0)
""")
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        with tempfile.TemporaryFile() as notice:
            cmd = [sys.executable, 'scripts/controller_jobs.py', '_menu-wait', str(notice.fileno()),
                   'model', 'check', SPEC, '--json']
            process = subprocess.Popen(cmd, cwd=self.root, env=dict(self.env, INT_SOURCE=source),
                                       stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                       pass_fds=(notice.fileno(),), preexec_fn=terminal)
            self.addCleanup(process.wait)
            self.addCleanup(process.kill)
            self.wait('ready')
            if source == 'direct':
                process.send_signal(signal.SIGINT)
            elif source == 'terminal':
                os.write(master, b'\x03')
            out, err = process.communicate(timeout=10)
            self.assertEqual(process.returncode, expected, err)
            self.assertEqual(out.strip(), '1' if expected else '0')
            notice.seek(0)
            self.assertEqual(notice.read(), b'!')
        self.assertEqual(json.loads(self.store.log.read_text())['exit_status'], expected)

    def test_menu_child_interrupt_is_not_reflected_to_the_sender(self):
        self.menu_interrupt('child', 0)

    def test_menu_terminal_ctrl_c_interrupts_the_child_once(self):
        self.menu_interrupt('terminal', 130)

    def test_menu_direct_interrupt_reaches_the_running_child(self):
        self.menu_interrupt('direct', 130)

    def gated_submission(self):
        """Hold only the original between request reservation and worker launch."""
        import sys

        driver = """from pathlib import Path
import sys, time
from scripts import controller_jobs as jobs
reserve = jobs.Store.reserve
def gated(self, *args, **kwargs):
    record, new = reserve(self, *args, **kwargs)
    Path('original' if new else 'duplicate').touch()
    while new and not Path('handoff').exists():
        time.sleep(.01)
    return record, new
jobs.Store.reserve = gated
raise SystemExit(jobs.main(sys.argv[1:]))
"""
        process = subprocess.Popen([sys.executable, '-B', '-c', driver, *self.args, '--json'],
                                   cwd=self.root, env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(process.communicate)
        self.addCleanup(process.kill)
        return process

    def wait_for_duplicate(self, *, cancel=False):
        original = self.gated_submission()
        self.wait('original')
        if cancel:
            self.assertTrue(self.cli('job', 'cancel', self.key)['result']['cancellation_requested'])
        duplicate = self.gated_submission()
        self.wait('duplicate')
        self.assertEqual(self.store.inspect(self.key)['state'], 'cancelling' if cancel else 'starting')
        with self.assertRaises(subprocess.TimeoutExpired):
            duplicate.wait(timeout=.25)
        return original, duplicate

    def test_duplicate_waits_for_the_worker_to_freeze_the_input(self):
        source = self.root/'candidate.json'
        source.write_text('{"fixture":true}')
        self.args += ['--spec-file', str(source)]
        (self.root/'scripts/model-library.sh').write_text(COPY.replace('printf second', '''
while [ "$1" != --spec-file ]; do shift; done
cat "$2" > observed
printf second'''))
        original, duplicate = self.wait_for_duplicate()
        (self.root/'handoff').touch()
        try:
            out, err = duplicate.communicate(timeout=10)
            source.unlink()
            self.assertEqual(duplicate.returncode, 0, err)
            self.assertEqual(json.loads(out)['result']['job_id'], self.key)
            self.assertNotIn('worker_owned', out)
            _, err = original.communicate(timeout=10)
            self.assertEqual(original.returncode, 0, err)
        finally:
            (self.root/'release').touch()
        self.assertTrue(self.cli('job', 'follow', self.key)['result']['complete'])
        self.assertEqual(json.loads((self.root/'observed').read_text()), {'fixture': True})
        self.assertEqual((self.root/'requests').read_text(), 'requested\n')

    def test_only_the_original_submitter_stays_attached_to_a_bound_trial(self):
        (self.root/'scripts/guarded-serving.sh').write_text(COPY)
        self.args = ['guarded', 'run', '--yes', '--detach', '--bind-client', '--request-id', self.key]
        original, duplicate = self.wait_for_duplicate()
        (self.root/'handoff').touch()
        try:
            out, err = duplicate.communicate(timeout=10)
            self.assertEqual(duplicate.returncode, 0, err)
            self.assertEqual(json.loads(out)['result']['job_id'], self.key)
            self.wait('staged')
            self.assertIsNone(original.poll())
        finally:
            (self.root/'release').touch()
        result, err = original.communicate(timeout=10)
        self.assertEqual(original.returncode, 0, err)
        self.assertTrue(json.loads(result)['result']['complete'])
        self.assertEqual((self.root/'requests').read_text(), 'requested\n')

    def test_cancellation_before_transfer_does_not_release_a_duplicate(self):
        original, duplicate = self.wait_for_duplicate(cancel=True)
        (self.root/'handoff').touch()
        for process in (original, duplicate):
            out, err = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, err)
            self.assertEqual(json.loads(out)['result']['job_id'], self.key)
        self.assertEqual(self.cli('job', 'follow', self.key, rc=143)['error']['code'], 'cancelled')
        self.assertFalse((self.root/'requests').exists())

    def test_submitter_loss_before_handoff_keeps_the_unknown_reservation(self):
        original, duplicate = self.wait_for_duplicate()
        original.kill()
        original.communicate(timeout=5)
        out, err = duplicate.communicate(timeout=10)
        self.assertEqual(duplicate.returncode, 3, err)
        self.assertEqual(json.loads(out)['error']['code'], 'check_incomplete')
        self.assertEqual(self.store.inspect(self.key)['state'], 'unknown')
        self.cli(*self.args, rc=3)
        self.assertFalse((self.root/'requests').exists())

    def test_concurrent_submissions_attach_to_one_copy_and_one_receipt(self):
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: self.cli(*self.args), range(4)))
        self.assertEqual({r['result']['job_id'] for r in results}, {self.key})
        self.wait('staged')
        self.assertEqual((self.root/'staged').read_text(), 'first')
        self.assertEqual(self.cli('job', 'show', self.key)['result']['state'], 'running')
        self.assertEqual(self.cli(*self.args, '--adopt-unrecorded', rc=2)['error']['code'], 'usage_error')
        self.cli(*self.args, env=dict(self.env, PULSAR_MODEL_LIBRARY_DIR=str(self.root/'other')), rc=2)
        (self.root/'release').touch()
        self.assertTrue(self.cli('job', 'follow', self.key)['result']['complete'])
        self.assertEqual(self.cli(*self.args)['result']['state'], 'succeeded')
        self.assertEqual((self.root/'requests').read_text(), 'requested\n')
        self.assertEqual((self.root/'staged').read_text(), 'firstsecond')
        row = json.loads(self.store.log.read_text())
        self.assertEqual(set(row), {'time', 'op', 'spec', 'nodes', 'req_id', 'client_host', 'exit_status'})
        self.assertEqual((row['op'], row['spec'], row['req_id'], row['exit_status']),
                         ('model.prepare', SPEC, self.key, 0))
        for path in self.store.root.iterdir():
            self.assertNotIn(self.env['HF_TOKEN'].encode(), path.read_bytes())
            self.assertNotIn(b'--yes', path.read_bytes())

    def test_cancel_does_not_stop_an_ordinary_service(self):
        args = ['start', SPEC, '--detach', '--request-id', self.key]
        self.cli(*args)
        self.cli(*args)
        self.wait('starts')
        self.assertEqual((self.root/'starts').read_text(), 'started\n')
        follower = subprocess.Popen(['./pulsar', 'job', 'follow', self.key, '--json'], cwd=self.root,
                                    env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(.5)
        follower.send_signal(signal.SIGINT)
        out, err = follower.communicate(timeout=5)
        self.assertEqual(follower.returncode, 130, (out, err))
        self.assertEqual(self.cli('job', 'show', self.key)['result']['state'], 'running')
        cancel = ['job', 'cancel', self.key, '--request-id', request_id()]
        receipt = self.cli(*cancel)
        self.assertTrue(receipt['result']['cancellation_requested'])
        self.assertEqual(self.cli(*cancel), receipt)
        result = self.cli('job', 'follow', self.key, rc=143)
        self.assertEqual(result['error']['code'], 'cancelled')
        self.assertFalse((self.root/'stops').exists())
        self.assertEqual(self.cli(*args)['result']['state'], 'cancelled')

    def test_detached_job_and_follower_survive_store_contention(self):
        self.cli(*self.args)
        self.wait('staged')
        active = self.store.inspect(self.key)
        follower = subprocess.Popen(['./pulsar', 'job', 'follow', self.key, '--json'], cwd=self.root,
                                    env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(follower.communicate)
        self.addCleanup(follower.kill)
        try:
            with self.store.transaction() as db:
                db.commit()
                db.execute('BEGIN EXCLUSIVE')
                # Exceed the previous five-second write-lock timeout.
                time.sleep(5.6)
                self.assertTrue(job_store.alive(active['owner']))
                self.assertIsNone(follower.poll())
        finally:
            (self.root/'release').touch()
        stdout, stderr = follower.communicate(timeout=15)
        self.assertEqual(follower.returncode, 0, stderr)
        self.assertTrue(json.loads(stdout)['result']['complete'])
        self.assertEqual(self.store.inspect(self.key)['state'], 'succeeded')

    def test_cancel_refusals_retain_only_the_fixed_explanations_on_replay(self):
        record = job_request.make_record('start', ['start', SPEC], {})
        self.store.reserve(record)
        for target, status, hint in ((record['job_id'], 2, 'interrupt a foreground command in its terminal'),
                                     (request_id(), 3, 'No confirmed record for this request')):
            args = ['job', 'cancel', target, '--request-id', request_id()]
            result = self.cli(*args, rc=status)
            self.assertIn(hint, result['error']['message'])
            self.assertEqual(self.cli(*args, rc=status), result)
        with patch.object(self.store, 'inspect', side_effect=Unknown('arbitrary private text')):
            code, output = jobs.cancellation(self.store, ['job', 'cancel', self.key])
        self.assertEqual(code, 3)
        self.assertNotIn('arbitrary private text', output)

    def test_foreground_replay_and_global_json_option(self):
        (self.root/'release').touch()
        args = ['model', '--json', 'prepare', SPEC, '--yes', '--request-id', self.key]
        first = self.cli(*args)
        self.assertTrue(first['result']['complete'])
        self.assertEqual(first, self.cli(*args))
        self.assertEqual((self.root/'requests').read_text(), 'requested\n')
        self.assertEqual(self.cli('job', 'list')['result']['jobs'][0]['op'], 'model.prepare')

    def test_invalid_detach_and_consent_are_rejected_before_action(self):
        for args in (['model','prepare',SPEC], ['model','prepare',SPEC,'--plan'], ['stop',SPEC],
                     ['start',SPEC,'--dry-run'], ['start',SPEC,'--bind-client'],
                     ['model','prepare',SPEC,'--node','--yes'], ['observe',SPEC]):
            with self.subTest(args=args):
                self.assertEqual(self.cli(*args, '--detach', rc=2)['error']['code'], 'usage_error')
        self.assertFalse(self.store.root.exists())
        self.assertFalse((self.root/'requests').exists())
        self.assertFalse((self.root/'stops').exists())

    def test_existing_group_writable_controller_directory_is_refused_without_permission_changes(self):
        parent = self.store.root.parent
        previous = os.umask(0o002)
        try:
            parent.mkdir()
        finally:
            os.umask(previous)
        (parent/'prior-record').write_text('keep')
        self.assertEqual(parent.stat().st_mode & 0o777, 0o775)
        result = self.cli(*self.args, rc=3)
        self.assertEqual(result['error']['code'], 'check_incomplete')
        self.assertIn('Group or other users can write to .pulsar', result['error']['message'])
        self.assertIn('that directory only', result['error']['message'])
        self.assertFalse((self.root/'requests').exists())
        self.assertFalse(self.store.root.exists())
        self.assertEqual(parent.stat().st_mode & 0o777, 0o775)
        self.assertEqual((parent/'prior-record').read_text(), 'keep')

    def test_emergency_stop_has_no_wait_for_an_unavailable_index(self):
        self.store.reserve(job_request.make_record('start', ['start', SPEC], {}))
        with self.store.transaction():
            result = subprocess.run(['./pulsar', 'stop', SPEC], cwd=self.root, env=self.env,
                                    capture_output=True, text=True, timeout=3)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('without a request record', result.stderr)
        self.store.index.chmod(0o644)
        self.cli('stop', SPEC, '--request-id', self.key, rc=3)
        self.cli(*self.args, rc=3)
        self.assertEqual((self.root/'stops').read_text(), 'stopped\n')
        self.assertFalse((self.root/'requests').exists())

    def test_guarded_job_cannot_stage_a_path_rejected_by_the_spec_reader(self):
        from release_spec import serving

        original = self.root/'original'
        original.mkdir()
        doc = original/'spec.json'
        doc.write_text('{}')
        link = self.root/'alias'
        link.symlink_to(original, target_is_directory=True)
        leaf = self.root/'linked.json'
        leaf.symlink_to(doc)
        for path in (link/'spec.json', original/'..'/'original'/'spec.json', leaf):
            with self.subTest(path=path):
                with self.assertRaises(serving.InputFileError):
                    serving.load_bytes(path)
                result = self.cli('guarded', 'run', '--spec-file', str(path), '--spec-id', SPEC,
                                  '--output-dir', 'run', '--yes', '--detach', rc=2)
                self.assertEqual(result['error']['code'], 'usage_error')
        self.assertFalse((self.root/'run').exists())
        self.assertFalse(self.store.root.exists())

    def test_models_check_replays_its_document_and_follow_wraps_it(self):
        script = self.root/'scripts/model-storage.sh'
        report = {'spec_id': SPEC, 'observation': {'local_state': 'ready'}}
        script.write_text('#!/bin/sh\necho called >> requests\necho ' + "'" + json.dumps(report) + "'\n")
        script.chmod(0o700)
        args = ['models', 'check', SPEC, '--request-id', self.key]
        self.assertEqual(self.cli(*args), report)
        self.assertEqual(self.cli(*args), report)
        self.assertEqual(self.cli('job', 'follow', self.key),
                         {'schema_version': 1, 'ok': True, 'result': report})
        self.assertEqual((self.root/'requests').read_text(), 'called\n')

    def test_foreground_json_larger_than_the_retention_limit_is_complete_once(self):
        size = job_store.MAX_OUTPUT + 1
        (self.root/'scripts/model-library.sh').write_text(
            f"echo called >> requests\npython3 -c 'import json;print(json.dumps(dict(bytes=\"x\"*{size})))'\n")
        args = ['model', 'prepare', SPEC, '--yes', '--request-id', self.key]
        self.assertEqual(len(self.cli(*args)['result']['bytes']), size)
        self.assertEqual(self.cli(*args, rc=3)['error']['code'], 'check_incomplete')
        self.assertEqual(self.cli('job', 'follow', self.key, rc=3)['error']['code'], 'check_incomplete')
        self.assertEqual((self.root/'requests').read_text(), 'called\n')

    def test_pending_log_preserves_keyed_output_and_refuses_a_new_change(self):
        (self.root/'scripts/model-library.sh').write_text(
            "echo called >> requests\nchmod 644 .pulsar/controller-jobs/changes.jsonl\n"
            "echo '{\"kind\":\"fixture-completion\"}'\n")
        args = ['model', 'prepare', SPEC, '--yes', '--request-id', self.key]
        first = subprocess.run(['./pulsar', *args, '--json'], cwd=self.root, env=self.env,
                               text=True, capture_output=True, timeout=10)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn('change log entry is pending', ' '.join(first.stderr.split()))
        original = json.loads(first.stdout)
        self.assertEqual(original['result']['kind'], 'fixture-completion')
        self.assertEqual(self.cli(*args), original)
        self.assertEqual(self.cli('job', 'follow', self.key), original)
        self.assertEqual(self.cli(*args[:-1], request_id(), rc=3)['error']['code'], 'check_incomplete')
        self.assertEqual((self.root/'requests').read_text(), 'called\n')
        self.assertEqual(self.store.log.read_bytes(), b'')
        self.store.log.chmod(0o600)
        self.assertEqual(self.cli(*args), original)
        self.assertEqual(self.cli('job', 'follow', self.key), original)
        self.assertEqual(json.loads(self.store.log.read_text())['req_id'], self.key)

    def test_unkeyed_machine_stops_do_not_require_a_temporary_spool(self):
        from contextlib import ExitStack
        import errno
        import sys

        marker = self.root/'stop-calls'
        # More than a pipe buffer exercises draining before the child exits.
        child = """import json,sys
with open(sys.argv[1], 'a') as stream:
    print(sys.argv[2], file=stream)
print(json.dumps(dict(schema_version=1, ok=True, result=dict(receipt='x'*131072))))
"""
        expected = []
        for command in (['stop', SPEC], ['guarded', 'stop', '--output-dir', 'run', '--run-id', SPEC]):
            for scenario in ('normal', 'temp-full', 'temp-and-index-full'):
                with self.subTest(command=command[0], scenario=scenario), ExitStack() as stack:
                    output = stack.enter_context(tempfile.TemporaryFile(mode='w+t'))
                    stack.enter_context(patch.object(jobs.sys, 'stdout', output))
                    stack.enter_context(patch.object(jobs, 'controller_store', return_value=self.store))
                    stack.enter_context(patch.object(jobs, 'command',
                        return_value=[sys.executable, '-c', child, str(marker), command[0]]))
                    full = OSError(errno.ENOSPC, 'synthetic storage full')
                    if scenario != 'normal':
                        stack.enter_context(patch.object(jobs.tempfile, 'TemporaryFile', side_effect=full))
                    if scenario == 'temp-and-index-full':
                        stack.enter_context(patch.object(self.store, '_terminal', side_effect=full))
                    code = jobs.main([*command, '--json'])
                    expected.append(command[0])
                    self.assertEqual(marker.read_text().splitlines(), expected)
                    output.seek(0)
                    reply = json.load(output)  # Exactly one document.
                    if scenario == 'temp-and-index-full':
                        self.assertEqual(code, 3)
                        self.assertEqual(reply['error']['code'], 'check_incomplete')
                        self.assertNotIn('result', reply)
                    else:
                        self.assertEqual(code, 0)
                        self.assertEqual(reply['result']['receipt'], 'x'*131072)

    def test_failed_terminal_commit_replaces_unkeyed_result_with_one_error(self):
        (self.root/'scripts/model-library.sh').write_text(
            "chmod 644 .pulsar/controller-jobs/requests.sqlite\necho '{\"completed\":true}'\n")
        result = self.cli('model', 'prepare', SPEC, '--yes', rc=3)
        self.assertEqual(result['error']['code'], 'check_incomplete')
        self.assertNotIn('result', result)

    def test_pending_log_preserves_unkeyed_failure_and_single_json_envelope(self):
        (self.root/'scripts/model-library.sh').write_text(
            "chmod 644 .pulsar/controller-jobs/changes.jsonl\necho 'synthetic failure' >&2\nexit 1\n")
        result = subprocess.run(['./pulsar', 'model', 'prepare', SPEC, '--yes', '--json'],
                                cwd=self.root, env=self.env, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)['error']['code'], 'prerequisite_failed')
        self.assertIn('change log entry is pending', ' '.join(result.stderr.split()))
        self.store.log.chmod(0o600)
        self.assertEqual(self.store.inspect()[0]['exit_status'], 1)
        self.assertEqual(json.loads(self.store.log.read_text())['exit_status'], 1)

    def test_guarded_stop_is_available_without_an_index(self):
        self.store.root.mkdir(parents=True, mode=0o700)
        self.store.index.write_bytes(b'invalid')
        self.store.index.chmod(0o600)
        # Approval for the exact trial is still required by the real controller.
        shutil.copytree(ROOT/'serving_guard', self.root/'serving_guard')
        process = subprocess.run(['./pulsar', 'guarded', 'stop', '--json'], cwd=self.root,
                                 env=self.env, capture_output=True, text=True, timeout=5)
        self.assertEqual(process.returncode, 2, process.stderr)
        self.assertIn('without a request record', process.stderr)
        self.assertEqual(json.loads(process.stdout)['error']['code'], 'usage_error')

    def test_unavailable_target_details_preserve_the_reviewed_stop_result(self):
        import io
        from contextlib import redirect_stderr
        from unittest.mock import Mock
        for damaged in (False, True):
            with self.subTest(damaged=damaged):
                def stop(store, job, cmd, *, notice_fd=None, pass_fds=()):
                    if damaged:
                        os.write(pass_fds[0], b'incomplete')
                    else:
                        self.assertFalse(pass_fds)
                    return 0, None

                store = Mock()
                error = io.StringIO()
                pipe = os.pipe2 if damaged else Mock(side_effect=OSError('no pipe'))
                with patch.object(jobs, 'run', side_effect=stop) as call, \
                        patch.object(os, 'pipe2', pipe), redirect_stderr(error):
                    code = jobs.reviewed_stop(store, {}, ['stop-reviewed.sh', 'reviewed-apply', SPEC], None)
                self.assertEqual(code, 0)
                call.assert_called_once()
                store.finish.assert_called_once_with({}, 0, targets=None)
                self.assertIn('target details are unavailable', ' '.join(error.getvalue().split()))

    def test_job_options_before_subcommands_and_attached_request_ids(self):
        # Only the final operations are doubles. Exercise the real dispatcher,
        # request binding and child command, including alternate ID spellings.
        for tool in ('guarded-serving.sh', 'sync-image.sh'):
            (self.root/'scripts'/tool).write_text(
                'echo called >> requests\nprintf \'{"executed":true}\\n\'\n')
        for family, action, extra in [('guarded', 'run', []), ('image', 'stage', [SPEC])]:
            key = request_id()
            with self.subTest(family=family):
                refused = self.cli(family, '--detach', action, *extra, rc=2)
                self.assertIn('--yes', refused['error']['message'])
                receipt = self.cli(family, '--request-id='+key, '--detach', action, *extra, '--yes')
                self.assertEqual(receipt['result']['job_id'], key)
                self.assertTrue(self.cli('job', 'follow', key)['result']['executed'])
                replay = self.cli(family, action, *extra, '--yes', '--detach', '--request-id', key)
                self.assertEqual(replay['result']['job_id'], key)
        self.assertEqual((self.root/'requests').read_text(), 'called\ncalled\n')
        shutil.copytree(ROOT/'serving_guard', self.root/'serving_guard')
        # A malformed stop reaches the normal approval checks under its ID.
        self.cli('guarded', '--request-id', self.key, 'stop', rc=2)
        self.assertEqual(self.store.inspect(self.key)['op'], 'guarded.stop')

    def test_request_id_cannot_be_hidden_in_a_value_or_supplied_twice(self):
        for args in (['--request-id='+self.key, '--request-id', self.key],
                     ['--request-id', self.key, '--request-id='+self.key],
                     ['--node', '--request-id='+self.key], ['--request-id=']):
            self.assertEqual(self.cli('model', 'prepare', SPEC, '--yes', *args, rc=2)['error']['code'],
                             'usage_error')
        self.assertFalse((self.root/'requests').exists())
        self.assertFalse(self.store.root.exists())

    def test_leading_job_options_expand_only_a_human_spec(self):
        (self.root/'releases').mkdir()
        (self.root/'releases'/(SPEC+'.json')).write_text('{}')
        # The machine child receives a result path. The human child does not.
        (self.root/'scripts/up.sh').write_text(r'''set -eu
printf '%s\n' "$1" >> starts
if [ -n "${PULSAR_LAUNCH_RESULT_FILE:-}" ]; then
    printf '{"state":"running"}\n' > "$PULSAR_LAUNCH_RESULT_FILE"
fi
''')
        for options in (['--detach'], ['--request-id', request_id()], ['--request-id='+request_id()]):
            with self.subTest(option=options[0].split('=')[0]):
                result = subprocess.run(['./pulsar', 'start', *options, SPEC[:12]], cwd=self.root,
                                        env=self.env, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('Using spec '+SPEC, result.stderr)
                job = self.store.inspect()[0]
                self.assertEqual(job['spec'], SPEC)
                if job['detached']:
                    self.cli('job', 'follow', job['job_id'])
        self.assertEqual(self.cli('start', '--detach', SPEC[:12], rc=2)['error']['code'], 'usage_error')
        self.assertEqual((self.root/'starts').read_text().splitlines(), [SPEC]*3)

    def test_the_hidden_preview_token_and_an_invalid_id_cannot_change_consent(self):
        for args in (['--request-id', 'x'*32], ['--request-id', self.key, '--request-id', request_id()],
                     ['--request-id', self.key, '--node', '--detach']):
            self.cli('model', '--json', 'prepare', SPEC, '--yes', *args, rc=2)
        self.assertFalse((self.root/'requests').exists())
        self.assertFalse(self.store.root.exists())

    def test_image_draft_help_and_ordinary_preview_do_not_open_the_store(self):
        (self.root/'scripts/up.sh').write_text('exit 0')
        result = subprocess.run(['./pulsar', 'start', SPEC, '--dry-run'], cwd=self.root, env=self.env)
        self.assertEqual(result.returncode, 0)
        result = subprocess.run(['./pulsar', 'image', 'stage', '--flare-plan', '--help'], cwd=self.root,
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.store.root.exists())

    def test_a_malformed_or_oversized_result_cannot_be_reported_as_success(self):
        self.assertIsNone(jobs.safe_result(b'{"ok":true}', 0))
        self.assertIsNone(jobs.safe_result(b'X'*(job_store.MAX_OUTPUT+1), 0))
        result = {"ok": True, "schema_version": 1, "result": {
            "notes": "diagnostic " + self.env["HF_TOKEN"], "api_key": "synthetic-key", "argv": ["raw"]}}
        with patch.dict(os.environ, HF_TOKEN=self.env["HF_TOKEN"]):
            safe = jobs.safe_result(json.dumps(result).encode(), 0)
        self.assertNotIn(self.env["HF_TOKEN"], safe)
        self.assertNotIn("synthetic-key", safe)
        self.assertNotIn("raw", safe)


class DetachedStorage(unittest.TestCase):
    def test_real_storage_scripts_with_synthetic_source_and_nodes(self):
        from tests.support.model_library_fixture import Fixture
        fixture = Fixture(Path(self.enterContext(tempfile.TemporaryDirectory())))
        shutil.copy2(ROOT / 'pulsar', fixture.repo)

        def submit(*args):
            result = subprocess.run(['./pulsar', *map(str, args), '--detach', '--json'], cwd=fixture.repo,
                                    env=fixture.env, text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
            key = json.loads(result.stdout)['result']['job_id']
            done = subprocess.run(['./pulsar', 'job', 'follow', key, '--json'], cwd=fixture.repo,
                                  env=fixture.env, text=True, capture_output=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stdout+done.stderr)
            return json.loads(done.stdout)['result']

        result = submit('model', 'acquire', '--model-id', fixture.cfg['model_id'], '--revision',
                        fixture.cfg['revision'], '--node', 'node-0', '--manifest-out', fixture.manifest_path, '--yes')
        self.assertTrue(fixture.manifest_path.exists())
        self.assertEqual(result['home']['node_id'], 'node-0')
        fixture.candidate(1)
        spec = [fixture.spec['spec_id'], '--spec-file', fixture.spec_path]
        submit('model', 'prepare', *spec, '--node', 'node-0', '--yes')
        submit('model', 'info', *spec, '--full')
        submit('model', 'archive', 'create', *spec, '--yes')
        observed = submit('model', 'archive', 'verify', *spec)
        self.assertEqual(observed['kind'], 'pulsar-archive-observation')
        lines = [json.loads(line) for line in Store(fixture.repo).log.read_text().splitlines()]
        self.assertEqual([r['op'] for r in lines], ['model.acquire', 'model.prepare', 'model.archive.create'])
        self.assertEqual(lines[1]['nodes'], ['node-0'])


class DetachedInputs(unittest.TestCase):
    names = ('PULSAR_SPEC_FILE', 'PULSAR_OVERRIDE_FILE', 'PULSAR_OVERLAY_PATH')

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.caller = self.root/'caller'
        self.caller.mkdir()
        self.env = dict(PATH=os.environ['PATH'], HOME=str(self.root), PYTHONDONTWRITEBYTECODE='1')
        self.enterContext(patch.dict(os.environ, self.env, clear=True))
        self.enterContext(patch.object(job_request, 'ROOT', self.root))
        self.options = {'--detach': True}

    def checkout(self):
        for directory in ('scripts', 'model_library', 'release_spec', 'platforms'):
            shutil.copytree(ROOT/directory, self.root/directory, ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copy2(ROOT/'pulsar', self.root)
        (self.root/'cluster').mkdir()
        (self.root/'cluster/cluster-env.sh').write_text(':\n')

    def cli(self, *words, rc=0):
        result = subprocess.run([self.root/'pulsar', *words, '--json'], cwd=self.caller,
                                env=self.env, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, rc, (result.stdout, result.stderr))
        return json.loads(result.stdout)

    def test_physical_worker_directory_with_a_symlinked_temp_ancestor(self):
        self.checkout()
        (self.root/'physical'/'tmp').mkdir(parents=True)
        (self.root/'alias').symlink_to(self.root/'physical', target_is_directory=True)
        self.env.update(TMPDIR=str(self.root/'alias'/'tmp'), PULSAR_SPEC_FILE='unused')
        (self.caller/'input.json').write_bytes(b'{"selected":true}\n')
        (self.root/'scripts/guarded-serving.sh').write_text(r'''
set -eu
python3 - "$2" <<'PY'
import json, sys, tempfile
from pathlib import Path
from release_spec.serving import load_bytes
with tempfile.TemporaryDirectory() as work:
    copy = Path(work)/'copy'
    copy.write_bytes(load_bytes(sys.argv[1]))
    print(json.dumps({'correct': load_bytes(copy) == b'{"selected":true}\n'}))
PY
''')
        receipt = self.cli('guarded', 'run', '--spec-file', 'input.json', '--spec-id', SPEC,
                           '--output-dir', 'run', '--yes', '--detach')
        self.assertTrue(self.cli('job', 'follow', receipt['result']['job_id'])['result']['correct'])

    def test_worker_keeps_relative_environment_inputs_after_acceptance_and_site_reload(self):
        self.checkout()
        for name in self.names:
            self.env[name] = name + '.json'
            (self.root/self.env[name]).write_bytes((name + '\n').encode())
            (self.caller/self.env[name]).write_text('caller copy')
        (self.root/'.env').write_text(''.join(f'{name}={self.env[name]}\n' for name in self.names))
        (self.root/'scripts/model-library.sh').write_text(r'''
set -euo pipefail
while [[ ! -e release && $SECONDS -lt 10 ]]; do sleep .05; done
. scripts/lib.sh
python3 - <<'PY'
import json, os
from pathlib import Path
from release_spec.serving import load_bytes
names = ('PULSAR_SPEC_FILE', 'PULSAR_OVERRIDE_FILE', 'PULSAR_OVERLAY_PATH')
paths = [Path(os.environ[name]) for name in names]
correct = all(load_bytes(path) == (name + '\n').encode() for name, path in zip(names, paths))
print(json.dumps({'correct': correct, 'only_inputs': set(paths) == set(paths[0].parent.iterdir())}))
PY
''')
        self.addCleanup((self.root/'release').touch)
        key = request_id()
        args = ['model', 'prepare', SPEC, '--yes', '--detach', '--request-id', key]
        self.assertEqual(self.cli(*args)['result']['job_id'], key)
        (self.root/self.env[self.names[0]]).rename(self.root/'moved')
        for name in self.names[1:]:
            (self.root/self.env[name]).write_text('changed after acceptance')
        (self.root/'release').touch()
        result = self.cli('job', 'follow', key)['result']
        self.assertEqual(result, {'correct': True, 'only_inputs': True})
        (self.root/'moved').rename(self.root/self.env[self.names[0]])
        self.assertEqual(self.cli(*args, rc=2)['error']['code'], 'usage_error')
        for path in Store(self.root).root.iterdir():
            data = path.read_bytes()
            for name in self.names:
                self.assertNotIn(self.env[name].encode(), data)

    def test_conflicting_site_assignment_cannot_redirect_a_staged_input(self):
        self.checkout()
        self.env['PULSAR_OVERLAY_PATH'] = 'chosen.json'
        (self.root/'chosen.json').write_text('{}')
        (self.root/'.env').write_text('PULSAR_OVERLAY_PATH=alternate.json\n')
        (self.root/'scripts/model-library.sh').write_text(
            'set -eu\n. scripts/lib.sh\ntouch dispatched\necho "{}"\n')
        receipt = self.cli('model', 'prepare', SPEC, '--yes', '--detach')
        result = self.cli('job', 'follow', receipt['result']['job_id'], rc=1)
        self.assertEqual(result['error']['code'], 'prerequisite_failed')
        self.assertNotIn('alternate.json', json.dumps(result))
        self.assertFalse((self.root/'dispatched').exists())

    def test_site_fallback_preserves_a_nested_command_override_or_its_absence(self):
        self.checkout()
        (self.root/'.env').write_text('PULSAR_OVERLAY_PATH=${PULSAR_OVERLAY_PATH:-site.json}\n')
        args = ['model', 'prepare', SPEC, '--yes']
        record = job_request.make_record('model.prepare', args, self.options)
        jobs.frozen_inputs(args, self.options, self.caller, record, environment=self.env)
        self.env.update(_PULSAR_JOB_SOURCE_PULSAR_OVERRIDE_FILE='source.json',
                        _PULSAR_JOB_STAGED_PULSAR_OVERRIDE_FILE='staged.json')
        command = ['bash', '--norc', '-euc', '. scripts/lib.sh; echo "$PULSAR_OVERLAY_PATH/${PULSAR_OVERRIDE_FILE:-}"']
        for override in ('replacement.json', ''):
            with self.subTest(override=override):
                if override:
                    self.env['PULSAR_OVERRIDE_FILE'] = override
                else:
                    self.env.pop('PULSAR_OVERRIDE_FILE', None)
                result = subprocess.run(command, cwd=self.root, env=self.env, text=True, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), 'site.json/' + override)
        (self.root/'.env').write_text('PULSAR_OVERRIDE_FILE=source.json\n')
        result = subprocess.run(command, cwd=self.root, env=self.env, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 1)
        self.assertIn('conflicts with a detached input', result.stderr)
        self.assertNotIn('source.json', result.stderr)

    def test_nested_launcher_keeps_flags_already_selected_by_start(self):
        self.checkout()
        path = self.root/'source.json'
        path.write_text('{}')
        args = ['start', SPEC, '--spec-file', str(path), '--override-file', str(path)]
        for site_value in (path, self.root/'other.json'):
            with self.subTest(site_value=site_value):
                (self.root/'.env').write_text(''.join(f'{name}="{site_value}"\n' for name in self.names[:2]))
                record = job_request.make_record('start', args, self.options)
                env = self.env.copy()
                saved = jobs.frozen_inputs(args, self.options, self.caller, record, environment=env)
                # up.sh exports these options before it calls a launcher that reloads lib.sh.
                env.update(PULSAR_SPEC_FILE=saved[3], PULSAR_OVERRIDE_FILE=saved[5])
                result = subprocess.run(
                    ['bash', '--norc', '-euc', '. scripts/lib.sh; echo "$PULSAR_SPEC_FILE $PULSAR_OVERRIDE_FILE"'],
                    cwd=self.root, env=env, text=True, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), f'{saved[3]} {saved[5]}')

    def test_missing_overlay_stays_absent_and_unsafe_paths_fail_before_reservation(self):
        from scripts.release_consumer import default_overlay, load_overlay
        args = ['model', 'prepare', SPEC, '--yes']
        for overlay in ('', 'optional.json'):
            with self.subTest(overlay=overlay), patch.dict(os.environ, PULSAR_OVERLAY_PATH=overlay):
                folder = self.root/('stage-' + overlay)
                folder.mkdir()
                record = job_request.make_record('model.prepare', args, self.options)
                environment = {}
                jobs.frozen_inputs(args, self.options, folder, record, environment=environment)
                (self.root/(overlay or '.pulsar-overlay.json')).write_text('invalid')
                self.assertEqual(load_overlay(environment['PULSAR_OVERLAY_PATH']), default_overlay())
        (self.root/'linked').symlink_to(self.root/'missing')
        (self.root/'alias').symlink_to(self.caller)
        for name in self.names:
            invalid = ['linked', 'alias/missing', 'caller/../missing', 'caller']
            if name != 'PULSAR_OVERLAY_PATH':
                invalid.append('missing')
            for value in invalid:
                with self.subTest(name=name, value=value), patch.dict(os.environ, {name: value}):
                    with self.assertRaises(UsageError):
                        job_request.make_record('model.prepare', args, self.options)

    def test_changed_inputs_never_update_the_worker_environment_and_flags_take_priority(self):
        args = ['start', SPEC]
        for name in self.names:
            with self.subTest(name=name), patch.dict(os.environ, {name: 'input'}):
                path = self.root/'input'
                path.write_text('submitted')
                record = job_request.make_record('start', args, self.options)
                path.write_text('changed before acceptance')
                environment = {}
                with self.assertRaises(Unknown):
                    jobs.frozen_inputs(args, self.options, self.caller, record, environment=environment)
                self.assertEqual(environment, {})
        with patch.dict(os.environ, PULSAR_SPEC_FILE='unused', PULSAR_OVERRIDE_FILE='unused'):
            args.extend(['--spec-file', str(path), '--override-file', str(path)])
            record = job_request.make_record('start', args, self.options)
            environment = {}
            saved = jobs.frozen_inputs(args, self.options, self.caller, record, environment=environment)
            self.assertTrue(set(self.names[:2]).isdisjoint(environment))
            for index in (3, 5):
                self.assertEqual(Path(saved[index]).read_bytes(), path.read_bytes())
