"""Controller-local request reservations and a bounded, credential-free change log.

A database transaction covers each state transition, never the operation itself.
The change log has a durable outbox. A crash between append and acknowledgement
can repeat publication of a line, but can never repeat the operation.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import tempfile
import time

from model_library.integrity import StorageError
from model_library.state import ensure_directory
from model_library.verification_process import process_identity
from scripts.document_cli import UsageError

WINDOW = 90 * 86400
MAX_LINES = 10000
MAX_OUTPUT = 8 * 1024**2
REQUEST_ID = re.compile('[a-f0-9]{32}')
ACTIVE = ('starting', 'running', 'cancelling')
# Contract discovery imports the operation table without consulting live Linux state.
def boot_id():
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


class LogPending(OSError):
    """The durable request index has a change that still needs a JSONL entry."""


class Unknown(RuntimeError):
    """The action or the durability of its record could not be established."""


class StoreBusy(Unknown):
    """Another controller operation holds the short request transaction lock."""


class MissingRequest(Unknown):
    """A valid request ID has no confirmed record."""

    message = 'No confirmed record for this request. Inspect the affected files or services.'


class UnsafeControllerDirectory(Unknown):
    """An existing controller state location needs the operator's attention."""


def check_controller_directory(path, *, create=False):
    """Apply the same parent-directory boundary for job records and manifests."""
    if create:
        try:
            ensure_directory(path)
        except StorageError as exc:
            raise UnsafeControllerDirectory(
                'Cannot open .pulsar safely. Check that the checkout and .pulsar are accessible directories without symlinks.'
            ) from exc
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise UnsafeControllerDirectory('Check that .pulsar is a directory owned by the current user.')
    if info.st_mode & 0o022:
        raise UnsafeControllerDirectory(
            'Group or other users can write to .pulsar. Review its permissions. '
            'Remove group and other write access on that directory only before retrying.')


def request_id():
    return f'{int(time.time()):08x}' + secrets.token_hex(12)


def checked_id(value, now=None):
    if not isinstance(value, str) or not REQUEST_ID.fullmatch(value):
        raise UsageError('request ID', 'use eight hexadecimal Unix time digits and 24 random lowercase hexadecimal digits')
    if now is not None and not now - WINDOW <= int(value[:8], 16) <= now + 300:
        raise UsageError('request ID', 'the ID is older than 90 days or more than five minutes ahead')
    return value


def identity():
    return [boot_id(), *process_identity(os.getpid())]


def alive(owner):
    return owner[0] == boot_id() and process_identity(owner[1]) == owner[1:]


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def private_file(path, *, rollback_journal=False):
    info = path.lstat()
    # SQLite unlinks the rollback journal on commit. A concurrent lstat
    # can observe its inode after the last name has already disappeared.
    vanished = rollback_journal and info.st_nlink == 0
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
            or (info.st_nlink != 1 and not vanished)):
        raise Unknown('Unsafe controller job file. Inspect the private job directory.')
    return None if vanished else info


