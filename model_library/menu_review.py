"""Bind a menu decision to the storage plan the command must recompute under its lock."""
import hashlib
import json
import sys

ACTIONS = ("pin", "unpin", "purge", "remove", "archive", "move", "acquire", "register", "restore", "prepare", "adopt")


def _preparation(document: dict) -> dict:
    """Keep the commands, placement, locations and eligibility as disk usage changes."""
    if "snapshots" in document:
        return {**document, "snapshots": [_preparation(member) for member in document["snapshots"]]}
    # The planner checks each budget and their combined requirements before
    # execution. Free space and the derived limit can change between reads.
    budgets = {node: {key: values.get(key) for key in ("path", "total", "reserve")}
               for node, values in (document.get("budgets") or {}).items()}
    actions = []
    for item in document.get("actions") or []:
        if "source_view" in item:
            source = {k: v for k, v in item["source_view"].items() if k != "verified_at"}
            # After hashing a shared copy, this invocation can reuse its
            # verification stamp. Keep the manifest, paths and file metadata.
            stamp = source["verification"]
            if stamp.get("method") in ("sha256", "metadata"):
                source["verification"] = {k: v for k, v in stamp.items() if k != "method"}
            item = {**item, "source_view": source}
        actions.append(item)
    return {**document, "budgets": budgets, "actions": actions}


def preparation_member(plan: dict, name: str) -> dict:
    """Select one reviewed step after any preceding file sets have finished."""
    done = set()
    for member in plan["snapshots"]:
        manifest = member["snapshot_manifest_id"]
        if member["snapshot"] == name:
            if manifest in done:
                # Two names can select identical files. Once prepared, the
                # second name can only reuse those files on the same ranks.
                actions = [{"node_id": item["node_id"], "rank": item["rank"], "action": "reuse"}
                           for item in member["actions"]]
                return {**member, "actions": actions}
            return member
        done.add(manifest)
    raise ValueError("missing preparation step")


def fingerprint(action: str, spec: str, document: dict) -> str:
    """Include the full ownership records, verification stamps and unfinished transactions."""
    if action not in ACTIONS or not isinstance(document, dict):
        raise ValueError("cannot identify the reviewed storage plan")
    prefix = ""
    if action in ("register", "acquire"):
        action = "acquire"
        if document.get("action") == "reuse":
            # Checking an unregistered folder can give the same files a new
            # verification time. Keep paths, ownership and file stamps.
            def current(home):
                return {key: value for key, value in home.items() if key != "verified_at"}
            document = {**document, "home": current(document.get("home") or {})}
            if document.get("existing_homes"):
                document["existing_homes"] = [{**item, "home": current(item["home"])}
                                              for item in document["existing_homes"]]
            if spec:
                # Spec reuse is offline. A missing copy must stop before Hub lookup.
                prefix = "reuse:"
    if action in ("prepare", "adopt"):
        action = "prepare"
        document = _preparation(document)
        # A preview can include this same fingerprint for a direct Flare grant.
        document.pop("review_token", None)
    if action == "restore":
        # Disk usage can change between two reads. Preserve the distinction
        # between enough space, a shortfall and an unavailable estimate.
        size = document.get("total_bytes")
        available = (document.get("destination_space") or {}).get("available")
        capacity = None
        if type(available) is int and type(size) is int and available >= 0 and size >= 0:
            capacity = available >= size
        document = {**document, "destination_space": capacity}
    payload = json.dumps([action, spec, document], sort_keys=True, separators=(",", ":"), allow_nan=False)
    return prefix + hashlib.sha256(payload.encode()).hexdigest()


def main() -> int:
    try:
        document = json.load(sys.stdin)
        if sys.argv[1] == "prepare" and len(sys.argv) == 4:
            document = preparation_member(document, sys.argv[3])
        print(fingerprint(sys.argv[1], sys.argv[2], document))
    except (ValueError, OSError, IndexError, KeyError, TypeError, AttributeError):
        print("Could not read the storage plan. Check the files again.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
