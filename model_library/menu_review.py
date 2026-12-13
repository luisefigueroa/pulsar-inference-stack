"""Bind a menu decision to the storage plan the command must recompute under its lock."""
import hashlib
import json
import sys

ACTIONS = ("pin", "unpin", "purge", "remove", "archive", "move")


def fingerprint(action: str, spec: str, document: dict) -> str:
    """Include the full ownership records, verification stamps and unfinished transactions."""
    if action not in ACTIONS or not isinstance(document, dict):
        raise ValueError("cannot identify the reviewed storage plan")
    payload = json.dumps([action, spec, document], sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def main() -> int:
    try:
        print(fingerprint(sys.argv[1], sys.argv[2], json.load(sys.stdin)))
    except (ValueError, OSError, IndexError):
        print("Could not read the storage plan. Check the files again.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
