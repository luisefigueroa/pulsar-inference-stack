"""Clean up the private session of a failed launcher test, including its worker groups."""
import contextlib
import os
import signal
import subprocess


@contextlib.contextmanager
def launcher_session(command, **kwargs):
    process = subprocess.Popen(command, start_new_session=True, **kwargs)
    try:
        yield process
    finally:
        # The public JSON driver launches a worker in its own session.
        rows = subprocess.check_output(["ps", "-eo", "pid=,ppid=,sid=,pgid="], text=True)
        processes = [tuple(map(int, row.split())) for row in rows.splitlines()]
        owned = {pid for pid, _, sid, _ in processes if sid == process.pid} | {process.pid}
        while children := {pid for pid, parent, _, _ in processes if parent in owned} - owned:
            owned.update(children)
        for group in {pgid for pid, _, _, pgid in processes if pid in owned}:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(group, signal.SIGKILL)
        process.communicate()
