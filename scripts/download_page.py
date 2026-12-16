#!/usr/bin/env python3
"""Models and disk space… → Download a model that has no recipe yet…: the
nodes it can go to, its plan from the command's own preview, and its outcome.

    python3 -m scripts.download_page nodes --files FILE
    python3 -m scripts.download_page locate --model ORG/NAME --commit COMMIT --host HOST --manifest FILE --files SCAN
        --node-id ID --expected-manifest ID
    python3 -m scripts.download_page plan --model ORG/NAME --ref REF --host HOST --node-id ID
            --files SCAN --preview FILE [--preview-rc N] (--out FACTS | --review FACTS) [--brief]
    python3 -m scripts.download_page recovery --selected KEY --action recover|discard
            --files SCAN --preview FILE --preview-rc N (--out FACTS | --review FACTS) [--brief]
    python3 -m scripts.download_page outcome --model ORG/NAME --commit COMMIT --host HOST
            --action download|reuse --rc N [--manifest FILE] [--kept] COMMAND...

The plan is what `./pulsar model acquire --model-id ORG/NAME --model-commit REF
--node SELECTOR --plan --json` answered: this module contacts nothing and decides
nothing about the files. The command refuses a second copy before it downloads
(a home on another node, or an archive that holds the files), and its refusal
is shown as it is. The menu takes the preview again directly before the run,
with the exact commit, and runs only when it still says what was approved: a
plan that kept files already there never becomes a download. `plan` prints the
screen and writes FACTS, one line of
ACTION, COMMIT, MANIFEST, SAVE (1 when the run saves the manifest) and the
choice's label, then the operation review, the scope digest, the machine ID
and the expected manifest ID (empty until a new download identifies it).
These fields are split by unit separators (0x1F) in the menu's temporary
directory. ACTION is `blocked` when nothing can run. --review checks
the facts before drawing the decision or passing the final check.

The manifest of the files (their list with sizes and hashes) is saved under
`.pulsar/manifests/ORG/` of the checkout, which Git ignores. A recipe written later
for the model takes it as its snapshot manifest, and `model remove` and `model
archive create` select the files with it while no recipe names them. A file
already there is kept, never replaced, and is used only when it names the
same model and commit; any other file there stops the plan.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import io
import json
from pathlib import Path
import re
import shlex
import sys
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from model_library.catalog_menu import clean  # noqa: E402
from model_library.file_inventory import OUTSIDE_MEMBERSHIP, _unread  # noqa: E402
from model_library.node_names import NodeNames  # noqa: E402
from model_library.integrity import verify_manifest  # noqa: E402
from model_library.render import short_size  # noqa: E402
from model_library.source import validate_source  # noqa: E402
from model_library.state import validate_home  # noqa: E402
from model_library.menu_review import fingerprint  # noqa: E402
from scripts.serve_plan import envelope_result, load_json  # noqa: E402
from scripts.terminal_format import MAX_WIDTH, MIN_WIDTH, TerminalWriter, terminal_width  # noqa: E402

TITLE = "Download a model that has no recipe yet"
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*")
REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")
COMMIT = re.compile(r"[0-9a-f]{40}")
# A no-break space keeps a size together when a sentence wraps; it prints as a space.
KEEP = " "


def manifest_path(repo_root: Path, model: str, commit: str) -> Path:
    """Where this menu saves the manifest of MODEL at COMMIT: a folder for the
    organization, then the model's name. Neither part can hold a slash, so two
    models never share a path. The name carries the commit's first 12 characters;
    a file already there is used only when it names this model and commit."""
    organization, name = model.split("/", 1)
    return Path(repo_root) / ".pulsar" / "manifests" / organization / f"{name}@{commit[:12]}.json"


def saved_manifest(path: Path, model: str, commit: str) -> tuple[str, str]:
    """Return absent, same or other, with the exact manifest ID on a match.

    Only a file the shared verifier accepts is `same`: the commands that take
    the file with --manifest refuse any other."""
    if not (path.exists() or path.is_symlink()):
        return "absent", ""
    try:
        document = verify_manifest(load_json(str(path)))
    except ValueError:
        return "other", ""
    if document["model_id"] == model and document["snapshot_revision"] == commit:
        return "same", document["manifest_id"]
    return "other", ""


def nodes(files: dict | None, saved: NodeNames | None = None) -> list[tuple[str, str, str]]:
    """Stable ID, command selector and label for each machine that answered the scan."""
    machines = [item for item in (files or {}).get("nodes") or []
                if isinstance(item, dict) and item.get("error") != OUTSIDE_MEMBERSHIP
                and isinstance(item.get("node_id"), str) and item["node_id"]
                and isinstance(item.get("hostname"), str) and item["hostname"]]
    # An unresponsive machine still participates in hostname resolution.
    hostnames = {item["node_id"]: item["hostname"] for item in machines}
    if len(hostnames) != len(machines):
        return []
    saved = saved or NodeNames()
    names = NodeNames({**(saved.hostnames or {}), **hostnames}, aliases=saved.aliases)
    found = []
    for item in machines:
        node = item["node_id"]
        if _unread(item) or clean(node) != node or not clean(item["hostname"]):
            continue
        selector = names.selector(node)
        host = clean(item["hostname"])
        label = host if selector == host else f"{host} [{node}]"
        found.append((node, selector, label))
    return found


def _preview_problem(document: dict, model: str, ref: str, commit: str, node: str) -> str | None:
    """Explain a mismatch separately from a missing or unreadable plan."""
    action = document.get("action")
    if document.get("kind") != "pulsar-acquisition-plan" or action not in ("download", "reuse"):
        return "its preview could not be read"
    if not COMMIT.fullmatch(commit) or (COMMIT.fullmatch(ref) and ref != commit):
        return "the preview did not confirm the requested commit"
    if not node or document.get("selected_node") != node:
        return "the preview did not confirm the selected machine"
    try:
        source = validate_source(document.get("source"))
    except ValueError:
        return "the preview did not include a valid file list"
    if document.get("model_id") != model or source["model_id"] != model or source["snapshot_revision"] != commit:
        return "the preview and its file list did not confirm the same model and commit"
    if action == "reuse":
        try:
            home = validate_home(document.get("home"))
        except ValueError:
            return "the preview did not identify the existing home"
        if home["node_id"] != node:
            return "the existing home is on a different machine"
    # A matching home normally skips the archive search. If a result is
    # present, it must describe this model and commit for either action.
    search = document.get("archive_search")
    if action == "download" or search is not None:
        if (not isinstance(search, dict) or search.get("archives") != []
                or search.get("state") not in ("searched", "unreadable", "not-configured")
                or search.get("model_id") != model or search.get("snapshot_revision") != commit):
            return "the archive search did not confirm this plan for the selected model and commit"
    return None


def plan(preview, rc: int, *, model: str, ref: str, host: str, node: str, repo_root: Path,
         width: int | None = None, brief: bool = False, form: bool = False) -> tuple[str, dict]:
    """Screen and the facts that must still match at execution, from a read-only preview."""
    output = io.StringIO()
    out = TerminalWriter(width=width, stream=output)
    if not brief and not form:
        out.emit(TITLE, role="heading")
        out.blank()
    facts = {"action": "blocked", "commit": "", "manifest": "", "save": 0, "label": "", "scope": "", "review": "",
             "node": "", "expected": ""}
    document, error = envelope_result(preview)
    if not isinstance(document, dict):
        document = {}
    commit = str(document.get("snapshot_revision") or "")
    action = document.get("action")
    reason = (error or {}).get("message") or (f"its preview exited {rc}" if rc else
                                              _preview_problem(document, model, ref, commit, node))
    if reason:
        reason = clean(reason)
        out.emit(f"{model} at {ref} was not downloaded to {host}: {reason}.".replace("..", "."),
                 "✗ ", "  ", prefix_role="fail")
        out.emit("Nothing was changed.", "  ", "  ")
        return output.getvalue().replace(KEEP, " "), facts
    files = document["source"]["files"]
    size = short_size(sum(item["size"] for item in files)).replace(" ", KEEP)
    amount = f"{len(files):,} files, {size}"
    what = f"{model} at commit {commit if form else commit[:12]}"
    saved = manifest_path(repo_root, model, commit)
    state, manifest_id = saved_manifest(saved, model, commit)
    if state == "other":
        # Never replaced, and never taken for this model's manifest.
        out.emit(f"{what} was not put on {host}: the file where this page saves its manifest exists and is not the "
                 "manifest of this model and commit. This page never replaces a file. Move this file away, then "
                 "choose this again:", "✗ ", "  ", prefix_role="fail")
        out.emit_command(shlex.quote(str(saved)), "  ", "    ")
        out.emit("Nothing was changed.", "  ", "  ")
        return output.getvalue().replace(KEEP, " "), facts
    kept = state == "same"
    facts["label"] = (f"Download {size.replace(KEEP, ' ')} to {host}" if action == "download" else
                      f"Keep the files found on {host}")
    if form and not brief:
        out.emit(f"Requested revision {ref}")
    if brief:
        if action == "download":
            out.emit(f"Download {what} to {host} ({amount}). Check every file.")
        else:
            out.emit(f"Check and keep {what} on {host}. Nothing is downloaded.")
        out.emit("Keep the existing manifest." if kept else "Save a new manifest.")
    else:
        out.emit("Pulsar will:")
        if action == "download":
            out.emit(f"Download {what} from Hugging Face to {host} ({amount}) and check the SHA-256 of every file. "
                     "The files become its home, the copy Pulsar keeps.", "  1. ", "     ")
        else:
            out.emit(f"Check the files of {what} that are already on {host} against the file list on Hugging Face "
                     "and keep them as its home, the copy Pulsar keeps. Nothing is downloaded.", "  1. ", "     ")
        if kept:
            out.emit("Leave the list of its files and their hashes (its manifest) as it is. This file exists and is "
                     "never replaced:", "  2. ", "     ")
        else:
            out.emit("Save the list of its files and their hashes (its manifest). A recipe written later for this "
                     "model starts from this file:", "  2. ", "     ")
        # A path on a line of its own is never broken inside, so it can be copied.
        out.emit_command(shlex.quote(str(saved)), "     ", "       ")
        out.blank()
    search = document.get("archive_search")
    if isinstance(search, dict) and search.get("state") == "searched":
        out.emit("The archive was searched and holds no copy of these files.")
    elif isinstance(search, dict) and search.get("state") == "unreadable":
        out.emit("The archive location could not be read in full, so whether it holds these files is unknown.",
                 "Not checked: ", "  ", prefix_role="warn")
    out.emit("Nothing is prepared for serving and nothing starts.")
    # The displayed amount is rounded. Bind approval to all source paths,
    # byte counts and object hashes, even if that amount does not change.
    # A fresh verification may change the timestamp without moving the files.
    home = ([document["home"][key] for key in ("snapshot_manifest_id", "hub_path", "path")]
            if action == "reuse" else None)
    archive = [search["state"], search.get("root")] if search is not None else None
    scope = [node, document["source"], manifest_id, home, archive]
    digest = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()
    facts.update(action=action, commit=commit, manifest=str(saved), save=0 if kept else 1, scope=digest,
                 review=fingerprint("acquire", "", document), node=node,
                 expected=home[0] if home else manifest_id)
    return output.getvalue().replace(KEEP, " "), facts


def outcome(*, model: str, commit: str, host: str, action: str, rc: int, manifest: str | None, kept: bool,
            command: list[str], width: int | None = None, form: bool = False) -> str:
    output = io.StringIO()
    out = TerminalWriter(width=width, stream=output)
    what = f"{model} at commit {commit if form else commit[:12]}"
    if rc == 0:
        out.emit(f"Done: {what} is on {host}" + (", downloaded and checked." if action == "download" else
                                                 "; nothing was downloaded."), "✓ ", "  ")
        if manifest:
            out.emit(f"Its manifest {'was already' if kept else 'is'} in this file:", "  ", "  ")
            out.emit_command(shlex.quote(manifest), "    ", "      ")
        if manifest and not form:
            out.blank()
            out.emit("No recipe uses these files yet, so this page cannot back them up or remove them. These "
                     "commands preview that:")
            chosen = shlex.quote(manifest)
            out.emit_command(f"./pulsar model archive create --manifest {chosen} --plan", "  ", "    ")
            out.emit_command(f"./pulsar model remove --manifest {chosen} --plan", "  ", "    ")
    elif form:
        event = "was interrupted" if rc == 3 or 128 < rc < 160 else "did not finish"
        out.emit(f"The download of {what} to {host} {event}. Its outcome is not confirmed. "
                 "Check model files before reviewing a new plan.", "✗ ", "  ", prefix_role="fail")
    elif rc in (3, 130) or 128 < rc < 160:
        out.emit(f"The download of {what} to {host} was interrupted. Its outcome is not confirmed; choose this "
                 "again to see what is there before any retry.", "✗ ", "  ", prefix_role="fail")
    else:
        out.emit(f"{what} was not put on {host}. The reason is above.", "✗ ", "  ", prefix_role="fail")
    out.blank()
    out.emit("Same as:")
    out.emit_command(" ".join(shlex.quote(part) for part in command), "  ", "    ")
    return output.getvalue().replace(KEEP, " ")


def complete_scan(scan: dict, names: NodeNames) -> bool:
    """Every current machine answered under its saved name and reported all home locations."""
    machines = scan.get("nodes")
    entries = scan.get("snapshots")
    if not isinstance(machines, list) or not isinstance(entries, list) or scan.get("issues"):
        return False
    seen = set()
    for item in machines:
        # The inventory keeps old records for machines that have left the cluster.
        if isinstance(item, dict) and item.get("error") == OUTSIDE_MEMBERSHIP:
            continue
        if (not isinstance(item, dict) or not isinstance(item.get("node_id"), str) or not item["node_id"]
                or not names.hostnames or names.hostnames.get(item["node_id"]) != item.get("hostname")
                or item["node_id"] in seen or item.get("status") != "observed" or item.get("issues") or _unread(item)):
            return False
        seen.add(item["node_id"])
        homes = [s for s in item.get("scopes") or [] if isinstance(s, dict) and s.get("kind") == "home"]
        if not homes or any(s.get("status") not in ("observed", "not-found") for s in homes):
            return False
    return len(seen) == len(names.order) and seen == set(names.order) and all(isinstance(e, dict) for e in entries)


def can_review(scan: dict, model: str, commit: str, node: str, manifest: str, names: NodeNames) -> bool:
    """Only rebuild a preview for the original destination after a fresh, complete file scan."""
    if not complete_scan(scan, names) or node not in names.order:
        return False
    for entry in scan["snapshots"]:
        if entry.get("model_id") != model or entry.get("model_commit") != commit:
            continue
        if manifest and entry.get("snapshot_manifest_id") != manifest:
            return False
        for location in entry.get("locations") or []:
            if not isinstance(location, dict):
                return False
            if location.get("kind") == "home" and location.get("state") != "missing":
                if location.get("node_id") != node or location.get("state") != "present":
                    return False
    return True


class UnfinishedDownload(NamedTuple):
    acquisition_id: str
    model: str
    commit: str
    node: str
    host: str
    mode: str

    @property
    def key(self) -> str:
        prefix = "download" if self.mode == "resume" else f"download:{self.mode}"
        return f"{prefix}:{self.acquisition_id}:{self.model}:{self.commit}:{self.node}"


def unfinished_downloads(scan: dict, names: NodeNames) -> list[UnfinishedDownload]:
    """Only a recorded download on its original machine can open recovery. Never use a path."""
    if not complete_scan(scan, names):
        return []
    labels = {node: host for node, _, host in nodes(scan, names)}
    found = []
    counts = Counter()
    for machine in scan["nodes"]:
        if machine.get("error") == OUTSIDE_MEMBERSHIP or machine.get("node_id") not in labels:
            continue
        node = machine["node_id"]
        for item in machine.get("unidentified") or []:
            if not isinstance(item, dict) or item.get("kind") != "incomplete" or item.get("preparation_spec_id"):
                continue
            record = item.get("acquisition")
            if not isinstance(record, dict):
                continue
            identity, model, commit = (record.get(key) for key in ("acquisition_id", "model_id", "snapshot_revision"))
            if not isinstance(identity, str) or not re.fullmatch("[0-9a-f]{32}", identity):
                continue
            counts[node, identity] += 1
            if (not isinstance(model, str) or not MODEL.fullmatch(model)
                    or not isinstance(commit, str) or not COMMIT.fullmatch(commit)
                    or not isinstance(record.get("phase"), str) or not record["phase"]):
                continue
            mode = "discard" if record["phase"] == "discarding" else "resume"
            if "cleanup_scope" in record or "stage_state" in record:
                if (mode != "discard" or record.get("cleanup_scope") != "record_only"
                        or record.get("stage_state") != "absent"):
                    continue
                mode = "record_only"
            found.append(UnfinishedDownload(identity, model, commit, node, labels[node], mode))
    return [row for row in found if counts[row.node, row.acquisition_id] == 1]


def recovery_plan(args, width: int) -> int:
    """Validate the preview against the selected scan row. The CLI rechecks the token under lock."""
    from scripts.models_page import files_document
    scan = files_document(args.files) or {}
    selected = next((row for row in unfinished_downloads(scan, NodeNames.saved(args.repo_root))
                     if row.key == args.selected), None)
    preview = load_json(args.preview)
    plan, error = envelope_result(preview)
    out = TerminalWriter(width=width)

    def blocked(reason):
        out.emit(clean(reason), "✗ ", "  ", prefix_role="fail")
        return 1

    if not selected:
        return blocked("The unfinished download could not be confirmed. Refresh model information.")
    if (args.preview_rc or not plan or preview.get("ok") is not True or "error" in preview
            or type(preview.get("schema_version")) is not int or preview["schema_version"] != 1):
        return blocked((error or {}).get("message") or "The download check failed. Refresh model information.")
    expected = {"kind": "pulsar-acquisition-recovery-plan", "action": args.action,
                "selected_node": selected.node, "acquisition_id": selected.acquisition_id,
                "model_id": selected.model, "snapshot_revision": selected.commit}
    record_only = selected.mode == "record_only"
    if record_only:
        expected.update(kind="pulsar-acquisition-record-cleanup-plan", cleanup_scope="record_only", stage_state="absent")
    elif "cleanup_scope" in plan or "stage_state" in plan:
        return blocked("The cleanup scope changed. Refresh model information.")
    if ((selected.mode != "resume" and args.action != "discard")
            or any(plan.get(key) != value for key, value in expected.items())):
        return blocked("The plan does not match the selected download and action. Refresh model information.")
    blockers = plan.get("blockers")
    if isinstance(blockers, list) and blockers:
        return blocked(" ".join(clean(item) for item in blockers))
    counters = ("verified_files", "missing_files", "invalid_files", "total_files",
                "verified_bytes", "download_bytes", "total_bytes", "available_bytes", "reserve_bytes")
    token = plan.get("review_token")
    discard = args.action == "discard"
    reclaim = plan.get("reclaimable_bytes", 0)
    if type(reclaim) is not int or reclaim < 0:
        return blocked("The cleanup estimate changed. Review the unfinished download again.")
    if record_only and any(plan.get(key) != 0 for key in
                           ("reclaimable_bytes", "verified_bytes", "verified_files", "invalid_files")):
        return blocked("The plan must remove only the acquisition record. Refresh model information.")
    if (blockers != [] or not isinstance(token, str) or not re.fullmatch("[0-9a-f]{64}", token)
            or any(type(plan.get(key)) is not int or plan[key] < 0 for key in counters)
            or sum(plan[key] for key in counters[:3]) != plan["total_files"]
            or plan["verified_bytes"] > plan["total_bytes"]
            or plan["download_bytes"] != (0 if discard else plan["total_bytes"] - plan["verified_bytes"])):
        return blocked("The download check returned an invalid plan. Refresh model information.")
    manifest = manifest_id = ""
    if not discard:
        path = manifest_path(args.repo_root, selected.model, selected.commit)
        state, manifest_id = saved_manifest(path, selected.model, selected.commit)
        if state == "other":
            return blocked(f"A different file exists at {path}. Pulsar will not replace it.")
        manifest = str(path)
    facts = "\x1f".join((token, manifest, manifest_id, selected.host)) + "\n"
    if args.out:
        Path(args.out).write_text(facts, encoding="utf-8")
    elif Path(args.review).read_text(encoding="utf-8") != facts:
        return blocked("The download or manifest changed. Review it again.")

    if record_only:
        out.emit(f"Finish cleanup for {selected.model} on {selected.host}", role="heading")
        out.emit(f"Commit {selected.commit}")
        out.emit(f"Acquisition ID {selected.acquisition_id}")
        out.emit("The staging directory is absent. Remove only the acquisition record. No model files will change.")
        if not args.brief:
            out.field("Files in the record", f"{plan['total_files']:,} ({short_size(plan['total_bytes'])})")
            out.emit("No download needed. Cleanup frees no model storage.")
        return 0
    verb = "Discard" if discard else "Resume"
    out.emit(f"{verb} {selected.model} on {selected.host}", role="heading")
    out.emit(f"Commit {selected.commit}")
    if discard:
        out.emit("Permanently delete only this unfinished download, including its verified files. "
                 "A later download must fetch those files again.")
    else:
        out.emit(f"Download {short_size(plan['download_bytes'])} from Hugging Face." if plan["download_bytes"]
                 else "No download needed.")
        out.emit("Keep verified files. Check all files before registration.")
        out.emit("Keep the existing manifest." if manifest_id else "Save a new manifest.")
    if not args.brief:
        out.emit(f"Download ID {selected.acquisition_id}")
        out.field("Files", f"{plan['total_files']:,} ({short_size(plan['total_bytes'])})")
        out.field("Verified", f"{plan['verified_files']:,} ({short_size(plan['verified_bytes'])})")
        out.field("Missing", f"{plan['missing_files']:,}")
        out.field("Invalid", f"{plan['invalid_files']:,}")
        if not discard:
            out.field("Available", short_size(plan["available_bytes"]))
            if reclaim:
                out.field("Cleanup estimate", short_size(reclaim))
            out.field("Reserve", short_size(plan["reserve_bytes"]))
            out.field("Manifest", manifest)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("nodes").add_argument("--files", required=True)
    recovery = sub.add_parser("recovery")
    recovery.add_argument("--selected", required=True)
    recovery.add_argument("--action", choices=("recover", "discard"), required=True)
    for name in ("plan", "outcome", "locate"):
        command = sub.add_parser(name)
        command.add_argument("--model", required=True)
        command.add_argument("--host", required=True)
    planner, result = sub.choices["plan"], sub.choices["outcome"]
    locate = sub.choices["locate"]
    locate.add_argument("--files", required=True)
    locate.add_argument("--commit", required=True)
    locate.add_argument("--manifest", required=True)
    locate.add_argument("--node-id", required=True)
    locate.add_argument("--expected-manifest", required=True)
    locate.add_argument("--recover", action="store_true")
    planner.add_argument("--form", action="store_true")
    planner.add_argument("--node-id", required=True)
    result.add_argument("--form", action="store_true")
    planner.add_argument("--ref", required=True)
    for command in (planner, recovery):
        command.add_argument("--preview", required=True)
        command.add_argument("--preview-rc", type=int, default=0)
        command.add_argument("--files", required=True)
        command.add_argument("--brief", action="store_true")
        review = command.add_mutually_exclusive_group(required=True)
        review.add_argument("--out")
        review.add_argument("--review")
    result.add_argument("--commit", required=True)
    result.add_argument("--action", choices=("download", "reuse"), required=True)
    result.add_argument("--rc", type=int, required=True)
    result.add_argument("--manifest")
    result.add_argument("--kept", action="store_true")
    result.add_argument("ran", nargs="+")
    for command in sub.choices.values():
        command.add_argument("--repo-root", type=Path, default=ROOT)
        command.add_argument("--width", type=int)
    args = parser.parse_args(argv)
    width = max(MIN_WIDTH, min(MAX_WIDTH, args.width or terminal_width()))
    if args.command == "recovery":
        return recovery_plan(args, width)
    if args.command == "nodes":
        from scripts.models_page import files_document
        for destination in nodes(files_document(args.files), NodeNames.saved(args.repo_root)):
            print(*destination, sep="\t")
        return 0
    if not MODEL.fullmatch(args.model):
        print("error: the model must be ORG/NAME", file=sys.stderr)
        return 2
    if args.command in ("plan", "locate"):
        from scripts.models_page import files_document
        scan = files_document(args.files) or {}
        saved = NodeNames.saved(args.repo_root)
        selected = [node for node, _, label in nodes(scan, saved) if node == args.node_id and label == args.host]
    if args.command == "locate":
        from scripts.models_page import model_key
        state, manifest = saved_manifest(Path(args.manifest), args.model, args.commit)
        if (state == "other" or selected != [args.node_id]
                or (args.expected_manifest and manifest and manifest != args.expected_manifest)):
            return 1
        if args.recover and not can_review(scan, args.model, args.commit, args.node_id,
                                           args.expected_manifest or manifest, saved):
            return 1
        found = [entry for entry in scan.get("snapshots") or [] if isinstance(entry, dict)
                 and entry.get("snapshot_manifest_id") == manifest and entry.get("model_id") == args.model
                 and entry.get("model_commit") == args.commit]
        if state == "same" and len(found) == 1 and any(
                loc.get("node_id") == args.node_id and loc.get("registered_home") and loc.get("state") == "present"
                for loc in found[0].get("locations") or [] if isinstance(loc, dict)):
            print(model_key(found[0]))
        elif args.recover:
            pending = [row for row in unfinished_downloads(scan, saved)
                       if (row.model, row.commit, row.node) == (args.model, args.commit, args.node_id)]
            if len(pending) > 1:
                return 1
            print(pending[0].key if pending else "review")
        else:
            return 1
        return 0
    if args.command == "plan":
        if not REF.fullmatch(args.ref):
            print("error: the commit, branch or tag has a character that is not allowed", file=sys.stderr)
            return 2
        screen, facts = plan(load_json(args.preview), args.preview_rc, model=args.model, ref=args.ref,
                             host=args.host, node=selected[0] if len(selected) == 1 else "", repo_root=args.repo_root,
                             width=width, brief=args.brief, form=args.form)
        fields = ("action", "commit", "manifest", "save", "label", "review", "scope", "node", "expected")
        line = "\x1f".join(str(facts[key]) for key in fields) + "\n"
        if args.out:
            Path(args.out).write_text(line, encoding="utf-8")
        elif facts["action"] == "blocked" or Path(args.review).read_text(encoding="utf-8") != line:
            print("The download plan changed. Review it again.", file=sys.stderr)
            return 1
        sys.stdout.write(screen)
        return 0
    sys.stdout.write(outcome(model=args.model, commit=args.commit, host=args.host, action=args.action, rc=args.rc,
                             manifest=args.manifest, kept=args.kept, command=args.ran, width=width, form=args.form))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
