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


def run(label, args, **options):
    result = subprocess.run(args, **options)
    if result.returncode:
        print(f"{label} failed (exit {result.returncode})", file=sys.stderr)
        sys.exit(result.returncode)


def configured(key):
    value = subprocess.check_output(["git", "config", "--type=bool", "--default=false", key])
    return value.strip() == b"true"


def commit_checked_tree(root, directory, env, message, base, branch):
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
        current = subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], stdout=subprocess.PIPE)
        if current.returncode not in (0, 1):
            current.check_returncode()
        branch = current.stdout.strip() or b"HEAD"
        if ref in (b"HEAD", branch):
            if branch != os.fsencode(os.environ["CHECKED_COMMIT_REF"]):
                sys.exit("The checked branch changed before commit.")
            base = os.fsencode(os.environ["CHECKED_COMMIT_BASE"])
            if old.strip(b"0") and old != base:
                sys.exit("HEAD changed while checking the staged files.")
            obj = subprocess.check_output(["git", "--no-replace-objects", "cat-file", "commit", new])
            headers = obj.partition(b"\\n\\n")[0].splitlines()
            parent = next((line[7:] for line in headers if line.startswith(b"parent ")), b"")
            if parent != base:
                sys.exit("HEAD changed while checking the staged files.")
            tree = headers[0].removeprefix(b"tree ")
            if tree != os.fsencode(os.environ["CHECKED_COMMIT_TREE"]):
                sys.exit("The proposed commit differs from the checked files.")
original = os.environ["CHECKED_COMMIT_ORIGINAL_HOOK"]
if os.access(original, os.X_OK):
    sys.exit(subprocess.run([original, *sys.argv[1:]], input=data).returncode)
""")
    guard.chmod(0o700)
    tree = subprocess.check_output(["git", "write-tree"], env=env, text=True).strip()
    commit_env = dict(env, CHECKED_COMMIT_TREE=tree, CHECKED_COMMIT_REF=branch, CHECKED_COMMIT_BASE=base,
                      CHECKED_COMMIT_ORIGINAL_HOOK=str(hooks / "reference-transaction"))
    run("Commit", ["git", "-c", f"core.hooksPath={guarded}", "commit", "-m", message], cwd=root, env=commit_env)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-m", "--message", required=True)
    parser.add_argument("paths", nargs="+")
    args = parser.parse_args()
    root = Path(subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True).strip())
    if Path.cwd() != root:
        parser.error("run from the repository root")
    branch = subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], text=True, stdout=subprocess.PIPE)
    if branch.returncode not in (0, 1):
        branch.check_returncode()
    branch = branch.stdout.strip() or "HEAD"
    head = subprocess.run(["git", "rev-parse", "--verify", "-q", "HEAD"], text=True, stdout=subprocess.PIPE)
    if head.returncode not in (0, 1):
        head.check_returncode()
    base = head.stdout.strip()
    paths = set()
    for value in args.paths:
        path = Path(value)
        if (path.is_absolute() or ".." in path.parts or not path.parts or value.startswith("-")
                or (path.is_dir() and not path.is_symlink())):
            parser.error("name individual repository-relative files")
        paths.add(os.fsencode(path))
    # An already staged deletion is absent from both the index and the tree.
    deleted = set(subprocess.check_output(
        ["git", "diff", "--cached", "--ignore-submodules=none", "--no-renames", "--diff-filter=D", "--name-only", "-z"]).split(b"\0"))
    ignore_case = configured("core.ignorecase")
    precompose = configured("core.precomposeunicode")

    def spelling(path):
        name = unicodedata.normalize("NFC", os.fsdecode(path)) if precompose else os.fsdecode(path)
        raw = os.fsencode(name)
        return raw.lower() if ignore_case else raw

    renamed_deletions = set()
    tracked = set()
    if ignore_case or precompose:
        tracked = set(subprocess.check_output(["git", "ls-files", "--cached", "-z"]).split(b"\0"))
        by_spelling = {}
        for path in tracked | deleted:
            by_spelling.setdefault(spelling(path), set()).add(path)
        canonical = set()
        for path in paths:
            candidates = by_spelling.get(spelling(path), set())
            if len(candidates) > 1:
                if path not in candidates:
                    parser.error("ambiguous path spelling in the index")
                canonical.add(path)
                if path in deleted and candidates & tracked:
                    live_alias = any(os.path.lexists(item) and os.path.samestat(os.lstat(path), os.lstat(item))
                                     for item in candidates & tracked) if os.path.lexists(path) else False
                    if os.path.lexists(path) and not live_alias:
                        parser.error("the deleted spelling exists as a distinct file")
                    renamed_deletions.add(path)
                continue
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
    restage = [path for path in paths - renamed_deletions if path not in deleted or os.path.lexists(path)]
    if restage:
        run("Restage", ["git", "--literal-pathspecs", "add", "--", *sorted(restage)])
    # Snapshot the exact index so another git add cannot put unchecked bytes
    # into this commit. The real index keeps staged work, including on failure.
    location = subprocess.check_output(["git", "rev-parse", "--git-path", "index"], text=True).strip()
    index = Path(location).absolute()
    with tempfile.TemporaryDirectory(dir=index.parent, prefix="checked-index-") as directory:
        snapshot = Path(directory) / "index"
        shutil.copyfile(index, snapshot)
        env = dict(os.environ, GIT_INDEX_FILE=str(snapshot))
        staged = subprocess.check_output(["git", "diff", "--cached", "--ignore-submodules=none", "--no-renames", "--name-only", "-z"], env=env)
        selected = set(staged.split(b"\0")) - {b""}
        if selected - paths and precompose:
            # Git on macOS can compose a newly added path as it enters the index.
            # Require physical identity before accepting either spelling.
            for recorded in selected - paths:
                if recorded in tracked or recorded in deleted or not any(spelling(recorded) == spelling(path) and os.path.lexists(path)
                           and os.path.lexists(recorded) and os.path.samestat(os.lstat(path), os.lstat(recorded))
                           for path in paths):
                    sys.exit("The index must contain changes only to the named files.")
        elif selected - paths:
            sys.exit("The index must contain changes only to the named files.")
        if not selected:
            sys.exit("No named file has staged changes.")
        run("Whitespace check", ["git", "diff", "--cached", "--check"], env=env)
        run("Privacy check", [sys.executable, str(root / "scripts/check_publishable_privacy.py"), "--staged"], env=env)
        commit_checked_tree(root, directory, env, args.message, base, branch)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        print(f"Failed check or Git operation: {exc.cmd[0]} {exc.cmd[1]} (exit {exc.returncode})", file=sys.stderr)
        sys.exit(exc.returncode or 1)
