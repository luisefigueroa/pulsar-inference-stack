"""Check the branch tip and changed blobs from each introduced commit without printing matched text."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

from check_commit_privacy import metadata
from check_publishable_privacy import scan_bytes, scan_repository_bytes


def check(root, head, base):
    def git(*args):
        return subprocess.check_output(["git", "-C", root, *args], stderr=subprocess.DEVNULL)

    def commit_id(revision):
        return git("rev-parse", "--verify", "--end-of-options", revision + "^{commit}").decode().strip()

    head = commit_id(head)
    revision = f"{commit_id(base)}..{head}" if base else head
    commits = git("rev-list", revision).decode().splitlines()
    seen = set()
    problems = set()
    # Always check the complete tip, even when a new branch points to an existing commit.
    for commit in dict.fromkeys([head, *commits]):
        identity, _, message = metadata(root, commit).partition(b"\n\n")
        for finding in [*scan_bytes("identity", identity),
                        *scan_bytes("message", message, network_context_only=True)]:
            problems.add((commit, "metadata", finding.rule))
        if commit == head:
            entries = git("ls-tree", "-rz", head)
            rows = (entry.split(b"\t", 1) for entry in entries.split(b"\0") if entry)
            files = [(path, info.split()[2]) for info, path in rows if info.split()[1] == b"blob"]
        else:
            # Diff against the first parent also checks a merge's own conflict resolution.
            parents = git("rev-list", "--parents", "-n1", commit).decode().split()[1:]
            entries = git("diff-tree", "--root", "-r", "--no-commit-id", "--no-renames",
                          "--raw", "--no-abbrev", "--diff-filter=AMT", "-z", *parents[:1], commit)
            fields = entries.split(b"\0")
            files = [(path, info.split()[3]) for info, path in zip(fields[::2], fields[1::2])
                     if info.split()[1] != b"160000"]
        for path, blob in files:
            if (path, blob) in seen:
                continue
            seen.add((path, blob))
            name = os.fsdecode(path)
            for finding in scan_repository_bytes(name, git("cat-file", "blob", blob.decode())):
                # A filename, JSON key or the offending line can itself contain a credential.
                problems.add((commit, blob.decode(), finding.rule))
    for commit, location, rule in sorted(problems):
        print(f"privacy failure in {commit}, object {location}, rule {rule}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--base")
    args = parser.parse_args()
    try:
        sys.exit(check(Path.cwd(), args.head, args.base))
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError):
        sys.exit("Privacy scan could not inspect the requested Git objects")
