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
        # A health worker can own a second process group in this same session.
        groups = subprocess.check_output(["ps", "-eo", "sid=,pgid="], text=True)
        for group in {int(pgid) for sid, pgid in map(str.split, groups.splitlines())
                      if int(sid) == process.pid}:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(group, signal.SIGKILL)
        process.communicate()
