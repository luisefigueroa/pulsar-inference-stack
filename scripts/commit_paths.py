#!/usr/bin/env python3
"""Commit exactly the named files after checking their staged bytes."""
import argparse
import os
from pathlib import Path
import shlex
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


def commit_checked_tree(root, directory, env, message):
    """Keep configured hooks and reject a changed tree before Git updates the branch."""
    hooks = Path(subprocess.check_output(
        ["git", "rev-parse", "--path-format=absolute", "--git-path", "hooks"], text=True).strip())
    guarded = Path(directory) / "hooks"
    guarded.mkdir()
    # Forward using the original path: hooks may load files relative to their own script.
    if hooks.is_dir():
        for hook in hooks.iterdir():
            if hook.name != "reference-transaction" and hook.is_file() and os.access(hook, os.X_OK):
                wrapper = guarded / hook.name
                wrapper.write_text("#!/bin/sh\nexec " + shlex.quote(str(hook)) + ' "$@"\n')
                wrapper.chmod(0o700)
    guard = guarded / "reference-transaction"
    guard.write_text("""#!/usr/bin/env python3
import os, subprocess, sys
data = sys.stdin.buffer.read()
if sys.argv[1] == "prepared":
    for line in data.splitlines():
        old, new, ref = line.split(b" ", 2)
        if ref == b"HEAD" or ref == os.fsencode(os.environ["CHECKED_COMMIT_REF"]):
            tree = subprocess.check_output(["git", "rev-parse", "--verify", new + b"^{tree}"]).strip()
            if tree != os.fsencode(os.environ["CHECKED_COMMIT_TREE"]):
                sys.exit("The proposed commit differs from the checked files.")
original = os.environ["CHECKED_COMMIT_ORIGINAL_HOOK"]
if os.access(original, os.X_OK):
    sys.exit(subprocess.run([original, *sys.argv[1:]], input=data).returncode)
""")
    guard.chmod(0o700)
    branch = subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], text=True, stdout=subprocess.PIPE)
    if branch.returncode not in (0, 1):
        branch.check_returncode()
    tree = subprocess.check_output(["git", "write-tree"], env=env, text=True).strip()
    commit_env = dict(env, CHECKED_COMMIT_TREE=tree, CHECKED_COMMIT_REF=branch.stdout.strip() or "HEAD",
                      CHECKED_COMMIT_ORIGINAL_HOOK=str(hooks / "reference-transaction"))
    run(["git", "-c", f"core.hooksPath={guarded}", "commit", "-m", message], cwd=root, env=commit_env)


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
            if path != indexed and not os.path.lexists(path):
                if indexed not in deleted or os.path.lexists(indexed):
                    parser.error("the named file spelling does not exist")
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
        commit_checked_tree(root, directory, env, args.message)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        print(f"Failed check or Git operation: {exc.cmd[0]} {exc.cmd[1]} (exit {exc.returncode})", file=sys.stderr)
        sys.exit(exc.returncode or 1)
