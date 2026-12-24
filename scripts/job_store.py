"""Controller-local request reservations and a bounded, credential-free change log.

A database transaction covers each state transition, never the operation itself.
The change log has a durable outbox. A crash between append and acknowledgement
can repeat publication of a line, but can never repeat the operation.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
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


class Unknown(RuntimeError):
    """The action or the durability of its record could not be established."""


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


def private_file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1:
        raise Unknown('Unsafe controller job file. Inspect the private job directory.')


def sync_directory(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Store:
    def __init__(self, root):
        self.root = Path(root) / '.pulsar' / 'controller-jobs'
        self.index = self.root / 'requests.sqlite'
        self.log = self.root / 'changes.jsonl'

    @contextmanager
    def transaction(self, *, create=False, immediate=False):
        if create:
            ensure_directory(self.root)
        for path in (self.root.parent, self.root):
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022 or (
                    path == self.root and info.st_mode & 0o077):
                raise Unknown('Unsafe controller job directory.')
        # Serialize first use, including creating the file with private permissions.
        fd = os.open(self.root, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            deadline = time.monotonic() + (0 if immediate else 5)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise Unknown('Controller request store is busy.') from None
                    time.sleep(.01)
            fresh = create and not os.listdir(fd)
            if fresh:
                os.close(os.open(self.index, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            private_file(self.index)
            for suffix in ('-journal', '-wal', '-shm'):
                other = Path(str(self.index) + suffix)
                if os.path.lexists(other):
                    private_file(other)
            db = sqlite3.connect(self.index.as_uri() + '?mode=rw', uri=True, isolation_level=None,
                                 timeout=0 if immediate else 5)
            try:
                db.execute('PRAGMA synchronous=FULL')
                db.execute('BEGIN IMMEDIATE')
                if fresh:
                    db.execute('CREATE TABLE clock (latest INTEGER NOT NULL, entries INTEGER NOT NULL)')
                    db.execute('INSERT INTO clock VALUES (0,0)')
                    db.execute('CREATE TABLE jobs (id TEXT PRIMARY KEY, state TEXT, record TEXT, checksum TEXT, '
                               'output TEXT, pending INTEGER)')
                    db.execute('CREATE INDEX active ON jobs(state)')
                    db.execute('CREATE INDEX outbox ON jobs(pending)')
                    os.close(os.open(self.log, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
                    # A validation error on the first request must not roll
                    # back the schema, leaving an unusable empty database.
                    db.commit()
                    db.execute('BEGIN IMMEDIATE')
                    for directory in (self.root.parent.parent, self.root.parent, self.root):
                        sync_directory(directory)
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
            raise Unknown('No confirmed record for this request. Inspect the affected files or services.')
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
            for row in db.execute('SELECT id,state,record,checksum FROM jobs WHERE pending=1 ORDER BY rowid'):
                job = self._read(row)
                if job['job_id'] in seen or job['ended'] < now - WINDOW:
                    continue
                event = {k: job[k] for k in ('op', 'spec', 'nodes', 'client_host', 'exit_status')}
                event.update(req_id=job['job_id'],
                             time=datetime.fromtimestamp(job['ended'], timezone.utc).isoformat().replace('+00:00', 'Z'))
                additions.append((encoded(event) + '\n').encode())
            if rotate or len(lines) + len(additions) > MAX_LINES:
                with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as tmp:
                    tmp.writelines((lines + additions)[-MAX_LINES:])
                    tmp.flush()
                    os.fsync(tmp.fileno())
                os.replace(tmp.name, self.log)
                sync_directory(self.root)
            elif additions:
                stream.writelines(additions)
                stream.flush()
                os.fsync(stream.fileno())
        db.execute('UPDATE jobs SET pending=0 WHERE pending=1')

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
            self._flush(db, now)
            expired = db.execute('DELETE FROM jobs WHERE id < ? AND state NOT IN (?,?,?)',
                                 (f'{now-WINDOW:08x}', *ACTIVE)).rowcount
            text = encoded(record)
            inserted = db.execute('INSERT INTO jobs VALUES (?,?,?,?,NULL,0) ON CONFLICT(id) DO NOTHING',
                                  (key, record['state'], text, digest(text))).rowcount
            db.execute('UPDATE clock SET latest=?,entries=?', (now, entries + inserted - expired))
            old = self._get(db, key)
            if old['fingerprint'] != record['fingerprint']:
                raise UsageError('request ID', 'this ID already identifies different inputs or permissions')
            return old, bool(inserted)

    def take(self, key, previous):
        """Transfer a reservation to its independent worker, exactly once."""
        with self.transaction() as db:
            job = self._get(db, key)
            if job['owner'] != previous or job['state'] not in ('starting', 'cancelling'):
                raise Unknown('Job ownership changed before dispatch.')
            job.update(owner=identity(), state='cancelling' if job['state'] == 'cancelling' else 'running')
            self._save(db, job)
            return job

    def inspect(self, key=None, *, cancel=False):
        if key is None and not os.path.lexists(self.root):
            return []
        with self.transaction() as db:
            self._recover(db)
            if db.execute('SELECT 1 FROM jobs WHERE pending=1 LIMIT 1').fetchone():
                self._flush(db, int(time.time()))
            if key is None:
                return [self._read(row) for row in db.execute(
                    'SELECT id,state,record,checksum FROM jobs ORDER BY rowid DESC')]
            record = self._get(db, key)
            if cancel and record['state'] in ACTIVE and record['detached']:
                record['state'] = 'cancelling'
                self._save(db, record)
            return record

    def cancelled(self, key):
        with self.transaction() as db:
            return self._get(db, key)['state'] == 'cancelling'

    def result(self, job):
        with self.transaction() as db:
            output, = db.execute('SELECT output FROM jobs WHERE id=?', (job['job_id'],)).fetchone()
            if (digest(output) if output else None) != job['output_digest']:
                raise Unknown('Damaged controller job result.')
            return output

    def finish(self, job, code, output=None):
        with self.transaction() as db:
            record = self._get(db, job['job_id'])
            if record['owner'] != identity() or record['state'] not in ACTIVE:
                raise Unknown('The controller cannot confirm job ownership.')
            state = 'succeeded' if code == 0 else 'cancelled' if 128 < code <= 160 else 'failed'
            self._terminal(db, record, state, code, output)
        with self.transaction() as db:
            self._flush(db, int(time.time()))
        return record