def sync_directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Store:
    def __init__(self, root, *, warn_pending=None):
        self.warn_pending = warn_pending
        self._index_stat = None
        self.root = Path(root) / '.pulsar' / 'controller-jobs'
        self.index = self.root / 'requests.sqlite'
        self.log = self.root / 'changes.jsonl'

    def _initialize(self):
        """Publish both empty files together, only after the schema is durable.

        An abandoned staging directory is outside the request namespace. Never
        try to repair an existing index by guessing it was an interrupted setup.
        """
        with tempfile.TemporaryDirectory(dir=self.root.parent, prefix='.controller-jobs-') as stage:
            directory = Path(stage)
            index = directory/self.index.name
            os.close(os.open(index, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            with closing(sqlite3.connect(index)) as db:
                db.execute('PRAGMA synchronous=FULL')
                db.execute('BEGIN IMMEDIATE')
                db.execute('CREATE TABLE clock (latest INTEGER NOT NULL, entries INTEGER NOT NULL)')
                db.execute('INSERT INTO clock VALUES (0,0)')
                db.execute('CREATE TABLE jobs (id TEXT PRIMARY KEY, state TEXT, record TEXT, checksum TEXT, '
                           'output TEXT, pending INTEGER)')
                db.execute('CREATE INDEX active ON jobs(state)')
                db.execute('CREATE INDEX outbox ON jobs(pending)')
                db.commit()
            with (directory/self.log.name).open('xb') as stream:
                os.fchmod(stream.fileno(), 0o600)
                os.fsync(stream.fileno())
            sync_directory(directory)
            sync_directory(self.root.parent.parent)
            try:
                # A concurrent initializer always publishes a nonempty directory.
                # Linux directory rename cannot replace that directory or a file.
                os.rename(directory, self.root)
            except OSError as exc:
                if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                    raise
            sync_directory(self.root.parent)

    def _check_directory(self, *, create=False):
        create = create and self._index_stat is None
        check_controller_directory(self.root.parent, create=create)
        if create and not os.path.lexists(self.root):
            self._initialize()
        info = self.root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise Unknown('Unsafe controller job directory.')

    def _check_index(self):
        info = private_file(self.index)
        if self._index_stat is not None and not os.path.samestat(self._index_stat, info):
            raise Unknown('Controller request index changed during the operation.')
        self._index_stat = info
        for suffix in ('-journal', '-wal', '-shm'):
            try:
                private_file(Path(str(self.index) + suffix), rollback_journal=suffix == '-journal')
            except FileNotFoundError:
                # A writer may have just removed its rollback journal.
                continue

    @contextmanager
    def transaction(self, *, create=False, immediate=False):
        self._check_directory(create=create)
        # Serialize state transitions and publication to the separate JSONL file.
        fd = os.open(self.root, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            deadline = time.monotonic() + (0 if immediate else 5)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise StoreBusy('Controller request store is busy.') from None
                    time.sleep(.01)
            self._check_index()
            db = sqlite3.connect(self.index.as_uri() + '?mode=rw', uri=True, isolation_level=None,
                                 timeout=0 if immediate else 5)
            try:
                db.execute('PRAGMA synchronous=FULL')
                db.execute('BEGIN IMMEDIATE')
                yield db
                db.commit()
            finally:
                db.close()
        finally:
            os.close(fd)

    @staticmethod
    def _read(row):
        key, state, text, checksum = row[:4]
        if checksum != digest(text):
            raise Unknown('Damaged controller job record.')
        value = json.loads(text)
        if (value['job_id'] != key or value['state'] != state or
                not REQUEST_ID.fullmatch(key) or not isinstance(value['owner'], list) or len(value['owner']) != 3):
            raise Unknown('Invalid controller job identity.')
        return value

    def _get(self, db, key):
        row = db.execute('SELECT id,state,record,checksum FROM jobs WHERE id=?', (key,)).fetchone()
        if row is None:
            raise MissingRequest(MissingRequest.message)
        return self._read(row)

    @staticmethod
    def _save(db, record):
        text = encoded(record)
        db.execute('UPDATE jobs SET state=?,record=?,checksum=? WHERE id=?',
                   (record['state'], text, digest(text), record['job_id']))

    def _terminal(self, db, record, state, status, output=None):
        record.update(state=state, exit_status=status, ended=int(time.time()),
                      output_digest=digest(output) if output else None)
        self._save(db, record)
        db.execute('UPDATE jobs SET output=?,pending=? WHERE id=?',
                   (output, int(record['change']), record['job_id']))

    def _recover(self, db):
        active = db.execute('SELECT id,state,record,checksum FROM jobs WHERE state IN (?,?,?)', ACTIVE).fetchall()
        for row in active:
            record = self._read(row)
            if not alive(record['owner']):
                self._terminal(db, record, 'unknown', None)

    def _flush(self, db, now):
        """Keep integrity and SQL errors distinct from a failed log write."""
        pending = [self._read(row) for row in db.execute(
            'SELECT id,state,record,checksum FROM jobs WHERE pending=1 ORDER BY rowid')]
        try:
            self._write_log(pending, now)
        except (Unknown, OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
            raise LogPending('Controller change log unavailable.') from exc
        db.execute('UPDATE jobs SET pending=0 WHERE pending=1')

    def _write_log(self, pending, now):
        """Replay only pending log entries. Rotate by atomic rename under the writer lock."""
        private_file(self.log)
        with self.log.open('a+b') as stream:
            stream.seek(0)
            lines = []
            seen = set()
            rotate = False
            for raw in stream:
                if not raw.endswith(b'\n'):  # A torn append still has a durable outbox entry.
                    rotate = True
                    break
                if len(raw) > 1024**2:
                    raise Unknown('Invalid controller log entry.')
                item = json.loads(raw)
                if set(item) != {'time', 'op', 'spec', 'nodes', 'req_id', 'client_host', 'exit_status'}:
                    raise Unknown('Invalid controller log entry.')
                if datetime.fromisoformat(item['time']).timestamp() < now - WINDOW:
                    rotate = True
                    continue
                seen.add(item['req_id'])
                lines.append(raw)
            additions = []
            for job in pending:
                if job['job_id'] in seen or job['ended'] < now - WINDOW:
                    continue
                event = {k: job[k] for k in ('op', 'spec', 'nodes', 'client_host', 'exit_status')}
                event.update(req_id=job['job_id'],
                             time=datetime.fromtimestamp(job['ended'], timezone.utc).isoformat().replace('+00:00', 'Z'))
                additions.append((encoded(event) + '\n').encode())
            if rotate or len(lines) + len(additions) > MAX_LINES:
                tmp = tempfile.NamedTemporaryFile(dir=self.root, delete=False)
                try:
                    with tmp:
                        tmp.writelines((lines + additions)[-MAX_LINES:])
                        tmp.flush()
                        os.fsync(tmp.fileno())
                    os.replace(tmp.name, self.log)
                except BaseException:
                    Path(tmp.name).unlink(missing_ok=True)
                    raise
                sync_directory(self.root)
            elif additions:
                stream.writelines(additions)
                stream.flush()
                os.fsync(stream.fileno())

    def _retry_log(self, db, now):
        # Never discard a confirmed result because publishing its audit entry
        # failed. The pending flag clears only in the successful transaction.
        try:
            self._flush(db, now)
        except LogPending:
            if self.warn_pending is None:
                raise
            self.warn_pending()

    def reserve(self, record, *, immediate=False):
        checked_id(record['job_id'], int(time.time()))
        with self.transaction(create=True, immediate=immediate) as db:
            now = int(time.time())
            latest, entries = db.execute('SELECT latest,entries FROM clock').fetchone()
            if db.execute('SELECT count(*) FROM jobs').fetchone()[0] != entries:
                raise Unknown('Controller request index is incomplete. Inspect the affected files or services.')
            if now < latest:
                raise Unknown('Controller clock moved backward. Check the clock before submitting changes.')
            key = checked_id(record['job_id'], now)
            self._recover(db)
            if db.execute('SELECT 1 FROM jobs WHERE id=?', (key,)).fetchone():
                old = self._get(db, key)
                if old['fingerprint'] != record['fingerprint']:
                    raise UsageError('request ID', 'this ID already identifies different inputs or permissions')
                self._retry_log(db, now)
                return old, False
            # A new change still needs writable accounting before dispatch.
            self._flush(db, now)
            expired = db.execute('DELETE FROM jobs WHERE id < ? AND state NOT IN (?,?,?)',
                                 (f'{now-WINDOW:08x}', *ACTIVE)).rowcount
            text = encoded(record)
            db.execute('INSERT INTO jobs VALUES (?,?,?,?,NULL,0)', (key, record['state'], text, digest(text)))
            db.execute('UPDATE clock SET latest=?,entries=?', (now, entries + 1 - expired))
            return record, True

    def take(self, key, previous):
        """Transfer a reservation to its independent worker, exactly once."""
        with self.transaction() as db:
            job = self._get(db, key)
            if job['owner'] != previous or job.get('worker_owned') or job['state'] not in ('starting', 'cancelling'):
                raise Unknown('Job ownership changed before dispatch.')
            # Cancellation may precede or follow the transfer. Publish the
            # ownership marker only after the worker has frozen its inputs.
            job.update(owner=identity(), worker_owned=True,
                       state='cancelling' if job['state'] == 'cancelling' else 'running')
            self._save(db, job)
            return job

    def inspect(self, key=None, *, cancel=False):
        if key is None and self._index_stat is None and not os.path.lexists(self.root):
            return []
        with self.transaction() as db:
            self._recover(db)
            if db.execute('SELECT 1 FROM jobs WHERE pending=1 LIMIT 1').fetchone():
                self._retry_log(db, int(time.time()))
            if key is None:
                return [self._read(row) for row in db.execute(
                    'SELECT id,state,record,checksum FROM jobs ORDER BY rowid DESC')]
            record = self._get(db, key)
            if cancel and record['state'] in ACTIVE and record['detached']:
                record['state'] = 'cancelling'
                self._save(db, record)
            return record

    @contextmanager
    def reader(self, key):
        """One read-only connection per observer. No read lock across polls."""
        self._check_directory()
        self._check_index()
        with closing(sqlite3.connect(self.index.as_uri() + '?mode=ro', uri=True,
                                     isolation_level=None, timeout=.025)) as db:
            def poll():
                self._check_directory()
                self._check_index()
                try:
                    row = db.execute('SELECT id,state,record,checksum,output,pending FROM jobs WHERE id=?',
                                     (key,)).fetchone()
                except sqlite3.OperationalError as exc:
                    # The low byte is the primary code for extended lock errors.
                    primary = getattr(exc, 'sqlite_errorcode', 0) & 0xff
                    if primary in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                        raise StoreBusy('Controller request store is busy.') from exc
                    raise
                if row is None:
                    raise MissingRequest(MissingRequest.message)
                record = self._read(row)
                if record['state'] in ACTIVE:
                    if not alive(record['owner']):
                        # Recheck under the writer lock before marking an orphan.
                        self.inspect(key)
                        return None
                else:
                    output = row[4]
                    if (digest(output) if output else None) != record['output_digest']:
                        raise Unknown('Damaged controller job result.')
                    if row[5]:
                        self.inspect(key)  # Retry a pending log entry once at completion.
                    record['output'] = output
                return record

            yield poll

    def finish(self, job, code, output=None, *, targets=None):
        with self.transaction() as db:
            record = self._get(db, job['job_id'])
            if record['owner'] != identity() or record['state'] not in ACTIVE:
                raise Unknown('The controller cannot confirm job ownership.')
            if targets is not None and record['op'] == 'stop':
                record['spec'], record['nodes'] = targets
            state = 'succeeded' if code == 0 else 'cancelled' if 128 < code <= 160 else 'failed'
            self._terminal(db, record, state, code, output)
        # The operation and terminal record have both completed. A failure to
        # enter or commit this second transaction can only delay log delivery.
        try:
            with self.transaction() as db:
                self._flush(db, int(time.time()))
        except (OSError, sqlite3.OperationalError, StoreBusy):
            if self.warn_pending is None:
                raise
            self.warn_pending()
        return record
