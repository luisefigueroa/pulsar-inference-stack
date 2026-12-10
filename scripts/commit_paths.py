#!/usr/bin/env python3
"""Commit exactly the named files after checking their staged bytes."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unicodedata


def run(args, **options):
    return subprocess.run(args, check=True, **options)


def configured(key):
    value = subprocess.check_output(["git", "config", "--type=bool", "--default=false", key])
    return value.strip() == b"true"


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
    ignore_case = configured("core.ignorecase")
    precompose = configured("core.precomposeunicode")
    def spelling(path):
        name = unicodedata.normalize("NFC", os.fsdecode(path)) if precompose else os.fsdecode(path)
        raw = os.fsencode(name)
        return raw.lower() if ignore_case else raw

    if ignore_case or precompose:
        tracked = subprocess.check_output(["git", "ls-files", "--cached", "-z"]).split(b"\0")
        by_spelling = {}
        for path in set(tracked) | deleted:
            by_spelling.setdefault(spelling(path), set()).add(path)
        canonical = set()
        for path in paths:
            candidates = by_spelling.get(spelling(path), set())
            if len(candidates) > 1:
                parser.error("ambiguous path spelling in the index")
            indexed = next(iter(candidates), path)
            if path != indexed and os.path.lexists(path):
                # A case-sensitive worktree can hold two distinct files even
                # when its Git configuration treats their names as equivalent.
                if not os.path.lexists(indexed) or not os.path.samestat(os.lstat(path), os.lstat(indexed)):
                    parser.error("named file differs from the indexed spelling")
            canonical.add(indexed)
        paths = canonical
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
        named = {spelling(path) for path in paths}
        matched = {spelling(path) for path in selected}
        if not selected or len(matched) != len(selected) or matched - named:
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
