"""Node-owned, file-level recovery for exact Hub downloads."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import uuid

from . import source
from .filesystem import require_serving_filesystem
from .integrity import StorageError, atomic_json, directory, file_at, metadata, read_json, verify_manifest
from .local import _protect_nested_storage, begin_staging, finish_staging, home_record, location
from .planning import storage_reserve
from .state import ensure_directory


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def paths(root, key):
    if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{32}", key):
        raise StorageError("invalid acquisition ID")
    return root / "pulsar-homes" / (".pending-" + key), root / ".pulsar-acquisitions" / (key + ".json")


def identity(path):
    with directory(path) as fd:
        return metadata(os.fstat(fd))[:2]


def snapshot(stage, inventory):
    return stage / "snapshots" / inventory["snapshot_revision"]


def save(path, record, phase, *, new=False, manifest_id=None):
    record.update(phase=phase, generation=uuid.uuid4().hex, verified_manifest_id=manifest_id)
    atomic_json(path, {"record": record, "digest": digest(record)}, replace=not new)


def begin(request, root):
    inventory = source.validate_source(request["source"])
    if request.get("manifest") is not None:
        source.compare_inventory_to_manifest(inventory, request["manifest"])
    folder = ensure_directory(root / ".pulsar-acquisitions")
    with directory(folder) as parent:
        info = os.fstat(parent)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise StorageError("acquisition records require a private, owned directory")
    stage = begin_staging(root / "pulsar-homes")
    key = stage.name.removeprefix(".pending-")
    _, path = paths(root, key)
    target = ensure_directory(snapshot(stage, inventory))
    record = dict(schema_version=1, kind="pulsar-acquisition", acquisition_id=key,
                  node_id=request["node_id"], stage=str(stage), stage_identity=identity(stage),
                  snapshot_identity=identity(target), source=inventory, manifest=request.get("manifest"))
    save(path, record, "created", new=True)
    return {"stage": str(stage), "path": str(target), "acquisition_id": key}


def snapshot_matches(stage, record):
    try:
        return identity(snapshot(stage, record["source"])) == record["snapshot_identity"]
    except StorageError as exc:
        # Only a previously confirmed discard may already have removed its snapshot.
        if record["phase"] == "discarding" and isinstance(exc.__cause__, FileNotFoundError):
            return True
        raise


def read_record(stage, path, node_id):
    """Validate the private record independently of any remaining staged files."""
    with directory(path.parent) as parent:
        folder = os.fstat(parent)
        if folder.st_uid != os.geteuid() or stat.S_IMODE(folder.st_mode) != 0o700:
            raise StorageError("acquisition records directory is not private")
        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise StorageError("acquisition record is not a private file")
        value = read_json(path)
        if metadata(os.stat(path.name, dir_fd=parent, follow_symlinks=False)) != metadata(info):
            raise StorageError("acquisition record changed")
    fields = {"schema_version", "kind", "acquisition_id", "node_id", "stage", "stage_identity",
              "snapshot_identity", "source", "manifest", "phase", "generation", "verified_manifest_id"}
    if (not isinstance(value, dict) or set(value) != {"record", "digest"}
            or not isinstance(value["record"], dict) or set(value["record"]) != fields
            or value["digest"] != digest(value["record"])):
        raise StorageError("invalid acquisition record")
    record = value["record"]
    inventory = source.validate_source(record["source"])
    if record["manifest"] is not None:
        source.compare_inventory_to_manifest(inventory, record["manifest"])
    if (type(record["schema_version"]) is not int or record["schema_version"] != 1
            or record["kind"] != "pulsar-acquisition"
            or not isinstance(record["generation"], str)
            or not re.fullmatch("[0-9a-f]{32}", record["generation"])
            or any(not isinstance(pair, list) or len(pair) != 2
                   or any(type(part) is not int or part < 0 for part in pair)
                   for pair in (record["stage_identity"], record["snapshot_identity"]))
            or (record["phase"] == "publishing" and record["verified_manifest_id"] is None)
            or (record["verified_manifest_id"] is not None and
                (not isinstance(record["verified_manifest_id"], str)
                 or not re.fullmatch("[0-9a-f]{64}", record["verified_manifest_id"])))
            or (record["phase"] not in ("publishing", "discarding") and record["verified_manifest_id"] is not None)
            or record["phase"] not in ("created", "downloading", "verifying", "publishing", "discarding")
            or record["node_id"] != node_id or record["acquisition_id"] != path.stem
            or record["stage"] != str(stage)):
        raise StorageError("acquisition record does not match the node or staging directories")
    return record, metadata(info)


def load(stage, path, node_id):
    source._stage(stage)
    record, _ = read_record(stage, path, node_id)
    if record["stage_identity"] != identity(stage) or not snapshot_matches(stage, record):
        raise StorageError("acquisition record does not match the node or staging directories")
    return record


def _summary(record):
    return dict(acquisition_id=record["acquisition_id"], phase=record["phase"],
                model_id=record["source"]["model_id"],
                snapshot_revision=record["source"]["snapshot_revision"])


def summary(stage, node_id):
    """An unrecorded stage remains visible but is never an action target."""
    try:
        expected, path = paths(stage.parents[1], stage.name.removeprefix(".pending-"))
        if expected == stage:
            return _summary(load(stage, path, node_id))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def absent_stage(stage):
    """Only a missing leaf under an open, observed home namespace proves absence."""
    with directory(stage.parent) as parent:
        try:
            os.stat(stage.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return metadata(os.fstat(parent))[:2]
    return None


def remaining_records(root, node_id, observed):
    """Report records whose stages were absent during discovery. Never follow links."""
    try:
        with directory(root / ".pulsar-acquisitions") as parent:
            folder = os.fstat(parent)
            if folder.st_uid != os.geteuid() or stat.S_IMODE(folder.st_mode) != 0o700:
                raise StorageError("acquisition records directory is not private")
            names = sorted(os.listdir(parent))
    except StorageError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            return []
        raise
    items = []
    for name in names:
        if not re.fullmatch(r"[0-9a-f]{32}\.json", name):
            continue
        stage, path = paths(root, name[:-5])
        if stage.name in observed:
            continue
        item = dict(path=str(stage), kind="home")
        try:
            record, _ = read_record(stage, path, node_id)
            namespace = absent_stage(stage)
            if namespace is None or namespace[0] != record["stage_identity"][0]:
                raise StorageError("stage or storage changed during discovery")
            if record["phase"] == "discarding":
                item.update(kind="incomplete", reason="staging folder absent after interrupted discard",
                            acquisition=dict(_summary(record), cleanup_scope="record_only", stage_state="absent"))
            else:
                item["reason"] = f"staging folder absent during {record['phase']}. Keep the acquisition record."
        except (OSError, ValueError, KeyError, TypeError):
            item["reason"] = "acquisition record or staging folder state unknown"
        items.append(item)
    return items


def tree(stage, record):
    """Bind the review to every entry, including private downloader scratch."""
    _protect_nested_storage(stage)
    base = snapshot(stage, record["source"]).relative_to(stage)
    files = {base / row["path"] for row in record["source"]["files"]}
    folders = {ancestor for name in files for ancestor in name.parents}
    folders.update((base / ".cache", Path(".download-cache")))
    scratch = [base / ".cache/huggingface", *(Path(".download-cache") / name
               for name in ("hub", "xet", "assets", "tmp"))]
    if record["verified_manifest_id"] and (stage / "manifest.json").exists():
        manifest = verify_manifest(read_json(stage / "manifest.json"))
        if manifest["manifest_id"] != record["verified_manifest_id"]:
            raise StorageError("unexpected staging manifest")
        files.add(Path("manifest.json"))
    entries = {}

    def visit(relative):
        with directory(stage / relative) as parent:
            entries[str(relative)] = metadata(os.fstat(parent))
            for name in sorted(os.listdir(parent)):
                item = relative / name
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if info.st_uid != os.geteuid():
                    raise StorageError("another user owns an acquisition entry")
                cache = any(prefix in item.parents for prefix in scratch)
                if stat.S_ISDIR(info.st_mode) and (cache or item in folders or item in scratch):
                    visit(item)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and (cache or item in files):
                    entries[str(item)] = metadata(info)
                else:
                    raise StorageError("unexpected or linked entry in acquisition staging")
    visit(Path("."))
    absent = record["phase"] == "discarding" and str(base) not in entries
    if (entries["."][:2] != record["stage_identity"]
            or (not absent and entries.get(str(base), [])[:2] != record["snapshot_identity"])):
        raise StorageError("staging directory was replaced")
    return entries


def check_writers(fd, entries):
    """Probe only the reviewed files. A Linux read lease excludes open writers."""
    for name, info in entries.items():
        if stat.S_ISREG(info[2]):
            with file_at(fd, name) as handle:
                if metadata(os.fstat(handle)) != info:
                    raise StorageError("a reviewed file changed")
                try:
                    fcntl.fcntl(handle, fcntl.F_SETLEASE, fcntl.F_RDLCK)
                    fcntl.fcntl(handle, fcntl.F_SETLEASE, fcntl.F_UNLCK)
                except BlockingIOError as exc:
                    raise StorageError("an acquisition file has an active writer") from exc
                except OSError as exc:
                    raise StorageError("cannot exclude active writers on this filesystem") from exc


def replacements(base, entries, invalid):
    """Use exactly the same paths for the space estimate and confirmed removal."""
    remove = {str(base / name) for name in invalid}
    if "manifest.json" in entries:
        remove.add("manifest.json")
    for name in entries:
        path = Path(name)
        if path.is_relative_to(".download-cache") or path.is_relative_to(base / ".cache/huggingface"):
            remove.add(name)
    return remove


def allocated(fd, entries, remove):
    total = 0
    for name in remove:
        if stat.S_ISREG(entries[name][2]):
            with file_at(fd, name) as handle:
                info = os.fstat(handle)
                if metadata(info) != entries[name]:
                    raise StorageError("file changed while estimating recoverable space")
                total += min(info.st_size, info.st_blocks * 512)
    return total


def review(request, stage, fd, record, entries):
    inventory = record["source"]
    base = snapshot(stage, inventory).relative_to(stage)
    expected = {row["path"]: row["sha256"] for row in (record["manifest"] or {}).get("files", [])}
    missing, invalid = [], []
    total = verified = 0
    for row in inventory["files"]:
        name = row["path"]
        relative = str(base / name)
        total += row["size"]
        if relative not in entries:
            missing.append(name)
            continue
        with file_at(fd, relative) as handle:
            if entries[relative][3] == row["size"]:
                sha, git = source.file_digests(handle, row["size"])
                if (sha == row.get("sha256", sha) == expected.get(name, sha)
                        and git == row.get("git_oid", git)):
                    verified += row["size"]
                    continue
            invalid.append(name)
    if tree(stage, record) != entries:
        raise StorageError("staging changed while checking retained files")
    check_writers(fd, entries)
    action = request["action"]
    remaining = total - verified if action == "recover" else 0
    usage = shutil.disk_usage(stage)
    remove = replacements(base, entries, invalid) if action == "recover" else set()
    reclaim = allocated(fd, entries, remove)
    reserve = storage_reserve(usage.total, request.get("reserve"))
    blockers = []
    if action == "recover":
        if record["phase"] == "discarding":
            blockers.append("discard already started; review discard again")
        if remaining + reserve > usage.free + reclaim:
            blockers.append("insufficient space for the remaining files and storage reserve")
        if any(name.startswith("-") or any(char in name for char in "*?[") for name in missing + invalid):
            blockers.append("hf cannot select these paths literally")
    result = dict(kind="pulsar-acquisition-recovery-plan", action=action,
                  acquisition_id=record["acquisition_id"], selected_node=record["node_id"],
                  model_id=inventory["model_id"], snapshot_revision=inventory["snapshot_revision"],
                  total_files=len(inventory["files"]), total_bytes=total, verified_bytes=verified,
                  verified_files=len(inventory["files"]) - len(missing) - len(invalid),
                  missing_files=len(missing), invalid_files=len(invalid), download_bytes=remaining,
                  available_bytes=usage.free, reserve_bytes=reserve, reclaimable_bytes=reclaim, blockers=blockers,
                  review_token=digest([action, record, entries, missing, invalid, reserve, reclaim]))
    return result, sorted(missing + invalid), remove


def remove_entries(stage, entries, selected):
    """Remove only reviewed entries. A new child prevents directory removal."""
    for name in sorted(selected, key=lambda key: len(Path(key).parts), reverse=True):
        path = stage / name
        with directory(path.parent) as parent:
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode) and metadata(info)[:3] == entries[name][:3]:
                os.rmdir(path.name, dir_fd=parent)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and metadata(info) == entries[name]:
                os.unlink(path.name, dir_fd=parent)
            else:
                raise StorageError("a reviewed entry changed before removal")


def run_downloader(fd, stage, inventory, names):
    target = snapshot(stage, inventory)
    prepared = (source.prepare_download(stage, inventory) if names is None
                else source.download_paths(stage, target))
    from .verification_process import run_download_adapter
    args = [inventory["model_id"], inventory["snapshot_revision"], prepared["snapshot_path"],
            prepared["cache_root"], "all" if names is None else "selected"]
    if run_download_adapter(fd, args, b"".join(os.fsencode(name) + b"\0" for name in names or ())):
        raise StorageError("hf download failed; inspect the unfinished acquisition with model files")


@contextmanager
def finalization(path):
    """Keep a lock across removal of the directory that holds the stage lock."""
    with directory(path.parent) as parent:
        try:
            fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise StorageError("acquisition cleanup already active. Preview again.") from exc
        yield parent


def _check_confirmation(request, plan):
    if request.get("review_token") != plan["review_token"] or request.get("confirmed") is not True:
        raise StorageError("acquisition review changed or confirmation missing. Preview again.")


def _record_info(record):
    return {"manifest": record["manifest"], "model_id": record["source"]["model_id"],
            "snapshot_revision": record["source"]["snapshot_revision"]}


def _finish_discard(parent, stage, path, store, record, stamp, namespace):
    from .node import destination_recorded
    if (destination_recorded(store, stage) or destination_recorded(store, path)
            or identity(path.parent) != metadata(os.fstat(parent))[:2]
            or read_record(stage, path, record["node_id"]) != (record, stamp)
            or absent_stage(stage) != namespace
            or metadata(os.stat(path.name, dir_fd=parent, follow_symlinks=False)) != stamp):
        raise StorageError("acquisition changed before cleanup. Inspect model files again.")
    os.unlink(path.name, dir_fd=parent)
    return dict(kind="pulsar-acquisition-discarded", acquisition_id=path.stem,
                selected_node=record["node_id"], model_id=record["source"]["model_id"],
                snapshot_revision=record["source"]["snapshot_revision"])


def cleanup_record(request, stage, path, store):
    from .node import destination_recorded
    if request["operation"] not in ("acquisition-record", "acquisition-transfer") or request.get("action") != "discard":
        raise StorageError("staging folder absent. Only a reviewed discard can finish cleanup.")
    with finalization(path) as parent:
        record, stamp = read_record(stage, path, request["node_id"])
        namespace = absent_stage(stage)
        if record["phase"] != "discarding" or namespace is None or namespace[0] != record["stage_identity"][0]:
            raise StorageError("cannot confirm interrupted discard on this storage")
        if destination_recorded(store, stage) or destination_recorded(store, path):
            raise StorageError("acquisition overlaps a prepared copy")
        if request["operation"] == "acquisition-record":
            return _record_info(record)
        inventory = record["source"]
        files = inventory["files"]
        usage = shutil.disk_usage(stage.parent)
        reserve = storage_reserve(usage.total, request.get("reserve"))
        scope = dict(cleanup_scope="record_only", stage_state="absent")
        token = digest(["discard", scope, record, stamp, namespace, metadata(os.fstat(parent))[:2], reserve])
        plan = dict(kind="pulsar-acquisition-record-cleanup-plan", action="discard", **scope,
                    acquisition_id=path.stem, selected_node=record["node_id"], model_id=inventory["model_id"],
                    snapshot_revision=inventory["snapshot_revision"], total_files=len(files),
                    total_bytes=sum(row["size"] for row in files), verified_bytes=0, verified_files=0,
                    missing_files=len(files), invalid_files=0, download_bytes=0, reclaimable_bytes=0,
                    available_bytes=usage.free, reserve_bytes=reserve, blockers=[], review_token=token)
        if request.get("plan") is True:
            return plan
        _check_confirmation(request, plan)
        return {**_finish_discard(parent, stage, path, store, record, stamp, namespace), **scope}


def operate(request, root, store):
    from .node import destination_recorded
    require_serving_filesystem(root)
    op = request["operation"]
    if op == "begin-source":
        return begin(request, root)
    stage, path = paths(root, request["acquisition_id"])
    if absent_stage(stage) is not None:
        return cleanup_record(request, stage, path, store)
    with directory(stage) as fd:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise StorageError("acquisition already has an active writer or review") from exc
        record = load(stage, path, request["node_id"])
        if (metadata(os.fstat(fd))[:2] != record["stage_identity"] or destination_recorded(store, stage)
                or destination_recorded(store, path)):
            raise StorageError("staging changed or overlaps a prepared copy")
        inventory = record["source"]
        if op == "acquisition-record":
            if record["phase"] == "discarding" and request.get("action") == "recover":
                raise StorageError("discard already started. Review discard again.")
            return _record_info(record)
        entries = tree(stage, record)
        if op == "acquisition-publish":
            manifest = verify_manifest(request["manifest"])
            if (record["phase"] != "publishing" or request["generation"] != record["generation"]
                    or manifest["manifest_id"] != record["verified_manifest_id"]):
                raise StorageError("verified acquisition changed before publication")
            destination = location(root, manifest)
            stamp = finish_staging(stage, destination, manifest)
            path.unlink()
            return {"home": home_record(manifest, record["node_id"], destination, stamp)}
        action = request["action"]
        if action != "discard" and inventory != source.validate_source(request["source"]):
            raise StorageError("upstream inventory differs from the recorded acquisition")
        names = None
        if action == "fresh":
            if record["phase"] != "created":
                raise StorageError("use an explicit recovery operation for this acquisition")
        elif action in ("recover", "discard"):
            plan, names, remove = review(request, stage, fd, record, entries)
            if request.get("plan") is True:
                return plan
            _check_confirmation(request, plan)
            if plan["blockers"]:
                raise StorageError(", ".join(plan["blockers"]))
            if load(stage, path, request["node_id"]) != record or tree(stage, record) != entries:
                raise StorageError("acquisition changed after review")
            if action == "discard":
                save(path, record, "discarding", manifest_id=record["verified_manifest_id"])
                remove_entries(stage, entries, entries.keys() - {"."})
                with finalization(path) as parent:
                    current, stamp = read_record(stage, path, request["node_id"])
                    if current != record:
                        raise StorageError("acquisition changed before final discard")
                    namespace = identity(stage.parent)
                    remove_entries(stage, entries, {"."})
                    return _finish_discard(parent, stage, path, store, record, stamp, namespace)
            remove_entries(stage, entries, remove)
            # Open descriptors and shared extents can delay actual reclamation.
            if shutil.disk_usage(stage).free < plan["download_bytes"] + plan["reserve_bytes"]:
                raise StorageError("insufficient free space after cleanup; preview again")
        else:
            raise StorageError("unknown acquisition action")
        save(path, record, "downloading")
        if names is None or names:
            run_downloader(fd, stage, inventory, names)
        if action == "fresh":
            print("[acquire 3/4] verifying SHA-256 of every downloaded file", file=sys.stderr, flush=True)
        save(path, record, "verifying")
        tree(stage, record)
        source.clean_download_metadata(stage, inventory)
        manifest = source.verify_download(snapshot(stage, inventory), inventory, record["manifest"])
        save(path, record, "publishing", manifest_id=manifest["manifest_id"])
        return {"manifest": manifest, "generation": record["generation"]}


def overlaps_acquisition(location, targets):
    for entry in (location, *location.get("bindings", [])):
        for field in ("hub_path", "path"):
            if entry.get(field):
                path = Path(entry[field])
                if any(path.is_relative_to(target) or target.is_relative_to(path) for target in targets):
                    return True
    return False


def select(document, node_id, key, action):
    """Only accept one recorded acquisition in an observed home namespace."""
    from .file_inventory import OUTSIDE_MEMBERSHIP
    departed = {node["node_id"] for node in document["nodes"] if node.get("error") == OUTSIDE_MEMBERSHIP}
    matches = [(node, item) for node in document["nodes"] for item in node["unidentified"]
               if node_id not in departed and node["node_id"] == node_id and item.get("kind") == "incomplete"
               and item.get("acquisition", {}).get("acquisition_id") == key]
    if len(matches) != 1:
        raise StorageError("no unique recorded acquisition on the selected node; inspect model files")
    node, item = matches[0]
    if (document.get("issues") or node["records"] != "observed" or node.get("issues") or node.get("container_error")
            or item.get("container_references") != [] or item.get("preparation_spec_id")):
        raise StorageError("cannot exclude use of this stage by a container or prepared copy")
    stage = Path(item["path"])
    if not stage.is_absolute() or ".." in stage.parts or len(stage.parents) < 2 or stage != paths(stage.parents[1], key)[0]:
        raise StorageError("invalid staging path")
    if any(other is not item and Path(other["path"]).name == stage.name for other in node["unidentified"]):
        raise StorageError("ambiguous acquisition ID. Inspect model files again.")
    info = item["acquisition"]
    if info["phase"] == "discarding" and action != "discard":
        raise StorageError("discard already started. Review discard again.")
    targets = [stage, paths(stage.parents[1], key)[1]]
    if "cleanup_scope" in info or "stage_state" in info:
        if (info.get("cleanup_scope") != "record_only" or info.get("stage_state") != "absent"
                or info["phase"] != "discarding" or action != "discard"):
            raise StorageError("invalid acquisition cleanup scope")
        homes = [scope for scope in node["scopes"] if scope["kind"] == "home"]
        if (node["status"] != "observed" or node.get("error")
                or not any(scope["path"] == str(stage.parent) and scope["status"] == "observed" for scope in homes)
                or any(scope["status"] not in ("observed", "not-found") for scope in homes)):
            raise StorageError("cannot inspect managed home storage")
    for row in document["snapshots"]:
        for location in row["locations"]:
            if location["node_id"] == node_id and overlaps_acquisition(location, targets):
                raise StorageError("another managed location references the acquisition")
            same = (row["model_id"], row["model_commit"]) == (info["model_id"], info["snapshot_revision"])
            if location["node_id"] in departed and not same and row["model_commit"]:
                continue
            if action == "recover" and location["kind"] == "home" and location["state"] == "unknown":
                raise StorageError("an existing home could not be checked")
            if (action == "recover" and location["kind"] == "home" and location["state"] != "missing"
                    and same):
                raise StorageError("a matching home already exists or cannot be checked")
    if action == "recover":
        for member in document["nodes"]:
            if member["node_id"] in departed:
                continue
            if (member["status"] != "observed" or member.get("issues")
                    or any(scope["kind"] == "home" and scope["status"] not in ("observed", "not-found")
                           for scope in member["scopes"])):
                raise StorageError("cannot inspect all managed homes")
    return str(stage.parents[1])
