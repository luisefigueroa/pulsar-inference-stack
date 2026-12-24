"""Working and hashing time of one supervised node program, for a timing trace.

Off unless the controller runs a timing trace (scripts/trace_timing.py): the
node program then calls begin() first. The totals leave the node as one line
that carries the supervisor's own marker, which run_transport already takes out
of the diagnostics, so no output of the program changes. They are the program's
own time: from its first statement, after Python started, to its last.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import os
import sys
import time
from typing import Callable

TRACE_ENV = '_PULSAR_TRACE_DIR'
_started: int | None = None
_hashing = [0, 0, 0]  # nanoseconds, bytes, files
_lock = None
_active = 0
_busy_since = 0


def tracing() -> bool:
    """Whether this controller process belongs to a traced command."""
    return bool(os.environ.get(TRACE_ENV))


def begin(started: int) -> None:
    from threading import Lock
    global _started, _lock, _active
    _lock = Lock()
    _active = 0
    _started = started
    _hashing[:] = [0, 0, 0]


def hashing(size: int | Callable[[], int]):
    """Time a file. A callable supplies actual bytes on a partial or cancelled read."""
    return nullcontext() if _started is None else _timed(size)


@contextmanager
def _timed(size: int | Callable[[], int]):
    global _active, _busy_since
    # Node work is elapsed time. Count overlapping file reads only once.
    with _lock:
        if _active == 0:
            _busy_since = time.monotonic_ns()
        _active += 1
    try:
        yield
    finally:
        with _lock:
            _active -= 1
            if _active == 0:
                _hashing[0] += time.monotonic_ns() - _busy_since
            _hashing[1] += size() if callable(size) else size
            _hashing[2] += 1


def report(token: str) -> None:
    """Node side: print the totals as one of the supervisor's marked lines."""
    if _started is None:
        return
    values = (time.monotonic_ns() - _started, *_hashing)
    print(f"pulsar-verifier:{token}:timing:{':'.join(map(str, values))}", file=sys.stderr, flush=True)


def forward(pid: int, receipts: list[str]) -> None:
    """Controller side: pass the totals to the trace, for the process that ran the program."""
    directory = os.environ.get(TRACE_ENV)
    if not directory:
        return
    for receipt in receipts:
        fields = receipt.split(':')
        if fields[0] == 'timing' and len(fields) == 5 and all(field.isdigit() for field in fields[1:]):
            try:
                descriptor = os.open(os.path.join(directory, 'events'), os.O_WRONLY | os.O_NONBLOCK)
                try:
                    os.write(descriptor, f"N {pid} {' '.join(fields[1:])}\n".encode())
                finally:
                    os.close(descriptor)
            except OSError:
                pass  # The trace ended or cannot take more; the operation goes on.
