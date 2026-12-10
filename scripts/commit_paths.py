#!/usr/bin/env python3
"""Commit exactly the named files after checking their staged bytes."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def run(args, **options):
    return subprocess.run(args, check=True, **options)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-m", "--message", required=True)
    parser.add_argument("paths", nargs="+")
    args = parser.parse_args()
    root = Path(subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True).strip())
    if Path.cwd() != root:
        parser.error("run from the repository root")
    paths = set()
    for value in args.paths:
        path = Path(value)
        if (path.is_absolute() or ".." in path.parts or not path.parts or value.startswith("-")
                or (path.is_dir() and not path.is_symlink())):
            parser.error("name individual repository-relative files")
        paths.add(os.fsencode(path))
    # An already staged deletion is absent from both the index and the tree.
    deleted = set(subprocess.check_output(
        ["git", "diff", "--cached", "--no-renames", "--diff-filter=D", "--name-only", "-z"]).split(b"\0"))
    restage = [path for path in paths if path not in deleted or os.path.lexists(path)]
    if restage:
        run(["git", "--literal-pathspecs", "add", "--", *sorted(restage)])
    # Snapshot the exact index so another git add cannot put unchecked bytes
    # into this commit. The real index keeps staged work, including on failure.
    location = subprocess.check_output(["git", "rev-parse", "--git-path", "index"], text=True).strip()
    index = Path(location).absolute()
    with tempfile.TemporaryDirectory(dir=index.parent, prefix="checked-index-") as directory:
        snapshot = Path(directory) / "index"
        shutil.copyfile(index, snapshot)
        env = dict(os.environ, GIT_INDEX_FILE=str(snapshot))
        staged = subprocess.check_output(["git", "diff", "--cached", "--no-renames", "--name-only", "-z"], env=env)
        selected = set(staged.split(b"\0")) - {b""}
        if not selected or selected - paths:
            sys.exit("The index must contain changes only to the named files.")
        run(["git", "diff", "--cached", "--check"], env=env)
        run([sys.executable, str(root / "scripts/check_publishable_privacy.py"), "--staged"], env=env)
        run(["git", "commit", "-m", args.message], env=env)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        print(f"Failed check or Git operation: {exc.cmd[0]} {exc.cmd[1]} (exit {exc.returncode})", file=sys.stderr)
        sys.exit(exc.returncode or 1)
