"""One interpreter for a local catalog or saved topology command."""
from __future__ import annotations

import os
from pathlib import Path
import sys

# The dispatcher passes its logical checkout path, including directory links.
# Keep that spelling for $0, $REPO_DIR and $PWD in checkout settings.
ROOT = Path(__file__).absolute().parents[1]
# Another checkout may precede this one on PYTHONPATH even when both appear.
sys.path.insert(0, str(ROOT))

# Bash evaluates the same checkout settings as lib.sh, including expansions
# and unset. Pass only values consumed here through the private pipe.
SETTINGS = (
    "PULSAR_MODEL_LIBRARY_DIR", "MODEL_LIBRARY_DIR", "CLUSTER_TOPOLOGY_FILE",
    "PULSAR_COLD_ROOT", "PULSAR_PLATFORM", "PULSAR_PLATFORM_FILE",
    "PULSAR_COLOR", "PULSAR_VERBOSE", "PULSAR_ACCENT", "NO_COLOR", "TERM", "COLUMNS",
    "HOME", "XDG_CACHE_HOME",
)


def settings_pipe() -> tuple[int, int]:
    """Reserve the read end's number for the child's settings output."""
    reader, writer = os.pipe()
    if reader < 3:
        # A closed standard stream must stay closed in the shell. Both
        # original pipe ends are close-on-exec, including a low writer.
        import fcntl
        try:
            return fcntl.fcntl(reader, fcntl.F_DUPFD_CLOEXEC, 3), writer
        except OSError:
            os.close(writer)
            raise
        finally:
            os.close(reader)
    return reader, writer


def load_settings(command: str, args: list[str]) -> int | None:
    """Return an exit status if configuration stopped the command, else None."""
    path = ROOT / ".env"
    if os.environ.get("PULSAR_SELFTEST") == "1" and os.environ.get("PULSAR_COLD_STORAGE_TEST_DOTENV"):
        path = Path(os.environ["PULSAR_COLD_STORAGE_TEST_DOTENV"])
        if not path.is_absolute():
            print("error: PULSAR_COLD_STORAGE_TEST_DOTENV must be absolute", file=sys.stderr)
            return 1
    if path.is_symlink():
        print("error: .env must not be a symlink", file=sys.stderr)
        return 1
    if not path.exists():
        return None
    if not path.is_file():
        print("error: .env is not a regular file", file=sys.stderr)
        return 1
    # Preserve the script name and arguments visible to checkout settings.
    # topology.sh shifts the action before it loads the file.
    program = ROOT / "scripts" / ("model-storage.sh" if command == "models" else "topology.sh")
    if command == "topology":
        args = args[1:]
    # Keep the file's stdout and stderr separate from the settings. Only
    # Bash evaluates shell expressions. The Python process never loads lib.sh.
    script = r'''
set -euo pipefail
REPO_DIR=$PWD
_pulsar_env_file=$1
readonly _pulsar_settings_fd=$2
shift 2
set -a
. "$_pulsar_env_file" {_pulsar_settings_fd}>&-
set +a
{
    builtin pwd -P
    builtin printf '\0'
    for name in ''' + " ".join(SETTINGS) + r'''; do
        if [[ -v $name ]]; then builtin printf '%s\0%s\0' "$name" "${!name}"; fi
    done
    builtin printf '\0'
} >&"$_pulsar_settings_fd"
'''
    reader, writer = settings_pipe()
    with os.fdopen(reader, "rb") as pipe:
        # Leave all standard descriptors untouched. Close this private
        # descriptor while evaluating .env, including for its children.
        actions = [(os.POSIX_SPAWN_DUP2, writer, reader)]
        try:
            pid = os.posix_spawnp("bash", ["bash", "-c", script, str(program), str(path), str(reader), *args],
                                  {**os.environ, "PWD": str(ROOT)}, file_actions=actions)
        finally:
            os.close(writer)
        try:
            data = pipe.read()
        finally:
            _, status = os.waitpid(pid, 0)
    # An explicit exit (including exit 0) skips the directory and settings.
    if status or not data:
        code = os.waitstatus_to_exitcode(status)
        return 128 - code if code < 0 else code
    directory, *fields = os.fsdecode(data).split("\0")
    names = fields[:-2:2]
    if (not directory.startswith("/") or not directory.endswith("\n") or fields[-2:] != ["", ""]
            or len(fields) % 2 or len(names) != len(set(names)) or not set(names) <= set(SETTINGS)):
        print("error: incomplete site settings", file=sys.stderr)
        return 1
    # Relative settings follow any directory change made by the site file.
    try:
        os.chdir(directory.removesuffix("\n"))
    except OSError as exc:
        print(f"error: cannot access site directory: {exc.strerror}", file=sys.stderr)
        return 1
    values = dict(zip(names, fields[1:-2:2]))
    for name in SETTINGS:
        # The process value wins, even when explicitly empty.
        if name == "PULSAR_COLD_ROOT" and name in os.environ:
            continue
        if name in values:
            os.environ[name] = values[name]
        else:
            os.environ.pop(name, None)
    return None


def models_list(args: list[str], *, cache: bool = False) -> int:
    """Print the saved catalog with the caller's already loaded settings."""
    from model_library import catalog
    return catalog.main(["list", *args], cache=cache)


def main(argv: list[str]) -> int:
    command, *args = argv
    if command == "models" and args[0] == "show":
        from scripts import spec_selector
        try:
            selected = spec_selector.replacement(ROOT, command, args)
        except spec_selector.SelectionError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if selected:
            index, args_value = selected
            args[index] = args_value

    os.chdir(ROOT)
    status = load_settings(command, args)
    if status is not None:
        return status
    from scripts import platform_reference
    try:
        platform_reference.load_current_platform()
    except platform_reference.PlatformReferenceError as exc:
        from scripts.terminal_format import error_line
        error_line(exc, tag="platform-reference")
        print("error: platform reference is unavailable", file=sys.stderr)
        return 1

    topology = os.environ.get("CLUSTER_TOPOLOGY_FILE") or str(ROOT / ".cluster-topology.json")
    os.environ["CLUSTER_TOPOLOGY_FILE"] = topology
    if command == "topology":
        import topology_actions
        return topology_actions.main(["show", topology, *(["--json"] if "--json" in args else [])])
    if args[0] == "list":
        return models_list(args[1:], cache=True)
    from model_library import catalog
    return catalog.main(args, cache=True)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
