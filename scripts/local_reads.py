"""One interpreter for a local catalog or saved topology command."""
from __future__ import annotations

import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Bash evaluates the same checkout settings as lib.sh, including expansions
# and unset. Pass only values consumed here through the private pipe.
SETTINGS = (
    "PULSAR_MODEL_LIBRARY_DIR", "MODEL_LIBRARY_DIR", "CLUSTER_TOPOLOGY_FILE",
    "PULSAR_COLD_ROOT", "PULSAR_PLATFORM", "PULSAR_PLATFORM_FILE",
    "PULSAR_COLOR", "PULSAR_VERBOSE", "PULSAR_ACCENT", "NO_COLOR", "TERM", "COLUMNS",
)


def load_settings(args: list[str]) -> int:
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
        return 0
    if not path.is_file():
        print("error: .env is not a regular file", file=sys.stderr)
        return 1
    # Keep the file's stdout and stderr separate from the settings. Only
    # Bash evaluates shell expressions. The Python process never loads lib.sh.
    script = r'''
set -euo pipefail
REPO_DIR=$PWD
_pulsar_env_file=$1
_output_fd=$2
shift 2
set -a
. "$_pulsar_env_file" >&"$_output_fd"
set +a
for name in ''' + " ".join(SETTINGS) + r'''; do
    if [[ -v $name ]]; then printf '%s\0%s\0' "$name" "${!name}"; fi
done
'''
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as pipe:
        # Keep the original stdout during .env (also for any children it
        # starts). Only the final loop writes to the settings pipe.
        actions = [(os.POSIX_SPAWN_DUP2, 1, reader), (os.POSIX_SPAWN_DUP2, writer, 1)]
        try:
            pid = os.posix_spawnp("bash", ["bash", "-c", script, "pulsar", str(path), str(reader), *args],
                                  os.environ, file_actions=actions)
        finally:
            os.close(writer)
        try:
            data = pipe.read()
        finally:
            _, status = os.waitpid(pid, 0)
    if status:
        code = os.waitstatus_to_exitcode(status)
        return 128 - code if code < 0 else code
    parts = os.fsdecode(data).split("\0")
    values = dict(zip(parts[::2], parts[1::2]))
    for name in SETTINGS:
        # The process value wins, even when explicitly empty.
        if name == "PULSAR_COLD_ROOT" and name in os.environ:
            continue
        if name in values:
            os.environ[name] = values[name]
        else:
            os.environ.pop(name, None)
    return 0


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
    status = load_settings(args if command == "models" else args[1:])
    if status:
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
