#!/usr/bin/env python3
"""Models and disk space…: room on each node, the models on the cluster, and
the plans that free space, keep a model, back it up and check its archives.

    python3 -m scripts.models_page local [--selected KEY [--info]] --files FILE --catalog FILE
    python3 -m scripts.models_page page|choices --files FILE [--budget FILE] < CATALOG_JSON
    python3 -m scripts.models_page screen|options free|keep|backup|check --files FILE
            [--budget FILE] < CATALOG_JSON
    python3 -m scripts.models_page previews|compose --target TARGET --files FILE [--budget FILE]
            [--archive-first] [--preview NAME=FILE]... [--out PLAN] < CATALOG_JSON
    python3 -m scripts.models_page render --plan PLAN [--brief]
    python3 -m scripts.models_page steps|choices-of --plan PLAN
    python3 -m scripts.models_page command --plan PLAN --step I [--preview]
    python3 -m scripts.models_page check-step --plan PLAN --step I --preview-file FILE [--preview-rc N]
    python3 -m scripts.models_page outcome --plan PLAN --done N [--failed I --rc N] [--halted WHY]
            [--ran-step I]...

Every fact comes from the catalog's saved records, one model files scan
(`./pulsar model files --json`) and one storage budget (`./pulsar model budget
--json`), taken on entering the page and reused until a plan runs, and from the
manifest files saved under `.pulsar/manifests` of the checkout
(saved_manifests). Nothing here contacts a node; the menu
(scripts/models-menu.sh) runs every command.

The page's choices follow a model's life on the cluster in four groups
(page_groups). A choice whose label cannot say what it does carries a second
line (HINTS), and `choices` prints each as ACTION, its label and its card.

A home no recipe in the catalog uses (loose_homes) has no spec to select it:
its plans pass `--manifest FILE` with the saved file, are offered only while
that file is saved and verifies, and each step's own preview must name the
same manifest when its turn comes.

Sizes are what the commands would free: Purge's from the estimate the Model
files page uses (model_library.file_inventory purge_estimate), a home's from
its listed size, and each step's own `--plan --json` when it runs. A size that
is not known is said to be unknown, never zero. A node that did not answer
makes its files and room unknown, not absent, and nothing destructive is
offered while one does not answer: Purge, Remove home, Move home and Pin all
need every node.

A plan is an ordered list of steps, each with a sentence, the `./pulsar`
command it runs and its preview, approved once with the cursor on Cancel. When
a step's turn comes the menu runs its own preview again, and `check-step` says
whether it still does what the plan said (`same`, `skip`, `differs` or
`blocked`). No plan unpins on its own, deletes an archive, deletes files no
record names, or moves a home unless the operator chose that move.

Record model files found on the nodes… (`compose --target find`) is one
plan from the same scan: a step per home folder no record names, through
Download's own reuse (it holds only if `model acquire … --plan --json` answers
`reuse`), then a step per recipe whose prepared copies no record names, through
`model prepare … --adopt-unrecorded`, the only menu step that passes that flag
(D7). What neither can record is listed with why and what gets the model back.
"""
from __future__ import annotations

import argparse
import copy
import io
import json
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from model_library.catalog import age_seconds, age_text, record_age  # noqa: E402
from model_library.catalog_menu import (ARCHIVE_LOCATION, _plan_actions, _plan_document, clean,  # noqa: E402
                                        copy_route_sentences, members, plan_blocked, plan_effect, plan_summary)
from model_library import menu_review  # noqa: E402
from model_library.file_inventory import id_width  # noqa: E402
from model_library.node_names import NodeNames, machine_label  # noqa: E402
from model_library.render import can_still_copy, short_size  # noqa: E402
from scripts import archive_restore  # noqa: E402
from scripts.serve_plan import _facts, _list, envelope_result, load_json, shown  # noqa: E402
from scripts.terminal_format import MAX_WIDTH, MIN_WIDTH, TerminalWriter, terminal_width  # noqa: E402

PLAN_KIND = "pulsar-storage-plan"
DOWNLOAD_LABEL = "Download a model that has no recipe yet…"
READY_LABEL = "Get a model with a recipe ready to serve…"
KEEP_LABEL = "Keep a model on the cluster…"
BACKUP_LABEL = "Back up a model to the archive…"
CHECK_LABEL = "Check the archive copies…"
FIND_LABEL = "Record model files found on the nodes…"
MOVE_LABEL = "Move a model to another node…"
# What a choice does, where its label cannot say it: a second line under the label, in lower case
# with no full stop, at most 40 characters so that it stays one line at 44 columns. It names what
# the operator sees and does, never a low-level noun (tests/test_cluster_menu.FORBIDDEN).
HINTS = {"download": "files and hashes only, to one node",
         "ready": "files, copies and image; nothing starts",
         "move": "copies, checks, then frees the old node",
         "keep": "Free up space never removes it",
         "check": "compares hashes; changes nothing",
         "free": "remove a model's files or move them",
         "find": "files Pulsar has no record of"}
LABEL_WIDTH = 10
# A no-break space keeps a size together when a sentence wraps; it prints as a space.
KEEP = "\u00a0"

# The words this page prints about a node or a model. Each has a row under
# Catalog labels in docs/OPERATIONS.md (Models: …); tests/test_help.py checks it.
STATUS_WORDS = {
    "free": "free",
    "room": "room for",
    "past-reserve": "past its reserve",
    "room-unknown": "not checked, so its files and room are unknown",
    "home-on": "home on",
    "home-copy": "(also its copy there)",
    "copies-on": "copies on",
    "no-copies": "no copies on serving nodes",
    "files-missing": "files not found on",
    "files-unknown": "files could not be checked on",
    "kept": "kept",
    "not-kept": "not kept",
    "archived": "archived,",
    "no-archive": "no archive recorded",
    "archive-unverified": "archive seen, not verified",
    "partly-archived": "partly archived",
    "in-use": "in use by a container",
    "unused": "no recipe in this catalog uses these files",
    "size-unknown": "size unknown",
}
BACKUPS_NEED = "Backups need the archive location: Cluster… → Settings…"
# What the page's words mean, said once under the list (rule 3: in place).
EXPLAIN = "Home: the copy Pulsar keeps; copies: what serving nodes load; kept: never offered by Free up space…"


def _kept(text: str) -> str:
    return text.replace(" ", KEEP)


def _size(value: Any) -> str:
    if type(value) is int and value == 0:
        return _kept("0 bytes")
    return _kept(short_size(value)) if type(value) is int and value > 0 else STATUS_WORDS["size-unknown"]


def _sum(values: list) -> int | None:
    return sum(values) if values and all(type(value) is int for value in values) else None


def _count(number: int, one: str, many: str | None = None) -> str:
    return f"{number} {one if number == 1 else (many or one + 's')}"


def recipe_names(cluster: "Cluster", specs) -> str:
    """SPECS for people: each catalog recipe by its name, then the recipes
    outside this catalog counted once ("a recipe outside this catalog", "5
    recipes outside this catalog"), joined as a list."""
    specs = list(dict.fromkeys(specs))
    named = [cluster.name(spec) for spec in specs if spec in cluster.catalog]
    outside = len(specs) - len(named)
    if outside:
        named.append("a recipe outside this catalog" if outside == 1 else
                     f"{outside} recipes outside this catalog")
    return _list(named)


# ---------------------------------------------------------------------------
# What one files scan, one storage budget and the catalog say
# ---------------------------------------------------------------------------

def files_document(path: str | None) -> dict | None:
    """The model files scan (an envelope or a bare document), or None when unreadable."""
    document, _ = envelope_result(load_json(path))
    if not isinstance(document, dict) or document.get("kind") != "pulsar-model-file-inventory":
        return None
    return document


def budget_observation(path: str | None) -> tuple[list[dict] | None, str | None]:
    """Nodes and optional check time from the menu's budget report or a CLI response."""
    document, _ = envelope_result(load_json(path))
    if not isinstance(document, dict) or document.get("kind") != "pulsar-storage-budget":
        return None, None
    nodes = document.get("nodes")
    if not isinstance(nodes, list):
        return None, None
    return [node for node in nodes if isinstance(node, dict)], document.get("observed_at")


def saved_manifests(repo_root: Path, entries: dict[str, dict] | None = None) -> dict[str, str]:
    """The manifest files saved under `.pulsar/manifests` of the checkout, by manifest ID.

    Download a model that has no recipe yet… saves them there. Only a file the shared verifier
    accepts counts: the commands that take the file with --manifest refuse any other. Of two files
    with the same manifest, the first by path is used."""
    from model_library.integrity import verify_manifest
    folder = Path(repo_root) / ".pulsar" / "manifests"
    found: dict[str, str] = {}
    try:
        paths = sorted(folder.rglob("*.json")) if folder.is_dir() else []
    except OSError:
        return found
    for path in paths:
        try:
            document = verify_manifest(load_json(str(path)))
        except (ValueError, OSError, TypeError, KeyError):
            continue
        if entries is not None:
            entry = entries.get(document["manifest_id"])
            if (not entry or document["model_id"] != entry.get("model_id")
                    or document["snapshot_revision"] != entry.get("model_commit")):
                continue
        found.setdefault(document["manifest_id"], str(path))
    return found


class Cluster:
    """The catalog joined to one files scan and one storage budget. SAVED is saved_manifests: with
    its file, the commands can select a home that no recipe in the catalog uses."""

    def __init__(self, entries: list[dict], files: dict, budget: list[dict] | None, *,
                 names: NodeNames | None = None, archive_location: str = "not-configured", now=None,
                 pairs: list[tuple[str, str]] = (), topology_id: str | None = None,
                 saved: dict[str, str] | None = None, budget_checked_at: str | None = None,
                 archive_root: str | None = None):
        self.caller = ""
        self.saved = dict(saved or {})
        from model_library.file_inventory import _unread
        # A saved ring's neighbouring pairs (serve_plan.ring_pairs) and the saved
        # cluster's topology_id: with them, readiness names a ring's placements.
        self.pairs, self.topology_id = list(pairs), topology_id
        # Historical specs can depend on originals, but cannot select storage operations.
        self.all_catalog = {row["spec_id"]: row for row in entries}
        self.entries = [row for row in entries if not row.get("historical")]
        self.catalog = {row["spec_id"]: row for row in self.entries}
        self.files = files
        self.budget_checked_at = budget_checked_at
        self.nodes = [node for node in files.get("nodes") or [] if isinstance(node, dict)]
        self.snapshots = [entry for entry in files.get("snapshots") or [] if isinstance(entry, dict)]
        self.by_manifest = {entry["snapshot_manifest_id"]: entry for entry in self.snapshots}
        self.budget = {item.get("node_id"): item for item in budget or []} if budget is not None else None
        self.names = names or NodeNames()
        self.archive_location = archive_location
        self.archive_root = archive_root
        self.now = now
        self.unread = [node["node_id"] for node in self.nodes if _unread(node)]
        self.facts = _facts(self.entries)

    # -- names ----------------------------------------------------------------

    def action(self, label: str) -> str:
        """Name the choice visible from this menu, preserving the standalone wording."""
        if not self.caller:
            return label
        return {
            "Look again": "Refresh storage information" if self.caller == "storage" else "Refresh model information",
            DOWNLOAD_LABEL: "Models… → Download a model without a recipe…",
            READY_LABEL: "Models… → Browse catalog… → Prepare without starting",
            FIND_LABEL: "Models… → Register existing model files…",
            CHECK_LABEL: "Verify backups…",
            BACKUP_LABEL: "Back up a model…",
            MOVE_LABEL: "Move model files…",
        }.get(label, label)

    def verify_label(self, name: str, *, single: bool = False) -> str:
        if self.caller:
            return f"Verify backup of {name}" if single else f"Verify backups of {name}"
        return f"Check the archive of {name}" if single else f"Check the archives of {name}"

    def hostname(self, node_id: str | None) -> str:
        for node in self.nodes:
            if node.get("node_id") == node_id and node.get("hostname"):
                return clean(node["hostname"])
        if not node_id:
            return "an unknown node"
        return (self.names.hostnames or {}).get(node_id) or self.names(node_id)

    def host(self, node_id: str | None) -> str:
        host = self.hostname(node_id)
        if not node_id:
            return host
        hosts = dict(self.names.hostnames or {})
        hosts.update({node["node_id"]: clean(node["hostname"]) for node in self.nodes
                      if node.get("node_id") and node.get("hostname")})
        return machine_label(node_id, host, hosts)

    def current_machine(self, node_id: str) -> bool:
        """A cached scan can predate a rename, a reassigned name or a membership change."""
        from model_library.file_inventory import OUTSIDE_MEMBERSHIP
        hostname = (self.names.hostnames or {}).get(node_id)
        seen = [item for item in self.nodes if item.get("node_id") == node_id]
        return bool(hostname and self.names.order.count(node_id) == 1 and len(seen) == 1
                    and seen[0].get("error") != OUTSIDE_MEMBERSHIP and node_id not in self.unread
                    and seen[0].get("hostname") == hostname)

    def hosts(self, node_ids) -> str:
        return _list([self.host(node) for node in self.ordered(node_ids)])

    def ordered(self, node_ids) -> list[str]:
        order = [node["node_id"] for node in self.nodes]
        return sorted(dict.fromkeys(node_ids), key=lambda node: order.index(node) if node in order else len(order))

    def name(self, spec: str) -> str:
        """A recipe by its model name and, where recipes of one model differ, by what differs."""
        row = self.catalog[spec]
        facts = self.facts.get(spec) or []
        return clean(row["model_id"]) + (f" ({' · '.join(facts)})" if facts else "")

    def model_name(self, specs) -> str:
        """Several recipes' files by their model's name, or a recipe's name when it is the only
        one of its model."""
        specs = list(specs)
        models = {clean(self.catalog[spec]["model_id"]) for spec in specs}
        if len(specs) == 1:
            return self.name(specs[0])
        return next(iter(models)) if len(models) == 1 else _list(sorted(models))

    # -- one recipe's files ----------------------------------------------------

    def manifests(self, spec: str) -> dict:
        """Each required snapshot's manifest id, by its name (None for schema 2)."""
        return {name: member.get("snapshot_manifest_id") for name, member in members(self.catalog[spec]).items()}

    def file_sets(self, spec: str) -> dict:
        """One command selector per manifest, retaining every role that uses the files."""
        groups = {}
        for role, manifest in self.manifests(spec).items():
            groups.setdefault(manifest or (role,), []).append(role)
        for roles in groups.values():
            roles.sort(key=lambda role: (role != "target", role))
        return {roles[0]: roles for roles in groups.values()}

    def entry(self, manifest: str | None) -> dict | None:
        return self.by_manifest.get(manifest) if manifest else None

    def homes(self, spec: str) -> dict:
        """Each required snapshot's home location in the scan, by its name; None when it has none."""
        found = {}
        for name, manifest in self.manifests(spec).items():
            entry = self.entry(manifest)
            found[name] = next((location for location in (entry or {}).get("locations") or []
                                if location.get("registered_home")), None)
        return found

    def bound(self, spec: str) -> list[tuple[dict, dict]]:
        """(entry, location) for every location in the scan that SPEC's records bind."""
        return [(entry, location) for entry in self.snapshots for location in entry.get("locations") or []
                if any(binding.get("spec_id") == spec for binding in location.get("bindings") or [])]

    def copies(self, spec: str) -> list[str]:
        """Nodes holding a copy SPEC serves from, the home itself included when it doubles as one."""
        return self.ordered(location["node_id"] for _, location in self.bound(spec))

    def unfinished(self, spec: str) -> list[dict]:
        from model_library.file_inventory import _unfinished
        return _unfinished(self.nodes, spec)

    def snapshot_size(self, spec: str, name) -> int | None:
        """One required snapshot's listed size, from the scan."""
        return (self.entry(self.manifests(spec).get(name)) or {}).get("payload_bytes")

    def size(self, spec: str) -> int | None:
        """The listed size of every required snapshot, once."""
        manifests = set(self.manifests(spec).values())
        return _sum([(self.entry(manifest) or {}).get("payload_bytes") for manifest in manifests])

    def on_cluster(self, spec: str) -> bool:
        return bool(any(self.homes(spec).values()) or self.bound(spec) or self.unfinished(spec))

    def kept(self, spec: str) -> tuple[list[str], list[str]]:
        """(nodes where SPEC's copies are pinned, nodes where they are not), from observed records only."""
        pinned, loose = [], []
        for _, location in self.bound(spec):
            own = [binding for binding in location.get("bindings") or [] if binding.get("spec_id") == spec]
            if not location.get("bindings_observed"):
                continue
            (pinned if any(binding.get("pinned") for binding in own) else loose).append(location["node_id"])
        return self.ordered(pinned), self.ordered(loose)

    def backup_age(self, record, manifest: str) -> int | None:
        """Only a dated receipt for these files can establish a verified backup."""
        if (not manifest or not isinstance(record, dict) or record.get("verified") is not True
                or record.get("snapshot_manifest_id") != manifest
                or (self.archive_root is not None and (not self.archive_root or record.get("root") != self.archive_root))):
            return None
        return record_age(record, self.now)

    def archives(self, spec: str) -> dict:
        """Keep a newer check that contradicts a receipt, as the catalog does."""
        from model_library.catalog import archive_fact
        row = self.catalog[spec]
        facts = {}
        for name, member in members(row).items():
            manifest = member.get("snapshot_manifest_id")
            record = (self.entry(manifest) or {}).get("archive")
            # A scan can see a different receipt from the earlier catalog read.
            # A bad receipt must not fall back to an older claim of verification.
            if record is None:
                record = member.get("archive")
            age = self.backup_age(record, manifest)
            observation = row if name is None else member.get("observation") or {}
            state = observation.get("archive_state", "unknown")
            if age is None:
                record = None
                if state == "verified":
                    state = "unknown"
            kind, age, _ = archive_fact(state, row.get("observation_age_seconds"), record, age,
                                        checked=bool(row.get("checked_at") and observation))
            facts[name] = kind, age
        return facts

    def archive_words(self, spec: str) -> str:
        facts = self.archives(spec)
        kinds = [kind for kind, _ in facts.values()]
        if all(kind == "verified" for kind in kinds):
            ages = [age for _, age in facts.values()]
            age = None if None in ages else max(ages)
            return f"{STATUS_WORDS['archived']} verified {age_text(age) if age is not None else '(age unknown)'}"
        if any(kind == "verified" for kind in kinds):
            return STATUS_WORDS["partly-archived"]
        if any(kind == "present" for kind in kinds):
            return STATUS_WORDS["archive-unverified"]
        return STATUS_WORDS["no-archive"]

    def readiness(self, spec: str) -> str:
        """What the page says of SPEC's readiness: Serve a model…'s phrase (saved_readiness), except
        that file readiness comes from the last saved check, which the scan does not repeat.
        Where the scan, which is newer, did not find a home or a copy the records name for SPEC, or
        could not check one, the page says that instead. An unchanged readiness phrase carries the
        saved check's own age, as in Serve a model…, since the page's first line gives only the
        scan's. A record on a node outside confirmed membership does not count: no scan reads that
        node, and Start does not use it."""
        from model_library.file_inventory import OUTSIDE_MEMBERSHIP
        from scripts.serve_plan import READINESS
        phrase = self.saved_readiness(spec)
        # Both readiness claims rest on the last saved file check.
        if not phrase.startswith((READINESS["ready"], READINESS["flare-files"])):
            return phrase
        outside = {node["node_id"] for node in self.nodes if node.get("error") == OUTSIDE_MEMBERSHIP}
        locations = [location for location in self.homes(spec).values() if location]
        locations += [location for _, location in self.bound(spec)]
        locations = [location for location in locations if location["node_id"] not in outside]
        missing = [location["node_id"] for location in locations if location.get("state") == "missing"]
        unknown = [location["node_id"] for location in locations if location.get("state") not in ("present", "missing")]
        if missing:
            return f"{STATUS_WORDS['files-missing']} {self.hosts(missing)}"
        if unknown:
            return f"{STATUS_WORDS['files-unknown']} {self.hosts(unknown)}"
        return phrase

    def saved_readiness(self, spec: str) -> str:
        """Serve a model…'s readiness phrase, from saved records, with the scan's sizes."""
        from scripts.serve_plan import readiness
        sizes = {name: (self.entry(manifest) or {}).get("payload_bytes")
                 for name, manifest in self.manifests(spec).items()}
        ring = {"host": self.host, "pairs": self.pairs, "topology_id": self.topology_id} if self.names.ring else {}
        return readiness(self.catalog[spec], order=self.names.order, archive_location=self.archive_location,
                         sizes=sizes, service=None, ring=self.names.ring, archives=self.archives(spec),
                         topology=self.names.topology, **ring)

    # -- containers that use files --------------------------------------------

    def users(self, locations: list[dict]) -> list[dict]:
        """Each container that mounts LOCATIONS: who started it, its name and node."""
        from model_library.planning import CONF_LABEL, MANAGED_LABEL, SELECTED_SPEC_LABEL, SPEC_LABEL
        found = []
        for location in locations:
            for container in location.get("container_references") or []:
                labels = container.get("labels") if isinstance(container.get("labels"), dict) else {}
                managed = labels.get(MANAGED_LABEL) == "true"
                owner = (labels.get(SELECTED_SPEC_LABEL) or labels.get(CONF_LABEL) or labels.get(SPEC_LABEL)
                         if managed else None)
                item = {"node": location["node_id"], "owner": owner, "managed": managed,
                        "name": clean(container.get("name") or str(container.get("id") or "")[:12] or "unnamed")}
                if item not in found:
                    found.append(item)
        return found


# ---------------------------------------------------------------------------
# Homes that no recipe in the catalog uses
# ---------------------------------------------------------------------------

NO_MANIFEST = "their manifest, the list of the files and their hashes, is not saved in this checkout"
SAVE_MANIFEST = (f"{DOWNLOAD_LABEL} saves it: choose it for the same model, commit and node; it keeps the files "
                 "there and downloads nothing.")


def save_manifest_hint(cluster: Cluster) -> str:
    if not cluster.caller:
        return SAVE_MANIFEST
    return (f"{cluster.action(DOWNLOAD_LABEL)} saves it. Choose the same model, commit and node. "
            "Pulsar keeps the files there and downloads nothing.")


def _model(entry: dict) -> str:
    return f"{clean(entry.get('model_id') or 'Unknown model')} @ {str(entry.get('model_commit') or '?')[:8]}"


def model_key(entry: dict) -> str:
    """Keep the same files selected across a rescan, even if the list changes order."""
    return ":".join(clean(entry.get(key) or "") for key in ("snapshot_manifest_id", "model_commit", "model_id"))


def model_recipes(cluster: Cluster, entry: dict, *, include_historical: bool = False) -> dict[str, list[str]] | None:
    """Cross-check both documents. None means inconsistent evidence, not a recipe-free model."""
    manifest = entry["snapshot_manifest_id"]
    if not entry.get("model_commit") or not entry.get("model_id"):
        return None
    matches: dict[str, list[str]] = {}
    catalog = cluster.all_catalog if include_historical else cluster.catalog
    for spec, row in catalog.items():
        for name, member in members(row).items():
            if member.get("snapshot_manifest_id") != manifest:
                continue
            if member.get("model_id") != entry["model_id"] or member.get("model_commit") != entry["model_commit"]:
                return None
            matches.setdefault(spec, []).append(name or "target")
    recorded = {(item.get("spec_id"), item.get("snapshot") or "target", item.get("model_id"))
                for item in entry.get("catalog_specs") or []}
    if recorded != {(spec, name, entry["model_id"]) for spec, names in matches.items() for name in names}:
        return None
    return matches


def local_title(entry: dict, length: int) -> str:
    return f"{_model(entry)} · files {entry['snapshot_manifest_id'][:length]}"


def local_models(cluster: Cluster) -> list[tuple[str, str]]:
    """One choice per file set. The same model revision may have several manifests."""
    rows = []
    length = id_width(cluster.by_manifest, minimum=8)
    for entry in cluster.snapshots:
        locations = entry.get("locations") or []
        if not locations:
            continue
        manifest = entry["snapshot_manifest_id"]
        facts = [local_title(entry, length)]
        originals = [loc["node_id"] for loc in locations if loc.get("registered_home") and loc.get("state") == "present"]
        copies = [loc["node_id"] for loc in locations if loc.get("bindings") and loc.get("state") == "present"]
        if originals:
            facts.append("Original files on " + cluster.hosts(originals))
        if copies:
            facts.append("Serving copies on " + cluster.hosts(copies))
        if any(loc.get("state") != "present" for loc in locations):
            facts.append("Some locations are missing or unknown")
        if not originals and not copies:
            facts.append("No registered files confirmed")
        specs = model_recipes(cluster, entry)
        if specs is None:
            facts.append("File identity not confirmed")
        elif not specs:
            facts.append("No catalog recipe")
        record = entry.get("archive") or {}
        age = cluster.backup_age(record, manifest)
        if cluster.archive_root and age is not None:
            # The file scan can see a newer receipt than the catalog.
            facts.append("Backup last verified " + age_text(age))
        rows.append((model_key(entry), "\x1f  ".join(facts)))
    return rows


MODEL_ACTIONS = {
    "info": "Files and locations", "catalog": "Open in catalog…", "serve": "Serve model…",
    "ready": "Prepare without starting…", "move": "Move files…", "keep": "Protect serving copies…",
    "unkeep": "Remove protection…", "backup": "Create backup…", "check": "Verify backup",
    "free": "Free up space…",
}


def local_targets(cluster: Cluster, entry: dict) -> dict[str, list[tuple[str, str]]]:
    """Each choice selects an existing planner. Only exact file and recipe identities can reach it."""
    from model_library.catalog_menu import guided_recipe
    manifest = entry["snapshot_manifest_id"]
    specs = model_recipes(cluster, entry)
    targets = {"info": [(manifest, MODEL_ACTIONS["info"])]}
    if specs is None or (not specs and manifest not in cluster.saved):
        return targets
    if not any(loc.get("registered_home") or loc.get("bindings") for loc in entry["locations"]):
        return targets
    length = id_width(specs, minimum=8)
    choices = {spec: f"{cluster.name(spec)} · {spec[:length]} · {', '.join(specs[spec])}" for spec in sorted(specs)}
    if choices:
        targets["catalog"] = list(choices.items())
        guided = [(spec, label) for spec, label in choices.items() if guided_recipe(cluster.catalog[spec])]
        if guided:
            targets["serve"] = targets["ready"] = guided
    if "pick:" + manifest in dict(move_page_options(cluster)[0]):
        targets["move"] = [(manifest, MODEL_ACTIONS["move"])]
    available = []
    if not cluster.unread:
        available.extend(keep_options(cluster)[0])
    # A receipt can outlive the setting. Offer the editor for either
    # operation and rebuild these choices at the effective location.
    available.extend(backup_options(cluster)[0])
    available.extend(check_options(cluster)[0])
    for target, label in available:
        kind, _, identity = target.partition(":")
        if kind in ("backup-files", "check-files") and identity == manifest and not specs:
            targets[kind.removesuffix("-files")] = [(target, label)]
        elif identity in choices:
            targets.setdefault(kind, []).append((target, choices[identity]))
    for item in free_options(cluster)[0]:
        target = item["target"]
        kind, _, identity = target.partition(":")
        if kind == "files" and identity == manifest and not specs:
            targets.setdefault("free", []).append((target, item["label"]))
        elif kind in ("purge", "clear", "cluster") and identity in choices:
            # Storage groups equivalent whole-model removals. Here the operator
            # chooses the recipe, including when several use exactly the same sets.
            applicable = [identity]
            if kind == "cluster":
                files = set(cluster.manifests(identity).values())
                applicable = [spec for spec in choices if set(cluster.manifests(spec).values()) == files]
            for spec in applicable:
                targets.setdefault("free", []).append((f"{kind}:{spec}", f"{item['label']} · {spec[:length]}"))
    return targets


def local_menu(cluster: Cluster, selected: str | None, *, info: bool, width: int) -> None:
    """The local list, one model's choices or its detailed inventory. Read only this capture."""
    if not selected:
        age = age_seconds(cluster.files.get("observed_at"), cluster.now)
        print("note\tFile information " + (age_text(age) if age is not None else "of unknown age"))
        if cluster.unread:
            print(f"note\tFiles unknown on {cluster.hosts(cluster.unread)}. Refresh before changing files.")
        from scripts.download_page import unfinished_downloads
        rows = local_models(cluster)
        pending = unfinished_downloads(cluster.files, cluster.names)
        length = id_width([row.acquisition_id for row in pending], minimum=8)
        for row in pending:
            if row.mode == "record_only":
                title = f"{row.acquisition_id[:length]} · {row.model} @ {row.commit[:8]}"
                rows.append((row.key, f"{title}\x1f  Acquisition record on {row.host}\x1f  Finish cleanup…"))
            else:
                title = f"{row.model} @ {row.commit[:8]} · download {row.acquisition_id[:length]}"
                action = "Continue discard…" if row.mode == "discard" else "Resume or discard…"
                rows.append((row.key, f"{title}\x1f  Unfinished download on {row.host}\x1f  {action}"))
        if not rows and not cluster.unread:
            print("note\tNo model file sets were identified. Registration can check unregistered files.")
        for key, label in rows:
            print(f"model\t{key}\t{label}")
        return
    matches = [item for item in cluster.snapshots if model_key(item) == selected and item.get("locations")]
    if len(matches) != 1:
        raise ValueError("the selected files changed or disappeared. Check the refreshed model list")
    entry = matches[0]
    manifest = entry["snapshot_manifest_id"]
    if info:
        from model_library.file_inventory import render
        out = TerminalWriter(width=width)
        out.field("Revision", clean(entry.get("model_commit") or "unknown"))
        out.field("Manifest", clean(manifest))
        render(cluster.files, writer=out, snapshot=manifest, management=True)
        return
    print("title\t" + local_title(entry, id_width(cluster.by_manifest, minimum=8)))
    specs = model_recipes(cluster, entry)
    if specs is None:
        print("note\tThe catalog and files could not be matched. Refresh model information.")
    elif not specs and manifest not in cluster.saved:
        print("note\tManifest missing or inconsistent. Download the same revision to the same machine to reuse verified files.")
    elif not any(loc.get("registered_home") or loc.get("bindings") for loc in entry["locations"]):
        print("note\tChoose Register existing model files under Models to check these files.")
    if cluster.unread:
        print(f"note\tFiles unknown on {cluster.hosts(cluster.unread)}. Some actions are unavailable.")
    targets = local_targets(cluster, entry)
    for action, label in MODEL_ACTIONS.items():
        if action in targets:
            print(f"option\t{action}\t{label}")
            for target, name in targets[action]:
                print(f"target\t{action}\t{target}\t{clean(name).replace(KEEP, ' ')}")


def loose_homes(cluster: Cluster) -> list[dict]:
    """Each home in the scan that no recipe in this catalog uses, as a download before its recipe
    leaves it: its name, node, size, saved manifest file (None when not saved), archive record and
    why its home cannot be removed or moved now (None when it can).

    Without a recipe a command selects these files with `--manifest FILE`, so every choice for them
    needs the saved file, and its own preview must name the same manifest when its turn comes."""
    found = []
    for entry in cluster.snapshots:
        locations = entry.get("locations") or []
        home = next((location for location in locations if location.get("registered_home")), None)
        if entry.get("catalog_specs") or home is None:
            continue
        age = cluster.backup_age(entry.get("archive"), entry["snapshot_manifest_id"])
        host = cluster.host(home["node_id"])
        users = cluster.users([home])
        if cluster.unread:
            stays = None  # the page says once that nothing is offered until every node answers
        elif home.get("state") != "present":
            stays = f"its files on {host} " + ("were not found" if home.get("state") == "missing" else
                                               "could not be checked")
        elif any(location.get("bindings") for location in locations):
            stays = "copies made for a recipe outside this catalog use these files"
        elif users:
            stays = f"{_list([item['name'] for item in users])} on {host} mounts these files"
        elif home.get("container_references") != []:
            stays = f"the containers on {host} could not be checked"
        elif entry["snapshot_manifest_id"] not in cluster.saved:
            stays = NO_MANIFEST
        else:
            stays = None
        found.append({"id": entry["snapshot_manifest_id"], "entry": entry, "name": _model(entry), "home": home,
                      "node": home["node_id"], "size": entry.get("payload_bytes"),
                      "file": cluster.saved.get(entry["snapshot_manifest_id"]),
                      "archived": age is not None, "age": age,
                      "stays": stays})
    return found


def loose_home(cluster: Cluster, manifest: str) -> dict:
    item = next((item for item in loose_homes(cluster) if item["id"] == manifest), None)
    if item is None:
        raise ValueError("those files are not in the scan")
    if not item["file"]:
        raise ValueError("the manifest file of those files is no longer saved in this checkout")
    return item


def _archive_words(item: dict) -> str:
    if not item["archived"]:
        return STATUS_WORDS["no-archive"]
    age = item["age"]
    return f"{STATUS_WORDS['archived']} verified {age_text(age) if age is not None else '(age unknown)'}"


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------

def room_lines(cluster: Cluster) -> list[tuple[str, str, str | None]]:
    """(host, words, role) for each node: disk free and room left for copies, or unknown."""
    lines = []
    for node in cluster.nodes:
        if node["node_id"] in cluster.unread:
            reason = clean(node.get("error") or node.get("container_error") or "")
            lines.append((cluster.host(node["node_id"]),
                          STATUS_WORDS["room-unknown"] + (f" ({reason})" if reason else ""), "warn"))
            continue
        free = sorted({disk.get("available") for disk in node.get("disks") or []
                       if isinstance(disk, dict) and not disk.get("error") and type(disk.get("available")) is int})
        parts = [f"{_size(free[0])}{'–' + _size(free[-1]) if len(free) > 1 else ''} {STATUS_WORDS['free']}"
                 if free else f"{STATUS_WORDS['free']} space not observed"]
        budget = (cluster.budget or {}).get(node["node_id"])
        left = can_still_copy(budget) if budget else None
        role = None
        if left is not None and left < 0:
            parts.append(f"{_size(-left)} {STATUS_WORDS['past-reserve']}")
            role = "warn"
        elif left is not None:
            parts.append(f"{STATUS_WORDS['room']} {_size(left)}")
        lines.append((cluster.host(node["node_id"]), " · ".join(parts), role))
    return lines


def model_lines(cluster: Cluster, spec: str, room: int | None = None) -> list[str]:
    """One recipe's facts: size and where its files are, then ready, kept and archived.

    On a saved ring, where the readiness phrase names placements, each part of
    the second line that fits in ROOM columns with its " ·" is kept whole, so
    the line breaks only between parts; a longer part breaks between words,
    never inside a pair "first + second"."""
    homes = {name: location for name, location in cluster.homes(spec).items() if location}
    where = [_size(cluster.size(spec))]
    bound = cluster.bound(spec)
    if homes:
        # The home doubles as a serving node's copy where this recipe is bound to it.
        serves = any(location.get("registered_home") for _, location in bound)
        where.append(f"{STATUS_WORDS['home-on']} {cluster.hosts(location['node_id'] for location in homes.values())}"
                     + (f" {STATUS_WORDS['home-copy']}" if serves else ""))
    copies = cluster.ordered(location["node_id"] for _, location in bound if not location.get("registered_home"))
    if copies or not bound:
        where.append(f"{STATUS_WORDS['copies-on']} {cluster.hosts(copies)}" if copies else STATUS_WORDS["no-copies"])
    state = [cluster.readiness(spec)]
    ring = bool(cluster.names.ring and room)
    if ring:
        state = state[0].split(" · ")
    pinned, loose = cluster.kept(spec)
    if pinned or loose:
        state.append(STATUS_WORDS["kept"] if pinned and not loose else
                     f"{STATUS_WORDS['kept']} on {cluster.hosts(pinned)}" if pinned else STATUS_WORDS["not-kept"])
    state.append(cluster.archive_words(spec))
    used = cluster.users([location for _, location in cluster.bound(spec)] + list(homes.values()))
    if used:
        state.append(f"{STATUS_WORDS['in-use']} on {cluster.hosts(item['node'] for item in used)}")
    if ring:
        # Each part that fits keeps its " ·", so a line never starts with one.
        from scripts.serve_plan import keep_pairs
        return [" · ".join(where), f"{KEEP}· ".join(_kept(part) if len(part) + 2 <= room
                                                     else keep_pairs(part, room) for part in state)]
    return [" · ".join(where), " · ".join(state)]


def page(cluster: Cluster, *, width: int | None = None) -> str:
    """Room on each node, then each model on the cluster: compact, so three nodes, one model and
    the page's labels fit 80x25; a longer page opens in the pager."""
    output = io.StringIO()
    out = TerminalWriter(width=width, stream=output)
    age = age_text(age_seconds(cluster.files.get("observed_at"), cluster.now)) \
        if cluster.files.get("observed_at") else "not observed"
    if cluster.budget_checked_at:
        out.emit("Models and disk space", role="heading")
        out.emit(f"Files checked {age} · Budget checked {age_text(age_seconds(cluster.budget_checked_at, cluster.now))}")
    else:
        out.emit(f"Models and disk space · checked {age}", role="heading")
    rows = room_lines(cluster)
    column = max([len(host) for host, _, _ in rows] + [7]) + 2
    hang = " " * (LABEL_WIDTH + column)
    for index, (host, words, role) in enumerate(rows):
        lead = f"{'Room' if index == 0 else '':<{LABEL_WIDTH}}{host:<{column}}"
        out.emit(words, lead, hang, prefix_role=role)
    if cluster.budget is None:
        out.emit("The storage budget was not observed, so the room for copies is unknown.", " " * LABEL_WIDTH)
    shown_specs = [row["spec_id"] for row in cluster.entries if cluster.on_cluster(row["spec_id"])]
    indent, more = " " * LABEL_WIDTH, " " * (LABEL_WIDTH + 2)
    first = True

    def label() -> str:
        nonlocal first
        text, first = (f"{'Models':<{LABEL_WIDTH}}" if first else indent), False
        return text
    for spec in shown_specs:
        lines = model_lines(cluster, spec, out.width - len(more))
        out.emit(f"{cluster.name(spec)} · {lines[0]}", label(), more)
        out.emit(lines[1], more, more)
    loose = {item["id"]: item for item in loose_homes(cluster)}
    for entry in cluster.snapshots:
        if entry.get("catalog_specs") or not any(location.get("state") != "missing"
                                                 for location in entry.get("locations") or []):
            continue
        where = cluster.hosts(location["node_id"] for location in entry.get("locations") or [])
        item = loose.get(entry["snapshot_manifest_id"])
        out.emit(f"{_model(entry)} · {_size(entry.get('payload_bytes'))} on {where} · {STATUS_WORDS['unused']}"
                 + (f" · {_archive_words(item)}" if item else ""), label(), more)
    found = find_items(cluster)
    holders = [item["node"] for item in found["register"]] + [node for item in found["adopt"] for node in item["nodes"]]
    if holders:
        # Catalog files the scan found that no record names: on no line above, so said here.
        out.emit(f"Files Pulsar has no record of are on {cluster.hosts(holders)}; {cluster.action(FIND_LABEL)} records them.",
                 label(), more)
    if first and cluster.unread:
        out.emit("No model files were confirmed. Files on unchecked nodes are unknown.", label(), indent)
    elif first:
        out.emit(f"No model in the catalog has files on the cluster. Serve a model… or {cluster.action(READY_LABEL)} brings one.",
                 label(), indent)
    others = [row for row in cluster.entries if row["spec_id"] not in shown_specs]
    if others and shown_specs and not cluster.unread:
        out.emit(f"{_count(len(others), 'other recipe')} in the catalog {'has' if len(others) == 1 else 'have'} no "
                 "files on the cluster.", indent, indent)
    if shown_specs:
        out.emit(EXPLAIN, indent, indent)
    if cluster.archive_location != "configured":
        out.emit(BACKUPS_NEED)
    return output.getvalue().replace(KEEP, " ")


def page_groups(cluster: Cluster) -> list[list[tuple[str, str]]]:
    """The page's choices in the order of a model's life on the cluster, a group for each stage:
    bring its files, protect them, make room, then look at what is there."""
    protect = [("keep", KEEP_LABEL)]
    if cluster.archive_location == "configured":
        protect += [("backup", BACKUP_LABEL), ("check", CHECK_LABEL)]
    return [[("download", DOWNLOAD_LABEL), ("ready", READY_LABEL), ("move", MOVE_LABEL)], protect,
            [("free", "Free up space…")],
            [("find", FIND_LABEL), ("again", "Look again (checks nodes now)"), ("back", "Back")]]


def page_choices(cluster: Cluster) -> list[tuple[str, str]]:
    return [choice for group in page_groups(cluster) for choice in group]


def page_cards(cluster: Cluster, width: int, paint=None) -> list[tuple[str, str, str]]:
    """(action, label, card) for each choice. The card is the label, in the choice role where PAINT
    is given, then its second line (HINTS) two columns further in; lines are joined by the unit
    separator, as choice_label joins them, and a card that ends a group ends with one, which the
    menu draws as a blank line. A line too long for WIDTH wraps between words."""
    import textwrap
    found = []
    groups = page_groups(cluster)
    for index, group in enumerate(groups):
        for action, label in group:
            # Gum draws its cursor gutter before a card's first line only: later lines come at their
            # screen columns, a label's own two columns in and a second line two more.
            lines = textwrap.wrap(label, max(width - 2, 8), subsequent_indent="  ", break_long_words=False,
                                  break_on_hyphens=False)
            lines = [lines[0]] + ["  " + line for line in lines[1:]]
            lines = [paint(line) if paint else line for line in lines]
            if action in HINTS:
                lines += textwrap.wrap(HINTS[action], max(width, 10), initial_indent="    ",
                                       subsequent_indent="    ", break_long_words=False, break_on_hyphens=False)
            ends = action == group[-1][0] and index < len(groups) - 1
            found.append((action, label, "\x1f".join(lines) + ("\x1f" if ends else "")))
    return found


# ---------------------------------------------------------------------------
# Free up space…: what can go, and what cannot
# ---------------------------------------------------------------------------

def purge_facts(cluster: Cluster, spec: str) -> dict | None:
    """What Purge through SPEC would delete and what blocks it, from the Model files page's estimate,
    or None when SPEC has no copies and no unfinished copies recorded."""
    from model_library.file_inventory import _unfinished_blockers, purge_estimate
    bound = cluster.bound(spec)
    unfinished = cluster.unfinished(spec)
    if not bound and not unfinished:
        return None
    entries = list({id(entry): entry for entry, _ in bound}.values())
    freed: dict[str, int | None] = {}
    blockers = {"pinned_on": [], "in_use_on": [], "unknown_on": []}
    for entry in entries:
        estimate = purge_estimate(entry, spec, cluster.nodes, cluster.snapshots)
        for key in blockers:
            blockers[key] += estimate[key]
        for node, value in estimate["bytes_by_node"].items():
            previous = freed.get(node, 0)
            freed[node] = previous + value if type(value) is int and type(previous) is int else None
    if not entries:
        for key, values in _unfinished_blockers(cluster.nodes, spec).items():
            blockers[key] += values
        blockers["unknown_on"] += cluster.unread
    shared = {}
    for _, location in bound:
        others = {binding.get("spec_id") for binding in location.get("bindings") or []} - {spec}
        if others and location.get("kind") == "prepared":
            shared.setdefault(location["node_id"], set()).update(others)
    return {"spec": spec, "freed": {node: freed[node] for node in cluster.ordered(freed)},
            "total": _sum(list(freed.values())) if freed else 0,
            "pinned_on": cluster.ordered(blockers["pinned_on"]), "in_use_on": cluster.ordered(blockers["in_use_on"]),
            "unknown_on": cluster.ordered(blockers["unknown_on"]), "unfinished": unfinished,
            "shared": shared,
            "users": cluster.users([location for _, location in bound] + unfinished)}


def _users_text(cluster: Cluster, spec: str, users: list[dict]) -> list[tuple[str, tuple[str, str] | None]]:
    """Why containers keep SPEC's files, each with what lifts it: Stop through Running services…, or
    nothing Pulsar does for a container it did not start."""
    lines = []
    name = cluster.name(spec) if spec in cluster.catalog else spec[:12]
    own = [item["node"] for item in users if item["owner"] == spec]
    if own:
        lines.append((f"{name} is serving on {cluster.hosts(own)}, or its stopped containers remain there. "
                      "Stop it through Running services… first.", None))
    others = {}
    for item in users:
        if item["managed"] and item["owner"] != spec:
            # Services started outside this catalog are counted together, not repeated.
            key = item["owner"] if item["owner"] in cluster.catalog else None
            others.setdefault(key, {"owners": set(), "nodes": []})
            others[key]["owners"].add(item["owner"])
            others[key]["nodes"].append(item["node"])
    for owner, found in sorted(others.items(), key=lambda pair: pair[0] is None):
        count = len(found["owners"])
        if owner is not None:
            who, verb, it = cluster.name(owner), "uses", "it"
        else:
            who = ("a Pulsar service started outside this catalog" if count == 1 else
                   f"{count} Pulsar services started outside this catalog")
            verb, it = ("uses", "it") if count == 1 else ("use", "them")
        lines.append((f"{who} {verb} the files of {name} on {cluster.hosts(found['nodes'])}. "
                      f"Stop {it} through Running services… first.", None))
    for item in users:
        if not item["managed"]:
            lines.append((f"{item['name']}, a container Pulsar did not start, mounts the files of {name} on "
                          f"{cluster.host(item['node'])}. Pulsar never removes it (read-only).", None))
    return lines


def recovery_amount(size, *, minimum=False):
    """A measured zero and a lower bound both carry evidence. Unknown does not."""
    if type(size) is not int or size < 0:
        return "space to recover is unknown"
    return f"frees {'at least ' if minimum else ''}{_size(size)}"


def _original_files(cluster: Cluster, location: dict | None, *, retained: bool = False) -> str:
    if not location:
        return "No registered original files"
    host = cluster.host(location["node_id"])
    if location.get("state") == "missing":
        return f"Original files missing on {host}"
    if location.get("state") != "present":
        return f"Original files unconfirmed on {host}"
    return f"Original files stay on {host}" if retained else f"Original files on {host}"


def _after_copy_removal(cluster: Cluster, spec: str, *, plan: bool) -> str:
    homes = cluster.homes(spec)
    # Each required set needs its own source after the serving copies go.
    if (homes.get(None) or {}).get("state") != "present":
        archives = cluster.archives(spec)
        lines = []
        for role, location in homes.items():
            prefix = f"{clean(role)} · " if role else ""
            text = prefix + _original_files(cluster, location, retained=True) + "."
            kind, age = archives[role]
            if kind == "verified":
                text += f" Backup last verified {age_text(age)}."
            elif not location or location.get("state") != "present":
                text += " No verified backup. A download may be needed."
            lines.append(text)
        return " ".join(lines)
    hosts = cluster.host(homes[None]["node_id"])
    if cluster.caller:
        return f"The original files stay on {hosts}. Pulsar can copy them again without a download."
    detail = ", the copy Pulsar keeps," if plan else ""
    return f"Its home on {hosts}{detail} stays, so serving it again copies from there, with no download."


def unfinished_guidance(cluster: Cluster, node: dict) -> tuple[list[dict], str]:
    """Recovery belongs to Models. Registration and Free up space never change unfinished downloads."""
    loose = [item for item in node.get("unidentified") or []
             if item.get("kind") == "incomplete" and not item.get("preparation_spec_id")]
    unknown = [item for item in loose if not item.get("acquisition")]
    recorded = len(loose) - len(unknown)
    if not recorded:
        return loose, ""
    discarding = any(isinstance(item.get("acquisition"), dict) and item["acquisition"].get("phase") == "discarding"
                     for item in loose)
    review = "review available actions" if discarding else "review whether to resume or discard"
    return unknown, (f"{_count(recorded, 'unfinished download')} on {cluster.host(node['node_id'])}. "
                     f"Choose Models… → Models on this cluster… to {review}.")


def free_options(cluster: Cluster) -> tuple[list[dict], list[tuple[str, tuple[str, str] | None]]]:
    """(what can go, largest gain first; what cannot, each with the choice that lifts it or None).

    Each option is {target, label, size, text}. TARGET is what compose takes."""
    removable: list[dict] = []
    blocked: list[tuple[str, tuple[str, str] | None]] = []
    if cluster.unread:
        hosts = cluster.hosts(cluster.unread)
        verb = "does" if len(cluster.unread) == 1 else "do"
        if cluster.caller:
            return [], [(f"Could not check {hosts}. Removing, moving or protecting files needs an answer from "
                         f"every machine. Choose {cluster.action('Look again')}.", None)]
        blocked.append((f"{hosts} could not be checked, so the files and room there are unknown, not absent. "
                        f"Removing, moving or keeping files needs every node to answer, so nothing is offered "
                        f"until {hosts} {verb}. Choose {cluster.action('Look again')}.", None))
        return removable, blocked
    facts = {spec: purge_facts(cluster, spec) for spec in cluster.catalog}
    for spec, fact in facts.items():
        if fact is None:
            continue
        name = cluster.name(spec)
        if fact["in_use_on"]:
            blocked += _users_text(cluster, spec, fact["users"])
        if fact["pinned_on"]:
            hosts = cluster.hosts(fact["pinned_on"])
            reason = (f"Serving copies of {name} are protected on {hosts}." if cluster.caller else
                      f"{name} is kept on {hosts}, so Free up space… does not offer it.")
            label = f"Remove protection from {name}" if cluster.caller else f"Stop keeping {name}"
            blocked.append((reason, ("unkeep:" + spec, label)))
        if fact["in_use_on"] or fact["pinned_on"]:
            continue
        if fact["unknown_on"]:
            # Purge needs every copy observed; a size without them would read as the whole.
            blocked.append((f"What removing {name} would free on {cluster.hosts(fact['unknown_on'])} is unknown: its "
                            "files there could not be fully checked, so nothing is offered for it. "
                            f"Choose {cluster.action('Look again')}.", None))
            continue
        unfinished = fact["unfinished"]
        if fact["freed"]:
            where = cluster.hosts(fact["freed"])
            amount = None if unfinished and not fact["total"] else fact["total"]
            label = f"Remove {name} from {where}: {recovery_amount(amount, minimum=bool(unfinished))}"
            home = _after_copy_removal(cluster, spec, plan=False)
            tail = (f" It also clears {_count(len(unfinished), 'unfinished copy', 'unfinished copies')} on "
                    f"{cluster.hosts(item['node_id'] for item in unfinished)} (size unknown)." if unfinished else "")
            removable.append({"target": "purge:" + spec, "label": label, "size": amount,
                              "text": f"{label}. {home}{tail}"})
        elif unfinished and not cluster.bound(spec):
            where = cluster.hosts(item["node_id"] for item in unfinished)
            label = (f"Clear {_count(len(unfinished), 'unfinished copy', 'unfinished copies')} of {name} on {where}: "
                     f"{recovery_amount(None)}")
            them = ("It is a copy that never finished; Pulsar does not serve from it." if len(unfinished) == 1 else
                    "They are copies that never finished; Pulsar does not serve from them.")
            removable.append({"target": "clear:" + spec, "label": label, "size": None, "text": f"{label}. {them}"})
        if fact["shared"] and not fact["freed"]:
            nodes = list(fact["shared"])
            others = sorted({other for value in fact["shared"].values() for other in value})
            who = recipe_names(cluster, others)
            blocked.append((f"The copies of {name} on {cluster.hosts(nodes)} are shared with {who}; their files stay, "
                            "so removing them frees nothing.", None))
    removable += cluster_options(cluster, facts, blocked)
    removable += move_options(cluster)
    for item in [node for node in cluster.nodes]:
        loose, guidance = unfinished_guidance(cluster, item)
        if guidance:
            blocked.append((guidance, None))
        if loose:
            blocked.append((f"{_count(len(loose), 'unfinished download or copy', 'unfinished downloads or copies')} on "
                            f"{cluster.host(item['node_id'])} {'has' if len(loose) == 1 else 'have'} no record "
                            "naming a recipe. Pulsar never deletes files it has no record of.", None))
    loose = {item["id"]: item for item in loose_homes(cluster)}
    for entry in cluster.snapshots:
        if entry.get("catalog_specs") or not entry.get("locations"):
            continue
        where = cluster.hosts(location["node_id"] for location in entry["locations"])
        item = loose.get(entry["snapshot_manifest_id"])
        what = f"{_model(entry)} on {where} ({_size(entry.get('payload_bytes'))}): {STATUS_WORDS['unused']}"
        if item is None:
            # Copies with no home recorded: no command of this page selects them.
            reason = "the original files have no recorded location" if cluster.caller else "they have no home recorded"
            blocked.append((f"{what}, and {reason}, so this page does not remove them.", None))
        elif item["stays"] == NO_MANIFEST:
            blocked.append((f"{what}, and {NO_MANIFEST}, so this page does not remove them. {save_manifest_hint(cluster)}",
                            None))
        elif item["stays"]:
            blocked.append((f"{what}. They stay: {item['stays']}.", None))
        else:
            label = f"Remove {item['name']} from the cluster: {recovery_amount(item['size'])}"
            host = cluster.host(item["node"])
            effect = (f"It deletes the original files on {host}." if cluster.caller else
                      f"It deletes its home on {host}, the copy Pulsar keeps.")
            removable.append({"target": "files:" + item["id"], "label": label, "size": item["size"],
                              "text": f"{label}. {STATUS_WORDS['unused'][0].upper() + STATUS_WORDS['unused'][1:]}. "
                                      f"{effect} {files_archive_after(cluster, item, plan=False)}"})
    removable.sort(key=lambda option: (option["size"] is None, -(option["size"] or 0)))
    return removable, blocked


def cluster_set(cluster: Cluster, spec: str, facts: dict) -> tuple[list[str] | None, str | None]:
    """The recipes whose copies go before SPEC's homes can, or (None, why not)."""
    manifests = set(cluster.manifests(spec).values())
    dependents = set()
    for manifest in manifests:
        for location in (cluster.entry(manifest) or {}).get("locations") or []:
            dependents |= {binding.get("spec_id") for binding in location.get("bindings") or []}
    dependents.discard(None)
    for other in sorted(dependents):
        if other not in cluster.catalog:
            return None, "copies made for a recipe outside this catalog also use these files"
        if not set(cluster.manifests(other).values()) <= manifests:
            return None, f"{cluster.name(other)} also uses these files, with others"
        fact = facts.get(other)
        if fact and (fact["pinned_on"] or fact["in_use_on"] or fact["unknown_on"]):
            return None, None  # its own line says why
    return sorted(dependents), None


def cluster_options(cluster: Cluster, facts: dict, blocked: list) -> list[dict]:
    """Remove a model from the cluster: Purge every recipe whose copies use its files, then Remove home of
    each of its required snapshots, with its archive state said."""
    found, seen = [], set()
    for spec in cluster.catalog:
        homes = cluster.homes(spec)
        manifests = frozenset(cluster.manifests(spec).values())
        if not homes or not all(homes.values()) or manifests in seen:
            continue
        if any(location.get("state") != "present" for location in homes.values()):
            continue
        seen.add(manifests)
        users = cluster.users(list(homes.values()))
        if users or any(location.get("container_references") is None for location in homes.values()):
            if users:
                blocked += [line for line in _users_text(cluster, spec, users) if line not in blocked]
            continue
        purged, why = cluster_set(cluster, spec, facts)
        if purged is None:
            if why:
                subject = (f"The original files of {cluster.name(spec)} stay" if cluster.caller else
                           f"The home of {cluster.name(spec)} stays")
                blocked.append((f"{subject}: {why}.", None))
            continue
        recipes = sorted(set(purged) | {other for other in cluster.catalog
                                        if frozenset(cluster.manifests(other).values()) == manifests})
        name = cluster.model_name(recipes)
        sizes = [facts[other]["total"] if facts.get(other) else 0 for other in purged]
        # A home frees its listed size, as the Model files page sizes it.
        sizes.append(cluster.size(spec))
        total = _sum(sizes)
        # A copy these recipes share frees nothing through either one's estimate, though both Purges
        # together delete it: the figure is then a minimum, as the Model files page says of its own.
        least = any(facts[other]["shared"] for other in purged if facts.get(other))
        hosts = cluster.hosts(location["node_id"] for location in homes.values())
        pending = [item for other in purged if facts.get(other) for item in facts[other]["unfinished"]]
        if (least or pending) and not total:
            total = None
        label = f"Remove {name} from the cluster: {recovery_amount(total, minimum=least or bool(pending))}"
        tail = (f" It also clears {_count(len(pending), 'unfinished copy', 'unfinished copies')} on "
                f"{cluster.hosts(item['node_id'] for item in pending)} (size unknown)." if pending else "")
        deletes = least or any(facts[other]["freed"] for other in purged if facts.get(other))
        copies = " its copies, then" if deletes else ""
        what = (f"the original files on {hosts}" if cluster.caller else
                f"its home on {hosts}, the copy Pulsar keeps")
        found.append({"target": "cluster:" + spec, "label": label, "size": total,
                      "text": f"{label}. It deletes{copies} {what}.{tail} {archive_after(cluster, spec, plan=False)}"})
    return found


def archive_after(cluster: Cluster, spec: str, *, plan: bool, archive_first: bool = False) -> str:
    """What getting SPEC back after it leaves the cluster takes: its archive, when every required
    snapshot has a verified one and the archive location is set, or a download."""
    archives = cluster.archives(spec)
    verified = [kind == "verified" for kind, _ in archives.values()]
    if not archive_first and any(verified) and not all(verified):
        # Only the sets without a verified backup count towards another download.
        lines = []
        for role, roles in cluster.file_sets(spec).items():
            kind, age = next((archives[name] for name in roles if archives[name][0] != "verified"), archives[role])
            recovery = _archive_after(cluster, kind == "verified", age, cluster.snapshot_size(spec, role),
                                      plan=plan, archive_first=False)
            lines.append(f"{clean(_list(roles))} · {recovery}")
        return " ".join(lines)
    ages = [age for _, age in archives.values()]
    return _archive_after(cluster, all(verified),
                          None if None in ages else max(ages), cluster.size(spec), plan=plan,
                          archive_first=archive_first)


def files_archive_after(cluster: Cluster, item: dict, *, plan: bool, archive_first: bool = False) -> str:
    """archive_after for a home no recipe uses (loose_homes): its one archive record decides."""
    return _archive_after(cluster, item["archived"], item["age"], item["size"], plan=plan,
                          archive_first=archive_first)


def _archive_after(cluster: Cluster, archived: bool, age, size, *, plan: bool, archive_first: bool) -> str:
    configured = cluster.archive_location == "configured"
    if archive_first:
        return "Removal needs verified backups. They stay for offline recovery."
    if archived:
        verified = f"verified {age_text(age)}" if age is not None else "verified (age unknown)"
        if cluster.caller:
            if configured:
                return f"Backup recorded ({verified}). Recheck before removal. Recovery may need a download."
            return f"Backup recorded ({verified}). Set the archive location before restoring it."
        if configured:
            return (f"Its archive stays, {verified}, so it can be restored without the internet." if plan else
                    f"Its archive was {verified}, so it can be restored without the internet.")
        return (f"Its archive was {verified}, but the archive location is not set, so restoring it first needs "
                "Cluster… → Settings….")
    text = (f"No verified backup. Recovery needs another download ({_size(size)})." if cluster.caller else
            f"It has no verified archive, so getting it back means downloading it again ({_size(size)}).")
    if plan:
        return text
    if cluster.caller and not configured:
        return text + " Choose Back up first, then remove… to set the archive location."
    return text + (" Its plan offers to back it up first." if configured else
                   " Backing it up first needs the archive location; Cluster… → Settings… sets it.")


def short_nodes(cluster: Cluster) -> list[str]:
    """Nodes past the reserve of their storage budget: the measure the budget table names as short."""
    if not cluster.budget:
        return []
    return [node for node in cluster.ordered(cluster.budget)
            if (left := can_still_copy(cluster.budget[node])) is not None and left < 0]


def home_room(cluster: Cluster, node_id: str) -> int | None:
    """Free space where NODE_ID keeps homes, after its budget's reserve; None when not observed."""
    node = next((item for item in cluster.nodes if item["node_id"] == node_id), None)
    if node is None or node_id in cluster.unread:
        return None
    paths = {scope.get("path") for scope in node.get("scopes") or [] if scope.get("kind") == "home"}
    free = [disk.get("available") for disk in node.get("disks") or []
            if disk.get("path") in paths and type(disk.get("available")) is int]
    reserve = ((cluster.budget or {}).get(node_id) or {}).get("reserve")
    if not free or type(reserve) is not int:
        return None
    return min(free) - reserve


def move_options(cluster: Cluster) -> list[dict]:
    """Move a home off a node past its reserve to one with room for it: only a home no copy and no
    unfinished copy depends on, as Move home itself requires, and only to a node a recipe of it can
    keep its home on. A home no recipe in the catalog uses can go to any node with room, when its
    manifest file is saved (loose_homes)."""
    found = []
    for short in short_nodes(cluster):
        for entry in cluster.snapshots:
            home = next((location for location in entry.get("locations") or []
                         if location.get("registered_home") and location["node_id"] == short), None)
            if (home is None or home.get("state") != "present" or home.get("container_references") != []
                    or any(location.get("bindings") for location in entry.get("locations") or [])
                    or unfinished_on(cluster, entry)):
                continue
            size = entry.get("payload_bytes")
            if type(size) is not int:
                continue
            for node in cluster.ordered(item["node_id"] for item in cluster.nodes):
                room = home_room(cluster, node)
                if node == short or room is None or room < size:
                    continue
                if entry.get("catalog_specs"):
                    recipes = move_specs(cluster, entry, node)
                    if not recipes:
                        continue
                    name, kind = cluster.model_name(spec for spec, _ in recipes), "move"
                elif entry["snapshot_manifest_id"] in cluster.saved:
                    # No recipe limits where these files may be kept; the command takes their manifest.
                    name, kind = _model(entry), "move-files"
                else:
                    break
                label = (f"Move the files of {name} from {cluster.host(short)} to {cluster.host(node)}: frees "
                         f"{_size(size)} on {cluster.host(short)}")
                left = can_still_copy(cluster.budget[short])
                effect = ("Pulsar moves the original files after verification." if cluster.caller else
                          "Its home, the copy Pulsar keeps, moves; nothing is lost.")
                found.append({"target": f"{kind}:{entry['snapshot_manifest_id']}:{node}", "label": label, "size": size,
                              "text": f"{label}. {cluster.host(short)} is {_size(-left)} past its reserve and "
                                      f"{cluster.host(node)} has room. {effect}"})
                break
    return found


def move_specs(cluster: Cluster, entry: dict, node: str) -> list[tuple[str, str | None]]:
    """Recipes that may keep these files on NODE and the set each one uses."""
    choices = []
    order = cluster.names.order
    for item in entry.get("catalog_specs") or []:
        spec = item.get("spec_id")
        row = cluster.catalog.get(spec)
        if row is None:
            continue
        nodes = row["geometry"]["nodes"]
        if nodes == 1 or (node in order and order.index(node) < nodes):
            name = item.get("snapshot") if isinstance(row.get("snapshots"), dict) else None
            choices.append((spec, name))
    return sorted(set(choices), key=lambda pair: (pair[0], pair[1] or ""))


def move_recipes(cluster: Cluster, target: str) -> list[tuple[str, str]]:
    """Use the exact spec and file set after a choice among shared files."""
    kind, manifest, node = target.split(":", 2)
    entry = cluster.entry(manifest)
    if kind != "move" or entry is None:
        raise ValueError("those files are not in the scan")
    options = []
    for spec, role in move_specs(cluster, entry, node):
        name = cluster.name(spec)
        suffix = f" · {clean(role)}" if role else ""
        options.append((f"move:spec:{spec}:{role or ''}:{manifest}:{node}",
                        f"{name} · {spec[:12]}{suffix}"))
    return options


def unfinished_on(cluster: Cluster, entry: dict) -> list[str]:
    """Nodes with a recorded unfinished copy of ENTRY's files. Move home refuses while one exists, as it
    does for a finished copy, and only for these files: an unfinished copy of another set of files the
    same recipe loads does not count. A record that does not name its files counts for every set of its
    recipe."""
    specs = {value.get("spec_id") for value in entry.get("catalog_specs") or []}
    found = []
    for node in cluster.nodes:
        for item in node.get("unidentified") or []:
            if item.get("kind") != "incomplete" or not item.get("preparation_spec_id"):
                continue
            files = item.get("preparation_snapshot_manifest_id")
            if files == entry["snapshot_manifest_id"] or (files is None and item["preparation_spec_id"] in specs):
                found.append(node["node_id"])
    return cluster.ordered(found)


def move_destinations(cluster: Cluster, manifest: str) -> list[tuple[str, str]]:
    """(target, label) for each node that can take the home of MANIFEST's files: every node that
    answered but its own, where a recipe of the files may keep its home (move_specs; any node for
    files no recipe uses) and whose homes folder is not known to lack the room. TARGET is what
    compose takes; the command's own preview still decides."""
    entry = cluster.entry(manifest)
    home = next((location for location in (entry or {}).get("locations") or []
                 if location.get("registered_home")), None)
    if home is None:
        return []
    size, found = entry.get("payload_bytes"), []
    kind = "move" if entry.get("catalog_specs") else "move-files"
    from model_library.file_inventory import OUTSIDE_MEMBERSHIP
    # A node that only saved records name is no longer in the cluster: the command refuses it.
    outside = {item["node_id"] for item in cluster.nodes if item.get("error") == OUTSIDE_MEMBERSHIP}
    for node in cluster.ordered(item["node_id"] for item in cluster.nodes):
        if node == home["node_id"] or node in cluster.unread or node in outside:
            continue
        if kind == "move" and not move_specs(cluster, entry, node):
            continue
        room = home_room(cluster, node)
        if room is not None and type(size) is int and room < size:
            continue
        note = f"{_size(room)} free after its reserve" if room is not None else "room not observed"
        found.append((f"{kind}:{manifest}:{node}", f"{cluster.host(node)} ({note})".replace(KEEP, " ")))
    return found


def move_page_options(cluster: Cluster) -> tuple[list[tuple[str, str]], list[str]]:
    """(choices, lines) of Move a model to another node…: each home on the cluster, offered when
    Move home can run for it (nothing depends on it, as the command requires) and a node can take
    it, else with why it stays. A choice's target is `pick:MANIFEST`: the menu asks the node next."""
    choices, lines = [], []
    if cluster.unread:
        hosts = cluster.hosts(cluster.unread)
        unit = "machine" if cluster.caller else "node"
        lines.append(f"{hosts} could not be checked, and a move needs every {unit} to answer, so nothing is offered. "
                     f"Choose {cluster.action('Look again')} on the previous page.")
        return [("back", "Back")], lines
    for entry in cluster.snapshots:
        locations = entry.get("locations") or []
        home = next((location for location in locations if location.get("registered_home")), None)
        if home is None:
            continue
        specs = [item.get("spec_id") for item in entry.get("catalog_specs") or [] if item.get("spec_id") in cluster.catalog]
        name = cluster.model_name(specs) if specs else _model(entry)
        own = clean(entry.get("model_id") or "")
        if specs and own and all(clean(cluster.catalog[spec]["model_id"]) != own for spec in specs):
            # A second set of files a recipe loads has a home of its own: named by its own model.
            name = f"{own}, which {name} also loads"
        host, size = cluster.host(home["node_id"]), _size(entry.get("payload_bytes"))
        bound = cluster.ordered(location["node_id"] for location in locations if location.get("bindings"))
        users = cluster.users([home])
        if home.get("state") != "present":
            stays = "its files there " + ("were not found" if home.get("state") == "missing" else "could not be checked")
        elif bound:
            stays = (f"its copies on {cluster.hosts(bound)} depend on it, and a move never removes them. Free up "
                     "space… removes them first")
        elif unfinished_on(cluster, entry):
            stays = (f"an unfinished copy on {cluster.hosts(unfinished_on(cluster, entry))} depends on it, and a "
                     "move never removes it. Free up space… clears it first")
        elif users:
            stays = f"{_list([item['name'] for item in users])} mounts these files"
        elif home.get("container_references") != []:
            stays = "the containers there could not be checked"
        elif not entry.get("catalog_specs") and entry["snapshot_manifest_id"] not in cluster.saved:
            stays = f"{STATUS_WORDS['unused']}, and {NO_MANIFEST}. {save_manifest_hint(cluster).rstrip('.')}"
        elif not move_destinations(cluster, entry["snapshot_manifest_id"]):
            unit = "machine" if cluster.caller else "node"
            stays = f"no other {unit} can take it: none has room for it, or none serves its recipe"
        else:
            stays = None
        if stays:
            lines.append(f"{name} ({size}) stays on {host}: {stays}.")
        else:
            lines.append(f"{name}: {size} on {host}.")
            choices.append(("pick:" + entry["snapshot_manifest_id"], f"Move {name} from {host}"))
    return choices + [("back", "Back")], lines


def free_screen(cluster: Cluster, *, width: int | None = None) -> str:
    output = io.StringIO()
    out = TerminalWriter(width=width, stream=output)
    removable, blocked = free_options(cluster)
    out.emit("Free up space", role="heading")
    out.blank()
    if removable:
        out.emit("What can go, largest gain first:")
        for index, option in enumerate(removable, 1):
            mark = f"  {index}. "
            out.emit(option["text"], mark, " " * len(mark))
    else:
        out.emit("Nothing can go now.")
    if blocked:
        out.blank()
        out.emit("What cannot go now, and why:")
        for text, _ in blocked:
            out.emit(text, "  • ", "    ")
    out.blank()
    if cluster.caller:
        out.emit("Protected copies, backups and files without records stay in place.")
    else:
        out.emit("Nothing that is kept stops being kept, no archive is deleted, and no file Pulsar has no record of is "
                 "deleted.")
    return output.getvalue().replace(KEEP, " ")


def choice_label(label: str, width: int) -> str:
    """LABEL as a menu choice: one line when it fits WIDTH (the row after Gum's cursor), else a
    card whose lines are given at screen columns, joined by the unit separator for the menu to
    turn into newlines, as Running services… lists long names."""
    import textwrap
    if len(label) <= width - 2:
        return label
    lines = textwrap.wrap(label, width - 2, subsequent_indent="  ", break_long_words=False, break_on_hyphens=False)
    return "\x1f".join("  " + line for line in lines)


def free_choices(cluster: Cluster) -> list[tuple[str, str]]:
    removable, blocked = free_options(cluster)
    found = [(option["target"], option["label"].replace(KEEP, " ")) for option in removable]
    found += [choice for _, choice in blocked if choice and choice not in found]
    return found + [("back", "Back")]


# ---------------------------------------------------------------------------
# Keep a model on the cluster…, Back up a model to the archive…, Check the archive copies…
# ---------------------------------------------------------------------------

def keep_options(cluster: Cluster) -> tuple[list[tuple[str, str]], list[str]]:
    """(choices, lines): Keep … on the cluster for a recipe with copies not kept, Stop keeping … for one
    with kept copies; the lines say where each stands."""
    choices, lines = [], []
    for spec in cluster.catalog:
        if not cluster.on_cluster(spec):
            continue
        name = cluster.name(spec)
        pinned, loose = cluster.kept(spec)
        if not pinned and not loose:
            if cluster.bound(spec):
                lines.append(f"{name}: whether its copies are kept could not be read.")
            else:
                lines.append(f"{name} has no copies on its serving nodes, so there is nothing to keep yet; "
                             f"{cluster.action(READY_LABEL)} makes them.")
            continue
        if loose:
            lines.append(f"{name}: {STATUS_WORDS['not-kept']} on {cluster.hosts(loose)}"
                         + (f"; {STATUS_WORDS['kept']} on {cluster.hosts(pinned)}." if pinned else "."))
            choices.append(("keep:" + spec, f"Keep {name} on the cluster"))
        else:
            lines.append(f"{name}: {STATUS_WORDS['kept']} on {cluster.hosts(pinned)}.")
        if pinned:
            choices.append(("unkeep:" + spec, f"Stop keeping {name}"))
    return choices + [("back", "Back")], lines


def backup_options(cluster: Cluster) -> tuple[list[tuple[str, str]], list[str]]:
    choices, lines = [], []
    for spec in cluster.catalog:
        homes = cluster.homes(spec)
        if not any(homes.values()):
            continue
        name = cluster.name(spec)
        archives = cluster.archives(spec)
        missing = [snapshot for snapshot, (kind, _) in archives.items() if kind != "verified"]
        lines.append(f"{name}: {cluster.archive_words(spec)}.")
        if missing:
            choices.append(("backup:" + spec, f"Back up {name}"))
    for item in loose_homes(cluster):
        line = f"{item['name']} ({STATUS_WORDS['unused']}): {_archive_words(item)}."
        if not item["archived"] and item["file"] and item["home"].get("state") == "present":
            choices.append(("backup-files:" + item["id"], f"Back up {item['name']}"))
        elif not item["archived"] and not item["file"]:
            line += f" This page cannot back it up: {NO_MANIFEST}. {save_manifest_hint(cluster)}"
        lines.append(line)
    return choices + [("back", "Back")], lines


def check_options(cluster: Cluster) -> tuple[list[tuple[str, str]], list[str]]:
    choices, lines = [], []
    for spec in cluster.catalog:
        archives = cluster.archives(spec)
        if not any(kind in ("verified", "present") for kind, _ in archives.values()):
            continue
        name = cluster.name(spec)
        lines.append(f"{name}: {cluster.archive_words(spec)}.")
        choices.append(("check:" + spec, cluster.verify_label(name)))
    for item in loose_homes(cluster):
        if not item["archived"]:
            continue
        line = f"{item['name']} ({STATUS_WORDS['unused']}): {_archive_words(item)}."
        if item["file"]:
            choices.append(("check-files:" + item["id"], cluster.verify_label(item["name"], single=True)))
        else:
            line += f" This page cannot check it: {NO_MANIFEST}. {save_manifest_hint(cluster)}"
        lines.append(line)
    return choices + [("back", "Back")], lines


INTENTS = {"keep": (KEEP_LABEL,
                    "Pulsar marks a model's copies as kept (pinned), so Free up space… never offers them and "
                    "Purge refuses them until you stop keeping it."),
           "backup": (BACKUP_LABEL,
                      "Pulsar backs up the original files. It skips file sets with a verified backup record."),
           "move": (MOVE_LABEL,
                    "Pulsar copies a model's home, the copy it keeps, to the node you choose, checks every file "
                    "there, then deletes it on the old node. Nothing is lost if the move stops."),
           "check": (CHECK_LABEL,
                     "Pulsar reads each archive of a model and compares it with its expected file hashes. "
                     "Nothing is changed.")}


INTENT_OPTIONS = {"keep": keep_options, "backup": backup_options, "check": check_options,
                  "move": move_page_options}


def intent_screen(cluster: Cluster, intent: str, *, width: int | None = None) -> str:
    if intent == "free":
        return free_screen(cluster, width=width)
    output = io.StringIO()
    out = TerminalWriter(width=width, stream=output)
    title, explain = INTENTS[intent]
    if cluster.caller:
        explain = {
            "keep": "Protected serving copies cannot be removed until you remove protection.",
            "backup": explain,
            "move": "Pulsar copies the original files to the machine you choose. It deletes the old files only "
                    "after it verifies the new copies.",
            "check": "Pulsar compares each backup with the expected file hashes. No files change.",
        }[intent]
    if intent == "backup":
        explain += f" Use {cluster.action(CHECK_LABEL)} to check those backups again."
    title = cluster.action(title).rstrip("…")
    _, lines = INTENT_OPTIONS[intent](cluster)
    out.emit(title, role="heading")
    out.blank()
    out.emit(explain)
    if cluster.unread and intent in ("keep", "backup"):
        them = "it" if len(cluster.unread) == 1 else "them"
        out.emit(f"{cluster.hosts(cluster.unread)} could not be checked, so a plan that needs {them} "
                 "stops at its own check.")
    out.blank()
    if not lines:
        out.emit({"keep": "No model has copies on the cluster to keep.",
                  "move": ("No original files to move." if cluster.caller else
                           "No model has a home on the cluster to move."),
                  "backup": "No model has files on the cluster to back up.",
                  "check": ("No model has a backup recorded. " if cluster.caller else
                            "No model has an archive recorded. ") + f"{cluster.action(BACKUP_LABEL)} makes one."}[intent])
    for line in lines:
        out.emit(line, "  ", "    ")
    return output.getvalue().replace(KEEP, " ")


# ---------------------------------------------------------------------------
# Record model files found on the nodes…
# ---------------------------------------------------------------------------

def _folder_recipe(cluster: Cluster, entry: dict, location: dict) -> tuple[str, Any] | None:
    """(spec, snapshot) of the catalog recipe whose prepared copy path is LOCATION's folder, or None.

    Prepare places a recipe's copy at a path made from the spec (a schema-2 spec's ID; for
    schema 3, a key of the spec, the node and the snapshot), so the folder's name says whose it is."""
    from model_library.state import view_key
    name = Path(str(location.get("hub_path") or "")).name
    for item in entry.get("catalog_specs") or []:
        spec = item.get("spec_id")
        row = cluster.catalog.get(spec)
        if row is None:
            continue
        expected = (view_key(spec, location["node_id"], entry["snapshot_manifest_id"])
                    if isinstance(row.get("snapshots"), dict) else spec)
        if name == expected:
            return spec, item.get("snapshot")
    return None


def _originals_absent(cluster: Cluster, manifest: str | None) -> bool:
    """Only a complete search can distinguish missing originals from folders we cannot register."""
    from model_library.file_inventory import OUTSIDE_MEMBERSHIP
    order = cluster.names.order
    if not manifest or not order or cluster.unread or cluster.files.get("issues"):
        return False
    current = [node for node in cluster.nodes if node.get("error") != OUTSIDE_MEMBERSHIP]
    seen = [item["node_id"] for item in current]
    if len(seen) != len(order) or set(seen) != set(order):
        return False
    for node in current:
        scopes = [item for item in node.get("scopes") or [] if item.get("kind") == "home"]
        if (node.get("status") != "observed" or node.get("issues") or not scopes
                or any(item.get("status") not in ("observed", "not-found") for item in scopes)):
            return False
        # An interrupted download has no manifest yet. Its directory is
        # reported separately even when the home scan itself succeeded.
        homes = {Path(scope["path"]) for scope in scopes if scope.get("path")}
        if len(homes) != len(scopes):
            return False
        for item in node.get("unidentified") or []:
            path = item.get("path")
            if item.get("kind") == "home" or not isinstance(path, str) or not path or Path(path).parent in homes:
                return False
    return not any(loc.get("kind") == "home" and loc.get("state") != "missing"
                   for item in cluster.snapshots if item.get("snapshot_manifest_id") == manifest
                   for loc in item.get("locations") or [])


def find_items(cluster: Cluster, selected: str = "") -> dict:
    """What the page's scan found that no record names, on the nodes that answered:

    register  one item per found home folder Download can record (its own reuse)
    adopt     one item per recipe whose prepared copies no record names, with their nodes
    waiting   recipe and node pairs with serving copies that still need original files
    cannot    (text) for each found folder neither can record, with why and what gets it back
    unknown   nodes that did not answer, whose files are unknown, not absent
    """
    register, adopt, cannot = [], {}, []
    inspect = "Inspect the folders in Storage → File inventory before trying again"
    ready = cluster.action(READY_LABEL)
    get_back = inspect if selected else f"{ready} restores it from the archive or downloads it instead"
    required = set(cluster.manifests(selected).values()) if selected in cluster.catalog else set()
    other_originals = set()
    waiting = set()
    order = cluster.names.order
    for entry in cluster.snapshots:
        manifest = entry.get("snapshot_manifest_id")
        found = [location for location in entry.get("locations") or []
                 if location.get("kind") == "home" and not location.get("registered_home")
                 and not location.get("bindings") and location.get("node_id") not in cluster.unread
                 and location.get("state") != "missing"]
        if not found:
            continue
        where = cluster.hosts(location["node_id"] for location in found)
        if not entry.get("catalog_specs"):
            cannot.append(f"{_model(entry)} on {where} ({_size(entry.get('payload_bytes'))}): "
                          f"{STATUS_WORDS['unused']}, so there is no recipe to record them for (read-only).")
            continue
        name = clean(entry.get("model_id") or "the model")
        recorded = [location for location in entry.get("locations") or [] if location.get("registered_home")]
        if recorded:
            cannot.append(f"Files of {name} on {where}: its home, the copy Pulsar keeps, is already on "
                          f"{cluster.hosts(location['node_id'] for location in recorded)}, and Pulsar records one "
                          "home, so it does not record these (read-only).")
            continue
        if any(not item.get("bindings_observed", True) for item in found):
            cannot.append(f"Original file records for {name} on {where} could not be read. {inspect}.")
            continue
        broken = [location for location in found if location.get("state") != "present"]
        if broken:
            reason = clean(broken[0].get("error") or "not every file is there at its expected size")
            cannot.append(f"Files of {name} on {cluster.hosts(item['node_id'] for item in broken)} could not be "
                          f"read as a complete copy ({reason}). {get_back}.")
            continue
        if len(found) > 1:
            if selected or cluster.caller:
                cannot.append(f"Multiple original folders for {name} were found on {where}. {inspect}.")
                continue
            cannot.append(f"Files of {name} were found on {where}. Download records one home and stops when it "
                          "finds two, so neither is recorded; remove the one you do not need outside Pulsar, then "
                          "Look again.")
            continue
        location = found[0]
        choices = move_specs(cluster, entry, location["node_id"])
        if not choices:
            cannot.append(f"Files of {name} on {cluster.host(location['node_id'])}: its recipes keep their files on "
                          f"their serving nodes, and this node serves none of them. {get_back}.")
            continue
        if selected:
            eligible = [pair for pair in choices if pair[0] == selected]
            if not eligible:
                if manifest in required:
                    other_originals.add(manifest)
                    alternatives = sorted({spec for spec, _ in choices})
                    labels = [registration_label(cluster, spec) for spec in alternatives]
                    cannot.append(f"The original files of {name} on {where} are outside this recipe's serving "
                                  f"machines. Folder {clean(location['hub_path'])}. To register them, choose "
                                  f"{' or '.join(labels)}.")
                continue
            choices = eligible
        spec, snapshot = choices[0]
        register.append({"spec": spec, "snapshot": snapshot, "node": location["node_id"], "manifest": manifest,
                         "size": entry.get("payload_bytes"), "name": name, "folder": location["hub_path"]})
    registered = {item["manifest"] for item in register}
    for entry in cluster.snapshots:
        for location in entry.get("locations") or []:
            if (location.get("kind") != "prepared" or location.get("bindings")
                    or location.get("node_id") in cluster.unread or location.get("state") == "missing"):
                continue
            node = location["node_id"]
            name = clean(entry.get("model_id") or "the model")
            if not location.get("bindings_observed", True):
                cannot.append(f"A copy of {name} on {cluster.host(node)}: the records there could not be read, so "
                              f"whether Pulsar has a record of it is unknown. Choose {cluster.action('Look again')}.")
                continue
            match = _folder_recipe(cluster, entry, location)
            if match is None:
                cannot.append(f"A copy of {_model(entry)} on {cluster.host(node)} that no record names was made for "
                              "a recipe outside this catalog, so nothing here can record it (read-only).")
                continue
            spec, _ = match
            if selected and spec != selected:
                continue
            recipe = cluster.name(spec)
            if location.get("state") != "present":
                reason = clean(location.get("error") or "not every file is there at its expected size")
                cannot.append(f"A copy of {recipe} on {cluster.host(node)} could not be read as a complete copy "
                              f"({reason}), so it cannot be taken over. Pulsar never deletes it.")
                continue
            row = cluster.catalog[spec]
            nodes = row["geometry"]["nodes"]
            if nodes > 1 and (node not in order or order.index(node) >= nodes):
                cannot.append(f"A copy of {recipe} on {cluster.host(node)}: this node does not serve that recipe, "
                              "so Prepare never looks there (read-only).")
                continue
            homes = cluster.homes(spec)
            manifests = cluster.manifests(spec)
            missing = [role for role, home in homes.items() if not home and manifests[role] not in registered]
            if missing:
                # Prepare adopts all sets together. Explain each prerequisite once per machine.
                if (spec, node) in waiting:
                    continue
                waiting.add((spec, node))
                if selected:
                    required_files = members(row)
                    for role in missing:
                        model = clean(required_files[role].get("model_id") or recipe)
                        label = f"{role or 'target'} · {model}"
                        if manifests[role] in other_originals:
                            cannot.append(f"The serving copy on {cluster.host(node)} needs the original files for "
                                          f"{label} registered first. Then review this recipe again.")
                        elif _originals_absent(cluster, manifests[role]):
                            cannot.append(f"The serving copy on {cluster.host(node)} needs {label}. No original "
                                          f"files were found. {ready} restores or downloads "
                                          "these files. Review the plan before proceeding.")
                        else:
                            cannot.append(f"The serving copy on {cluster.host(node)} needs {label}. Original files "
                                          f"may already exist. {inspect}.")
                    continue
                cannot.append(f"A copy of {recipe} on {cluster.host(node)}: the model has no home on the cluster, "
                              f"the copy Pulsar keeps, to record it against. {ready} "
                              "restores or downloads it; then this choice can take the copy over.")
                continue
            key = (spec, None if nodes > 1 else node)
            item = adopt.setdefault(key, {"spec": spec, "nodes": [], "size": entry.get("payload_bytes"),
                                          "one_node": nodes == 1,
                                          "projected": any(not home for home in homes.values())})
            if node not in item["nodes"]:
                item["nodes"].append(node)
            item.setdefault("folders", []).append([entry["snapshot_manifest_id"], node, location["hub_path"]])
    for node in cluster.nodes:
        loose, guidance = unfinished_guidance(cluster, node)
        if guidance:
            cannot.append(guidance)
        if loose and node["node_id"] not in cluster.unread:
            # "Never finished" says it once; "unfinished" before it would say it twice.
            cannot.append(f"{_count(len(loose), 'download or copy', 'downloads or copies')} on "
                          f"{cluster.host(node['node_id'])} never finished, so there is nothing complete to record. "
                          "Pulsar never deletes files it has no record of.")
    return {"register": register, "adopt": list(adopt.values()), "waiting": sorted(waiting),
            "cannot": cannot, "unknown": list(cluster.unread)}


def intent_choices(cluster: Cluster, intent: str) -> list[tuple[str, str]]:
    if intent == "free":
        return free_choices(cluster)
    return INTENT_OPTIONS[intent](cluster)[0]


# ---------------------------------------------------------------------------
# The plans
# ---------------------------------------------------------------------------

def _snapshot_args(row: dict, name) -> list[str]:
    return ["--snapshot", str(name)] if isinstance(row.get("snapshots"), dict) and name is not None else []


def _what(row: dict, name) -> str:
    """A required snapshot in the operator's words: the model files, or a model it also loads."""
    if name in (None, "target") or not isinstance(row.get("snapshots"), dict):
        return "the model files"
    model = clean((row["snapshots"].get(name) or {}).get("model_id") or name)
    return f"the files of {model} (a model it also loads)"


def _step(kind: str, sentence: str, command: list[str], preview: list[str] | None, facts: dict, *,
          authority: bool, now: bool = True, entries: list[dict] = (), summary: str | None = None,
          at_turn: bool = False) -> dict:
    """One step. SUMMARY is what the outcome calls it; by default the sentence up to its first stop.
    AT_TURN: its preview runs only when its turn comes (it is slow), though nothing before it changes it."""
    summary = summary or sentence.split(". ")[0].split(": ")[0].rstrip(".")
    return {"kind": kind, "sentence": sentence, "summary": summary, "command": command, "preview": preview,
            "facts": facts,
            "authority": authority, "preview_now": bool(preview) and now and not at_turn,
            "projected": bool(preview) and not now and not at_turn,
            "shown": shown(command, list(entries))}


def _bind_original(cluster: Cluster, plan: dict, step: dict) -> None:
    """Match the first preview to the scanned original, even after other steps run."""
    facts = step["facts"]
    if step["kind"] == "archive" and cluster.archive_root is not None:
        facts["archive_root"] = cluster.archive_root
    entry = cluster.entry(facts["manifest"]) or {}
    if step["kind"] == "remove":
        # The CLI checks serving copies. Even recipes without copies can need these originals.
        recipes = model_recipes(cluster, entry, include_historical=True) if entry else None
        if cluster.files.get("issues") != [] or recipes is None:
            plan["blocked"].append("Could not confirm which catalog recipes need these original files. "
                                   "Check the files again.")
        elif "spec" in facts:
            facts["also_used_by"] = sorted([other, role] for other, roles in recipes.items()
                                           if other != facts["spec"] for role in roles)
    homes = [item for item in entry.get("locations") or [] if item.get("registered_home")]
    if (len(homes) != 1 or homes[0].get("node_id") != facts["node"] or homes[0].get("state") != "present"
            or not all(isinstance(homes[0].get(key), str) and homes[0][key] for key in ("hub_path", "path"))):
        plan["blocked"].append("Could not confirm the original folder. Check the files again.")
    elif step["kind"] == "remove" and homes[0].get("container_references") != []:
        plan["blocked"].append("Could not confirm that the original files are unused. Check the files again.")
    else:
        facts.update(hub_path=homes[0]["hub_path"], path=homes[0]["path"])


def compose(cluster: Cluster, target: str, *, previews: dict | None = None, archive_first: bool = False) -> dict:
    """The plan for TARGET (an option of Free up space…, Keep, Back up or Check), from the scan and the
    previews given by name (the step's index as text)."""
    previews = previews or {}
    kind, _, rest = target.partition(":")
    plan = {"kind": PLAN_KIND, "target": target, "intent": kind, "title": "", "steps": [], "blocked": [],
            "notes": [], "footer": [], "choices": [], "done": "", "archive_first": archive_first}
    if cluster.unread and kind in ("purge", "cluster", "move", "clear", "keep", "unkeep", "files", "move-files"):
        plan["blocked"].append(f"{cluster.hosts(cluster.unread)} could not be checked, and this needs every node "
                               f"to answer. Choose {cluster.action('Look again')} once it does.")
    builder = {"purge": _purge_plan, "clear": _purge_plan, "cluster": _cluster_plan, "move": _move_plan,
               "keep": _pin_plan, "unkeep": _pin_plan, "backup": _backup_plan, "check": _check_plan,
               "find": _find_plan, "restore": _restore_plan, "files": _files_plan, "move-files": _files_move_plan,
               "backup-files": _files_backup_plan, "check-files": _files_check_plan}.get(kind)
    if builder is None:
        raise ValueError(f"no plan for {target}")
    builder(cluster, plan, rest)
    # Fold in the previews that ran: each says whether its step still does what the plan says.
    for index, step in enumerate(list(plan["steps"])):
        if step["kind"] in ("remove", "archive"):
            _bind_original(cluster, plan, step)
        name = str(index)
        if not step["preview_now"] or name not in previews:
            continue
        document, rc = previews[name]
        verdict, reason = assess(step, document, rc, cluster.names, initial=True)
        if verdict == "skip":
            step["skip"] = reason
            if kind == "cluster" and step["kind"] == "purge":
                # The next scan can still list this step until its own preview runs.
                plan.setdefault("skipped_purges", []).append([step["command"], step["facts"]])
        elif verdict != "same":
            plan["blocked"].append(f"Step {index + 1} cannot run as planned: {reason}.")
        else:
            refine(step, document, cluster)
    kept = [step for step in plan["steps"] if not step.get("skip")]
    for step in plan["steps"]:
        if step.get("skip"):
            plan["notes"].append(f"Not needed: {step['sentence'].split('. ')[0].rstrip('.')}; {step['skip']}.")
    plan["steps"] = kept
    plan["projected"] = [index for index, step in enumerate(kept) if step["projected"]]
    if kind != "find":
        describe_files(cluster, plan)
    return plan


def _serving_changes(cluster: Cluster, spec: str, entry: dict, manifest: str, kind: str, label: str,
                     released: set[str], length: int) -> tuple[list[str], list[str], dict[str, list[str]]]:
    """Describe this file set after the earlier steps have released their references."""
    changes, shared, grouped = [], [], {}
    for location in entry.get("locations") or []:
        bindings = location.get("bindings") or []
        own = [binding for binding in bindings if binding.get("spec_id") == spec]
        if not own:
            continue
        host = cluster.host(location["node_id"])
        others = sorted({binding["spec_id"] for binding in bindings if binding.get("spec_id")} -
                        {spec, *released})
        if others:
            shared.append(f"{host} shares files with " + _list([f"[{other[:length]}]" for other in others]))
        if kind == "purge":
            if location["kind"] == "home":
                retained = ". Original files stay in this step" if location.get("state") == "present" else ""
                changes.append(f"Release on {host}{retained}")
                grouped.setdefault("Release on", []).append(host)
            elif others:
                changes.append(f"Release on {host}. Shared files stay")
                grouped.setdefault("Keep shared files on", []).append(host)
            elif location.get("state") == "missing":
                changes.append(f"Release missing copy on {host}. Purge deletes its files if they return")
                grouped.setdefault("Release missing copies on", []).append(host)
            else:
                changes.append(f"Delete serving copy on {host}")
                grouped.setdefault("Delete copies on", []).append(host)
        elif any(binding.get("pinned") != (kind == "pin") for binding in own):
            changes.append(f"{label} on {host}")
            grouped.setdefault(label + " on", []).append(host)
        else:
            changes.append(f"Keep current protection on {host}")
            grouped.setdefault("Unchanged on", []).append(host)
    if kind == "purge":
        pending = [item for item in cluster.unfinished(spec)
                   if item.get("preparation_snapshot_manifest_id") == manifest]
        if pending:
            hosts = cluster.hosts(item["node_id"] for item in pending)
            clear = f"Clear {_count(len(pending), 'unfinished copy', 'unfinished copies')} on"
            changes.append(f"{clear} {hosts}")
            grouped.setdefault(clear, []).append(hosts)
    if not changes:
        changes.append("No recorded copies to change")
    return changes, shared, grouped


def describe_files(cluster: Cluster, plan: dict) -> None:
    """Identify the files and dependencies of each command, in execution order."""
    labels = {"archive": "Back up", "restore": "Restore originals", "verify": "Verify backup", "remove": "Remove originals",
              "move": "Move originals", "pin": "Protect", "unpin": "Remove protection", "purge": "Release"}
    details, brief, released = [], [], set()
    specs = list(dict.fromkeys(step["facts"]["spec"] for step in plan["steps"] if "spec" in step["facts"]))
    others = {other for step in plan["steps"] for other, _ in step["facts"].get("also_used_by", [])}
    for step in plan["steps"]:
        if step["kind"] in ("purge", "pin", "unpin"):
            others.update(binding["spec_id"] for _, location in cluster.bound(step["facts"]["spec"])
                          for binding in location["bindings"] if binding.get("spec_id"))
    length = id_width(set(specs) | others)
    plan["spec_width"] = length
    plan["specs"] = specs
    dependencies = []
    compact = len(specs) == 1 and len(members(cluster.catalog[specs[0]])) > 1
    if compact and any(step["kind"] == "purge" for step in plan["steps"]):
        # Keep the conditional deletion warning and exclude missing copies
        # from the estimate. Per-file sizes do not describe those steps.
        if _missing_copies(cluster, specs[0])[0] or _missing_stages(cluster, cluster.unfinished(specs[0])):
            compact = False
    plan["compact_sets"] = compact
    named = set()
    for number, step in enumerate(plan["steps"], 1):
        kind, facts = step["kind"], step["facts"]
        spec = facts.get("spec")
        if kind == "move":
            origin, destination = cluster.host(facts["from"]), cluster.host(facts["to"])
            if facts.get("reuse"):
                condition = (f"Keep the originals on {origin} until Pulsar verifies the existing files "
                             f"on {destination}.")
            else:
                condition = (f"Nothing is lost: the files on {origin} are deleted only after the copy "
                             f"on {destination} verifies.")
            plan["move_help"] = [condition, "If interrupted, check both machines before retrying."]
        whole = kind in ("purge", "pin", "unpin")
        groups = {}
        if spec:
            row = cluster.catalog[spec]
            files = members(row)
            role = facts.get("snapshot")
            if not whole and role not in files:
                raise ValueError("the file set is no longer part of this spec")
            if plan["intent"] in ("backup", "cluster"):
                groups = cluster.file_sets(spec)
            selected = files if whole else {role: files[role]}
            heading = f"Step {number} · Spec [{spec[:length]}]" + (" · all required file sets" if whole else "")
        else:
            manifest = facts["manifest"]
            selected = {None: cluster.entry(manifest) or {"snapshot_manifest_id": manifest}}
            if kind in ("archive", "move"):
                facts["model_key"] = model_key(selected[None])
            heading = f"Step {number} · Files without a recipe"
        details.append(heading)
        if facts.get("hub_path") and (kind == "remove" or (kind == "archive" and not plan["archive_first"])):
            details.append("Original folder " + clean(facts["hub_path"]))
        if facts.get("archive_root"):
            location = "Backup location " + clean(facts["archive_root"])
            details.append(location)
            if location not in brief:
                brief.append(location)
        for role, member in selected.items():
            if groups and role not in groups:
                continue  # The command for these files lists all their roles together.
            manifest = member.get("snapshot_manifest_id")
            entry = cluster.entry(manifest) or {}
            revision = member.get("model_commit") or entry.get("model_commit")
            model = clean(member.get("model_id") or entry.get("model_id") or "Unknown model")
            roles = groups.get(role, [role])
            label = f"{clean(_list(roles))} · {model}" if role else model
            if not whole and len(roles) > 1:
                facts["roles"] = roles
                if not _same_original(cluster, spec, roles, entry):
                    plan["blocked"].append(f"Could not confirm the same original files for {label}. Check the files again.")
            original = next((item for item in entry.get("locations") or [] if item.get("registered_home")), None)
            where = cluster.host(original["node_id"]) if original else "not confirmed"
            if kind == "archive" and facts.get("archive_action") == "verify":
                step["sentence"] = (f"Verify the originals of {label} on {where} and the existing backup. "
                                    "No files are copied or replaced.")
                step["summary"] = f"Verify the existing backup of {label}"
                facts["changes"] = "records the verified backup"
            elif not whole and role and kind != "restore":
                step["summary"] = f"{label} · {step['summary']}"
            if (spec, role) in named:
                details.append(label)
            else:
                named.add((spec, role))
                placement = f"Original files on {where}" if original and kind != "restore" else "Original files unknown"
                if kind == "purge":
                    placement = _original_files(cluster, original)
                details.extend([f"{label} · {placement}",
                                f"Revision {clean(revision) if revision else 'unknown'}",
                                f"Manifest {clean(manifest) if manifest else 'unknown'}"])
            size = _size(entry.get("payload_bytes"))
            if whole:
                changes, shared, grouped = _serving_changes(cluster, spec, entry, manifest, kind, labels[kind],
                                                             released, length)
            else:
                action = "Verify existing backup" if facts.get("archive_action") == "verify" else labels[kind]
                changes, shared, grouped = [action], [], {}
            details.extend(changes + shared)
            if compact:
                if whole:
                    actions = [f"{action} {_list(hosts)}" for action, hosts in grouped.items()]
                    brief.append(f"{label} · {size} each. " + ". ".join((actions or changes) + shared))
                elif kind == "move":
                    brief.append(f"{label} · Move originals from {where} to {cluster.host(facts['to'])} ({size})")
                    brief.append("Verify and reuse destination files." if facts.get("reuse") else "Copy and verify.")
                    brief.append("Delete originals only after verification.")
                elif kind == "restore":
                    brief.append(step["sentence"])
                elif kind == "verify":
                    brief.append(f"{label} · Verify backup ({size})")
                elif kind == "archive":
                    mode = facts.get("archive_action")
                    if mode == "verify":
                        brief.append(f"{label} · Verify originals on {where} and existing backup ({size}). No copy.")
                    elif mode == "copy":
                        brief.append(f"{label} · Copy from {where} to a new backup ({size}).")
                    else:
                        brief.append(f"{label} · Verify the backup if present. Only copy from {where} if absent ({size}).")
                else:
                    brief.append(f"{label} · Remove originals on {where} ({size})")
            elif role or len(specs) > 1 or shared:
                prefix = f"[{spec[:length]}] " if len(specs) > 1 else ""
                brief.append(prefix + label + " · " + ". ".join(changes + shared))
            if facts.get("also_used_by"):
                users = [f"[{other[:length]}] ({clean(name)})" for other, name in facts["also_used_by"]]
                line = f"{label} · Originals also needed by " + _list(users)
                details.append(line)
                brief.append(line)
                dependencies.append(line)
        if kind == "purge":
            released.add(spec)
    plan["file_details"], plan["file_summary"] = details, brief
    if compact and plan["intent"] == "cluster":
        plan["compact_removal"] = _compact_removal(cluster, plan, specs[0])
        if plan["compact_removal"]:
            plan["compact_removal"].extend(dependencies)


def _compact_removal(cluster: Cluster, plan: dict, spec: str) -> list[str] | None:
    """Name each machine once for a single spec with private serving copies."""
    if any(step["kind"] == "archive" for step in plan["steps"]) or cluster.unfinished(spec):
        return None
    purges = [step for step in plan["steps"] if step["kind"] == "purge"]
    if len(purges) != 1 or not purges[0]["facts"]["copies"]:
        return None
    lines = []
    deletes_copies = False
    for role, roles in cluster.file_sets(spec).items():
        member = members(cluster.catalog[spec])[role]
        manifest = member.get("snapshot_manifest_id")
        originals = [step["facts"]["node"] for step in plan["steps"]
                     if step["kind"] == "remove" and step["facts"]["manifest"] == manifest]
        deleted, released = [], []
        for node, files, _, _, home, _, action, remaining in purges[0]["facts"]["copies"]:
            if files != manifest:
                continue
            if remaining:
                return None
            if home:
                released.append(node)
            elif action == "remove-copy":
                deleted.append(node)
        if len(originals) != 1 or released != originals:
            return None
        where = f"original {cluster.host(originals[0])}"
        if deleted:
            deletes_copies = True
            where += " · copies " + ", ".join(cluster.host(node) for node in cluster.ordered(deleted))
        size = _size(cluster.snapshot_size(spec, role))
        lines.append(f"{clean(_list(roles))} · {clean(member['model_id'])} · {size} each · {where}")
    if deletes_copies:
        lines.append("Release references. Delete listed serving copies, then originals. Keep backups.")
    else:
        lines.append("Release references. Delete originals only. Keep backups.")
    if any(kind == "verified" for kind, _ in cluster.archives(spec).values()):
        lines.append(plan["footer"][0])
    else:
        lines.append(f"No complete backup confirmed. Recovery needs a download ({_size(cluster.size(spec))}).")
    lines.append("Later steps are estimates. Completed steps stay done.")
    return lines


def _offer_backup(cluster: Cluster, plan: dict, *, verified: bool) -> None:
    # A failed verification can leave the old receipt intact. From Home,
    # always offer a fresh check of each backup before removing the originals.
    if plan["archive_first"] or (verified and not cluster.caller):
        return
    if cluster.caller or cluster.archive_location == "configured":
        plan["choices"].append(("archive-first", "Back it up first, then remove it"))
    if cluster.caller:
        plan["machines"] = [[node, cluster.host(node)] for node in cluster.names.order]
        if not cluster.archive_root:
            plan["notes"].append("Back up first, then remove… opens the archive settings before review.")
    elif cluster.archive_location != "configured":
        plan["notes"].append("Backing it up first needs the archive location; Cluster… → Settings… sets it.")


def check_removal_selection(cluster: Cluster, selected: dict, plan: dict, *, before_previews: bool = False) -> None:
    """The editor may have been open while files, their users or membership changed."""
    from model_library.file_inventory import OUTSIDE_MEMBERSHIP
    current = [node["node_id"] for node in cluster.nodes if node.get("error") != OUTSIDE_MEMBERSHIP]
    if (not current or current != cluster.names.order or not all(cluster.current_machine(node) for node in current)
            or cluster.files.get("issues") != [] or not cluster.archive_root):
        raise ValueError("could not confirm every machine, its files and the archive location. Refresh before retrying")

    def removal_steps(review, *, pending=False):
        # Permit only the same skipped purge to reach its read-only preview.
        # Compare all remaining steps again before offering confirmation.
        skipped = selected.get("skipped_purges", []) if pending else []
        return [(step["command"], step["facts"]) for step in review["steps"]
                if step["kind"] != "archive"
                and not (step["kind"] == "purge" and [step["command"], step["facts"]] in skipped)]

    if (not isinstance(selected, dict) or selected.get("kind") != PLAN_KIND or selected.get("blocked")
            or selected.get("target") != plan["target"] or plan["intent"] not in ("cluster", "files")
            or selected.get("machines") != [[node, cluster.host(node)] for node in current]
            or not any(step["kind"] == "archive" for step in plan["steps"])
            or removal_steps(selected) != removal_steps(plan, pending=before_previews)):
        raise ValueError("the removal or backup choices changed. Review the files again")


def after_backup(cluster: Cluster, approved: dict) -> str:
    """Rebuild removal from the new scan. Successful backup commands alone cannot authorize it."""
    if not approved.get("archive_first") or approved.get("intent") not in ("cluster", "files"):
        return "the backup plan is missing"
    from model_library.file_inventory import OUTSIDE_MEMBERSHIP
    current = [node["node_id"] for node in cluster.nodes if node.get("error") != OUTSIDE_MEMBERSHIP]
    if (not current or current != cluster.names.order or len(set(current)) != len(current)
            or cluster.unread or cluster.files.get("issues") != []):
        return "the new file scan could not confirm every saved machine and its records"
    backups = [step["facts"] for step in approved["steps"] if step["kind"] == "archive"]
    roots = {facts.get("archive_root") for facts in backups}
    old = [step for step in approved["steps"] if step["kind"] != "archive"]
    required = {step["facts"].get("manifest") for step in old if step["kind"] == "remove"}
    if (cluster.archive_location != "configured" or not required or None in required or len(roots) != 1
            or not cluster.archive_root or roots != {cluster.archive_root}
            or {row.get("manifest") for row in backups} != required):
        return "the backup location or the required file sets could not be confirmed"
    for manifest in sorted(required):
        entry = cluster.entry(manifest)
        record = (entry or {}).get("archive")
        if cluster.backup_age(record, manifest) is None:
            return f"no verified backup was confirmed for file set [{manifest[:12]}]. Check the backup location"
    if approved["intent"] == "cluster":
        spec = approved["target"].partition(":")[2]
        if spec not in cluster.catalog or any(kind != "verified" for kind, _ in cluster.archives(spec).values()):
            return "the latest check does not confirm all backups"
    fresh = compose(cluster, approved["target"])
    if fresh["blocked"]:
        return " ".join(fresh["blocked"]).rstrip(".")
    if {step["facts"].get("manifest") for step in fresh["steps"] if step["kind"] == "remove"} != required:
        return "the required file sets changed after backup"
    # The archive itself changes the recovery text. Reevaluate the remaining
    # commands, their affected copies, sizes, dependencies and locations.
    def scope(steps):
        return [(s["command"], s["facts"], s["sentence"]) for s in steps]
    return "same" if scope(old) == scope(fresh["steps"]) else "changed"


def _spec(cluster: Cluster, spec: str) -> dict:
    if spec not in cluster.catalog:
        raise ValueError("that recipe is not in the catalog")
    return cluster.catalog[spec]


def _copy_scope(cluster: Cluster, spec: str, *, purge: bool) -> list[list] | None:
    """Each recorded copy of this recipe, including every file set on the same machine."""
    copies = []
    manifests = set(cluster.manifests(spec).values())
    for entry, location in cluster.bound(spec):
        bindings = location["bindings"]
        own = [row for row in bindings if row.get("spec_id") == spec]
        if len(own) != 1 or type(own[0].get("pinned")) is not bool:
            return None
        home = location["kind"] == "home"
        path = location.get("path")
        if path is None and location.get("state") == "missing":
            # Discovery cannot read the payload path from a missing directory.
            # Use only its own validated binding, never a path from another copy.
            from model_library.state import StorageError, validate_view
            try:
                record = validate_view(own[0])
            except StorageError:
                return None
            if (record["node_id"] != location.get("node_id") or record["hub_path"] != location.get("hub_path")
                    or record["snapshot_manifest_id"] != entry.get("snapshot_manifest_id")
                    or record["is_home_view"] != home):
                return None
            path = record["path"]
        identity = [location.get("node_id"), entry.get("snapshot_manifest_id"), location.get("hub_path"), path]
        if (not all(isinstance(value, str) and value for value in identity) or identity[1] not in manifests
                or not location.get("bindings_observed") or location.get("kind") not in ("home", "prepared")):
            return None
        key = [*identity, home, own[0]["pinned"]]
        if purge:
            key += ["release-binding" if home or len(bindings) > 1 else "remove-copy", len(bindings) - 1]
        copies.append(key)
    return sorted(copies)


def _preview_scope(views, spec: str, actions=None) -> list[list] | None:
    """Pair Purge's ordered actions with their own records before comparing them to the scan."""
    if not isinstance(views, list) or (actions is not None and len(views) != len(actions)):
        return None
    copies = []
    for index, view in enumerate(views):
        if not isinstance(view, dict) or view.get("spec_id") != spec:
            return None
        identity = [view.get("node_id"), view.get("snapshot_manifest_id"), view.get("hub_path"), view.get("path")]
        if (not all(isinstance(value, str) and value for value in identity)
                or type(view.get("is_home_view")) is not bool or type(view.get("pinned")) is not bool):
            return None
        key = [*identity, view["is_home_view"], view["pinned"]]
        if actions is not None:
            action = actions[index]
            if action.get("node_id") != identity[0] or type(action.get("retained_bindings")) is not int:
                return None
            key += [action["action"], action["retained_bindings"]]
        copies.append(key)
    return sorted(copies)


def _pending_copies(items, spec: str, *, scan: bool) -> list[list[str]] | None:
    """Match the staging directory in the file scan to the transaction Purge will clear."""
    if not isinstance(items, list):
        return None
    prefix = "preparation_" if scan else ""
    copies = []
    for item in items:
        if not isinstance(item, dict) or item.get(prefix + "spec_id") != spec:
            return None
        key = [item.get("node_id"), item.get("path" if scan else "stage"), item.get(prefix + "snapshot_manifest_id")]
        if not all(isinstance(value, str) and value for value in key) or key in copies:
            return None
        copies.append(key)
    return sorted(copies)


def _missing_copies(cluster: Cluster, spec: str) -> tuple[list[str], str]:
    """Purge releases missing copies too. Their directories contribute no measured bytes."""
    missing = [location["node_id"] for _, location in cluster.bound(spec)
               if location.get("state") == "missing" and location["kind"] == "prepared"
               and len(location["bindings"]) == 1]
    if not missing:
        return [], ""
    return missing, (f" Release {_count(len(missing), 'missing copy', 'missing copies')} on "
                     f"{cluster.hosts(missing)}. If the recorded files are back, Purge deletes them.")


def _missing_stages(cluster: Cluster, unfinished: list[dict]) -> str:
    from model_library.file_discovery import MISSING_STAGE
    missing = [item["node_id"] for item in unfinished if item.get("reason") == MISSING_STAGE]
    if not missing:
        return ""
    return (f" No staging directory was found for {_count(len(missing), 'record', 'records')} on "
            f"{cluster.hosts(missing)}. Purge clears those records and any matching files at their destinations.")


def _purge_plan(cluster: Cluster, plan: dict, spec: str) -> None:
    _spec(cluster, spec)
    fact = purge_facts(cluster, spec) or {"freed": {}, "total": 0, "unfinished": [],
                                          "pinned_on": [], "in_use_on": []}
    name = cluster.name(spec)
    clear = plan["intent"] == "clear"
    missing, release = ([], "") if clear else _missing_copies(cluster, spec)
    unfinished = fact["unfinished"]
    release += _missing_stages(cluster, unfinished)
    if clear:
        where = cluster.hosts(item["node_id"] for item in unfinished)
        plan["title"] = f"Clear unfinished copies of {name}"
        sentence = (f"Clear {_count(len(unfinished), 'unfinished copy', 'unfinished copies')} of {name} on {where} "
                    f"({STATUS_WORDS['size-unknown']}). Pulsar does not serve from a copy that never finished")
        sentence += (". This step deletes nothing else for this recipe." if cluster.caller else
                     ", and Purge, which clears it, deletes nothing else for this recipe.")
        changes = f"deletes unfinished copies on {where}"
    else:
        where = cluster.hosts(fact["freed"])
        plan["title"] = f"Remove {name} from {where}"
        sentence = (f"Delete the copies of {name} on {where} ({_size(fact['total'])})"
                    + (f" and clear {_count(len(unfinished), 'unfinished copy', 'unfinished copies')}"
                       if unfinished else "") + ".")
        changes = f"deletes copies on {where}"
    plan["steps"].append(_step("purge", sentence + release, ["./pulsar", "model", "purge", spec, "--yes"],
                               ["./pulsar", "model", "purge", spec, "--plan", "--json"],
                               {"spec": spec, "nodes": list(fact["freed"]) + missing, "clear": clear,
                                "changes": changes,
                                "copies": _copy_scope(cluster, spec, purge=True),
                                "pending": _pending_copies(unfinished, spec, scan=True)},
                               authority=True, entries=cluster.entries))
    if fact["pinned_on"]:
        hosts = cluster.hosts(fact["pinned_on"])
        reason = (f"Serving copies of {name} are protected on {hosts}. Remove protection first." if cluster.caller else
                  f"{name} is kept on {hosts}. Stop keeping it first; this plan never does that on its own.")
        plan["blocked"].append(reason)
    if fact.get("unknown_on") and not cluster.unread:
        plan["blocked"].append(f"Its files on {cluster.hosts(fact['unknown_on'])} could not be fully checked, so what "
                               f"this would delete there is unknown. Choose {cluster.action('Look again')}.")
    for text, _ in _users_text(cluster, spec, [item for item in fact.get("users") or []]):
        plan["blocked"].append(text)
    kept = "Backups stay in place." if cluster.caller else "Its archive is kept."
    effect = "Nothing else is deleted." if clear else _after_copy_removal(cluster, spec, plan=True)
    plan["footer"] = [f"{effect} {kept}"]
    plan["done"] = (f"the unfinished copies of {name} are cleared" if clear else f"{name} is removed from {where}")


def _after_purges(cluster: Cluster, specs: list[str]) -> Cluster:
    """CLUSTER as the scan would read once Purge ran for SPECS: their bindings are gone, and so is
    each prepared copy only they used. A copy another recipe shared with them alone is then that
    recipe's own, which its Purge deletes. CLUSTER itself is not changed."""
    if not specs:
        return cluster
    snapshots = []
    for entry in cluster.snapshots:
        locations = []
        for location in entry.get("locations") or []:
            bindings = location.get("bindings") or []
            left = [binding for binding in bindings if binding.get("spec_id") not in specs]
            if bindings and not left and location.get("kind") == "prepared":
                continue
            locations.append({**location, "bindings": left})
        snapshots.append({**entry, "locations": locations})
    later = copy.copy(cluster)
    later.snapshots = snapshots
    later.by_manifest = {entry["snapshot_manifest_id"]: entry for entry in snapshots}
    return later


def _same_original(cluster: Cluster, spec: str, roles: list[str], entry: dict) -> bool:
    """Shared roles can use a single command only for the same registered originals."""
    homes = [item for item in entry.get("locations") or [] if item.get("registered_home")]
    if (len(homes) != 1 or homes[0].get("state") != "present" or not cluster.current_machine(homes[0]["node_id"])
            or not model_recipes(cluster, entry, include_historical=True)):
        return False
    for name in roles:
        recorded = cluster.catalog[spec]["snapshots"][name].get("home") or {}
        if any(key in recorded and recorded[key] != homes[0].get(key) for key in ("node_id", "hub_path", "path")):
            return False
    return True


def _cluster_plan(cluster: Cluster, plan: dict, spec: str) -> None:
    row = _spec(cluster, spec)
    facts = {other: purge_facts(cluster, other) for other in cluster.catalog}
    purged, why = cluster_set(cluster, spec, facts)
    locations = cluster.homes(spec)
    homes = {role: locations[role] for role in cluster.file_sets(spec)}
    manifests = frozenset(cluster.manifests(spec).values())
    recipes = sorted(set(purged or []) | {other for other in cluster.catalog
                                          if frozenset(cluster.manifests(other).values()) == manifests})
    name = cluster.model_name(recipes)
    plan["title"] = f"Remove {name} from the cluster"
    if purged is None:
        if cluster.caller:
            reason = why or "a recipe that uses these files is protected or in use"
            plan["blocked"].append(f"Cannot remove the original files because {reason}.")
        else:
            plan["blocked"].append(f"Its home cannot go: {why or 'a recipe that uses these files is kept or in use'}.")
        purged = []
    if not all(homes.values()):
        plan["blocked"].append("Some original files have no recorded location." if cluster.caller else
                               "Not every set of its files has a home on the cluster.")
    archives = cluster.archives(spec)
    unarchived = [snapshot for snapshot, (kind, _) in archives.items() if kind != "verified"]
    if archive_first := plan["archive_first"]:
        if cluster.archive_location != "configured":
            plan["blocked"].append("Backing it up needs the archive location; Cluster… → Settings… sets it.")
        # A receipt cannot confirm that the backup is still there. Archive create
        # verifies each existing backup and copies only missing sets.
        for snapshot, location in homes.items():
            if not location:
                continue
            size = _size(cluster.snapshot_size(spec, snapshot))
            args = _snapshot_args(row, snapshot)
            plan["steps"].append(_step(
                "archive", _backup_sentence(cluster, _what(row, snapshot), location["node_id"], size),
                ["./pulsar", "model", "archive", "create", spec, *args, "--yes"],
                ["./pulsar", "model", "archive", "create", spec, *args, "--plan", "--json"],
                {"spec": spec, "snapshot": snapshot, "node": location["node_id"], "changes": "writes the archive",
                 "manifest": cluster.manifests(spec)[snapshot]},
                authority=False, entries=cluster.entries))
    for index, other in enumerate(purged):
        # Each Purge finds the bindings the steps before it left. A copy two of these recipes share
        # is released by the first and deleted by the last, so the last one's step names that node.
        remaining = _after_purges(cluster, purged[:index])
        fact = purge_facts(remaining, other)
        if not fact:
            continue
        where = cluster.hosts(fact["freed"]) if fact["freed"] else "its nodes"
        clear = (f" and clear {_count(len(fact['unfinished']), 'unfinished copy', 'unfinished copies')}"
                 if fact["unfinished"] else "")
        missing, release = _missing_copies(remaining, other)
        release += _missing_stages(cluster, fact["unfinished"])
        if fact["freed"]:
            sentence = f"Delete the copies of {cluster.name(other)} on {where} ({_size(fact['total'])}){clear}."
        elif missing:
            sentence = f"Release the copies of {cluster.name(other)}{clear}."
        else:
            # Its copies are the home or shared with another recipe here: Purge only lets go of them.
            sentence = (f"Release the copies of {cluster.name(other)}{clear}; their files stay for the steps after "
                        "it, and this step deletes none.")
        plan["steps"].append(_step(
            "purge", sentence + release,
            ["./pulsar", "model", "purge", other, "--yes"], ["./pulsar", "model", "purge", other, "--plan", "--json"],
            {"spec": other, "nodes": list(fact["freed"]) + missing, "clear": False,
             "changes": f"deletes copies on {where}",
             "before": _copy_scope(cluster, other, purge=True), "copies": _copy_scope(remaining, other, purge=True),
             "pending": _pending_copies(fact["unfinished"], other, scan=True)},
            authority=True, entries=cluster.entries))
    later = bool(plan["steps"])
    for snapshot, location in homes.items():
        if not location:
            continue
        size = _size(cluster.snapshot_size(spec, snapshot))
        args = _snapshot_args(row, snapshot)
        what = _what(row, snapshot)
        summary, sentence = _remove_originals(cluster, what, cluster.host(location["node_id"]), size)
        plan["steps"].append(_step(
            "remove", sentence,
            ["./pulsar", "model", "remove", spec, *args, "--yes"],
            ["./pulsar", "model", "remove", spec, *args, "--plan", "--json"],
            {"spec": spec, "snapshot": snapshot, "node": location["node_id"], "changes": "deletes the home",
             "manifest": cluster.manifests(spec)[snapshot]},
            authority=True, now=not later, entries=cluster.entries, summary=summary))
    plan["footer"].append(archive_after(cluster, spec, plan=True, archive_first=archive_first))
    _offer_backup(cluster, plan, verified=not unarchived)
    plan["footer"].append("No archive is deleted. If a step fails, the steps before it stay done and the plan "
                          "stops there.")
    plan["done"] = f"{name} is removed from the cluster"


def _move_step(cluster: Cluster, plan: dict, name: str, what: str, source: str, node: str, size: str,
               command: list[str], preview: list[str], files: dict) -> None:
    origin, destination = cluster.host(source), cluster.host(node)
    room = home_room(cluster, node)
    capacity = f"{_size(room)} free after reserve" if room is not None else "free space unknown"
    title = f"Move {what} of {name} from {origin} to {destination} ({size})."
    plan["steps"].append(_step(
        "move", f"{title} Pulsar copies the files to {destination}, verifies them, then deletes them on {origin}.",
        command, preview, {**files, "from": source, "to": node, "changes": f"frees {size} on {origin}"},
        authority=True, entries=cluster.entries, summary=title.rstrip(".")))
    plan["footer"] = [f"{destination} · {capacity}. Dependent copies block the move."]
    plan["done"] = f"the files of {name} are on {destination}"


def _move_plan(cluster: Cluster, plan: dict, rest: str) -> None:
    choice = None
    if rest.startswith("spec:"):
        _, spec, role, rest = rest.split(":", 3)
        choice = (spec, role or None)
    manifest, _, node = rest.partition(":")
    entry = cluster.entry(manifest)
    if entry is None:
        raise ValueError("those files are not in the scan")
    home = next((location for location in entry.get("locations") or [] if location.get("registered_home")), None)
    eligible = move_specs(cluster, entry, node)
    if not choice and len(eligible) > 1:
        raise ValueError("select a recipe for these shared files")
    if home is None or not eligible or (choice and choice not in eligible):
        raise ValueError("those files cannot be moved there")
    spec, snapshot = choice or eligible[0]
    if cluster.manifests(spec).get(snapshot) != manifest:
        raise ValueError("the selected recipe no longer uses this file set")
    row = cluster.catalog[spec]
    name = cluster.name(spec)
    source, size = home["node_id"], _size(entry.get("payload_bytes"))
    plan["title"] = f"Move the files of {name} to {cluster.host(node)}"
    args = _snapshot_args(row, snapshot)
    command = ["./pulsar", "model", "move", spec, *args, "--node", cluster.names.selector(node)]
    _move_step(cluster, plan, name, _what(row, snapshot), source, node, size, [*command, "--yes"],
               [*command, "--plan", "--json"], {"spec": spec, "snapshot": snapshot, "manifest": manifest})
    others = sorted({item["spec_id"] for item in entry.get("catalog_specs") or [] if item.get("spec_id")} - {spec})
    if others:
        plan["footer"].insert(0, "These originals are also used by " +
                              _list([f"[{other[:12]}]" for other in others]) + ".")


def _files_command(action: list[str], item: dict, *extra: str) -> tuple[list[str], list[str]]:
    """(command, preview) of ACTION for a home no recipe uses: its saved manifest file selects it."""
    command = ["./pulsar", "model", *action, "--manifest", item["file"], *extra]
    return [*command, "--yes"], [*command, "--plan", "--json"]


def _remove_originals(cluster: Cluster, what: str, host: str, size: str) -> tuple[str, str]:
    if cluster.caller:
        summary = f"Delete original files on {host} ({size}) for {what}"
        return summary, summary + "."
    summary = f"Delete the home of {what} on {host} ({size})"
    return summary, summary + ", the copy Pulsar downloaded or restored and keeps."


def _backup_sentence(cluster: Cluster, what: str, node: str, size: str) -> str:
    if cluster.caller:
        return (f"Back up {what} from {cluster.host(node)} ({size}). "
                "Pulsar verifies an existing backup without replacing it.")
    return (f"Copy {what} from its home on {cluster.host(node)} into the archive ({size}). "
            "An archive already there is verified, never replaced.")


def _files_archive_step(cluster: Cluster, item: dict) -> dict:
    command, preview = _files_command(["archive", "create"], item)
    sentence = _backup_sentence(cluster, f"the files of {item['name']}", item["node"], _size(item["size"]))
    return _step("archive", sentence, command, preview,
                 {"manifest": item["id"], "node": item["node"], "changes": "writes the archive"},
                 authority=False, entries=cluster.entries)


def _files_plan(cluster: Cluster, plan: dict, manifest: str) -> None:
    """Remove a home no recipe in the catalog uses, with its archive made first when asked."""
    item = loose_home(cluster, manifest)
    host, size = cluster.host(item["node"]), _size(item["size"])
    plan["title"] = f"Remove {item['name']} from the cluster"
    if item["stays"]:
        what = "Cannot remove the original files" if cluster.caller else "Its home cannot go"
        plan["blocked"].append(f"{what}: {item['stays']}.")
    archive_first = plan["archive_first"] and (not item["archived"] or bool(cluster.caller))
    if archive_first:
        if cluster.archive_location != "configured":
            plan["blocked"].append("Backing it up needs the archive location; Cluster… → Settings… sets it.")
        plan["steps"].append(_files_archive_step(cluster, item))
    command, preview = _files_command(["remove"], item)
    summary, sentence = _remove_originals(cluster, item["name"], host, size)
    plan["steps"].append(_step(
        "remove", sentence, command, preview,
        {"manifest": item["id"], "node": item["node"], "changes": "deletes the home"},
        authority=True, entries=cluster.entries, summary=summary))
    plan["footer"].append(files_archive_after(cluster, item, plan=True, archive_first=archive_first))
    _offer_backup(cluster, plan, verified=item["archived"])
    plan["footer"].append("No archive is deleted, and the saved manifest file stays. If a step fails, the steps "
                          "before it stay done and the plan stops there.")
    plan["done"] = f"{item['name']} is removed from the cluster"


def _files_move_plan(cluster: Cluster, plan: dict, rest: str) -> None:
    manifest, _, node = rest.partition(":")
    item = loose_home(cluster, manifest)
    source, size = item["node"], _size(item["size"])
    if not any(known["node_id"] == node for known in cluster.nodes) or node == source:
        raise ValueError("those files cannot be moved there")
    plan["title"] = f"Move the files of {item['name']} to {cluster.host(node)}"
    if item["stays"]:
        plan["blocked"].append(f"Its home cannot move: {item['stays']}.")
    command, preview = _files_command(["move"], item, "--node", cluster.names.selector(node))
    _move_step(cluster, plan, item["name"], "the files", source, node, size, command, preview,
               {"manifest": item["id"]})


def _files_backup_plan(cluster: Cluster, plan: dict, manifest: str) -> None:
    item = loose_home(cluster, manifest)
    plan["title"] = f"Back up {item['name']}"
    if cluster.archive_location != "configured":
        plan["blocked"].append("Backups need the archive location; Cluster… → Settings… sets it.")
    if item["archived"]:
        plan["notes"].append(f"Archived already; {_archive_words(item)}. {cluster.action(CHECK_LABEL)} checks it again.")
    else:
        plan["steps"].append(_files_archive_step(cluster, item))
    plan["footer"] = ["Original files stay in place. No backup is replaced or deleted." if cluster.caller else
                      "Nothing on the nodes changes. No archive is replaced or deleted."]
    plan["done"] = f"{item['name']} is backed up"


def _verify_sentence(cluster: Cluster, what: str, size: str) -> str:
    if cluster.caller:
        return f"Verify the backup of {what} ({size}) against the expected file hashes. This can take a while."
    return (f"Read the archive of {what} ({size}) and compare it with its expected file hashes. This can take "
            "a while; nothing is changed.")


def _files_check_plan(cluster: Cluster, plan: dict, manifest: str) -> None:
    item = loose_home(cluster, manifest)
    plan["title"] = cluster.verify_label(item["name"], single=True)
    if cluster.archive_location != "configured":
        plan["blocked"].append("Checking archives needs the archive location; Cluster… → Settings… sets it.")
    if not item["archived"]:
        plan["notes"].append(f"No archive recorded; {cluster.action(BACKUP_LABEL)} makes one.")
    else:
        plan["steps"].append(_step(
            "verify", _verify_sentence(cluster, item["name"], _size(item["size"])),
            ["./pulsar", "model", "archive", "verify", "--manifest", item["file"]], None,
            {"manifest": item["id"], "changes": "nothing"}, authority=False, entries=cluster.entries))
    noun = "backup" if cluster.caller else "archive"
    plan["footer"] = [f"Nothing is changed. If the {noun} does not match, Pulsar says so and the plan stops there."]
    plan["done"] = f"the {noun} of {item['name']} matched its expected file hashes"


def _pin_plan(cluster: Cluster, plan: dict, spec: str) -> None:
    _spec(cluster, spec)
    name = cluster.name(spec)
    pin = plan["intent"] == "keep"
    pinned, loose = cluster.kept(spec)
    nodes = loose if pin else pinned
    where = cluster.hosts(nodes) or ("its serving machines" if cluster.caller else "its serving nodes")
    if cluster.caller:
        if pin:
            plan["title"] = f"Protect serving copies of {name}"
            sentence = (f"Check and protect the serving copies of {name} on {where}. "
                        "Free up space… cannot remove these copies while they are protected.")
        else:
            plan["title"] = f"Remove protection from {name}"
            sentence = (f"Remove protection from the serving copies of {name} on {where}. "
                        "Free up space… can then offer to remove them.")
    elif pin:
        plan["title"] = f"Keep {name} on the cluster"
        sentence = (f"Keep the copies of {name} on {where}: Pulsar marks them as kept (pins them), so Free up "
                    "space… never offers them and Purge refuses them until you stop keeping it. It checks them "
                    "first; nothing is copied or deleted.")
    else:
        plan["title"] = f"Stop keeping {name}"
        sentence = (f"Stop keeping the copies of {name} on {where}: Pulsar unmarks them (unpins them), so Free "
                    "up space… can offer to remove them. Nothing is deleted now.")
    verb = "pin" if pin else "unpin"
    plan["steps"].append(_step(verb, sentence, ["./pulsar", "model", verb, spec, "--yes"],
                               ["./pulsar", "model", verb, spec, "--plan", "--json"],
                               {"spec": spec, "nodes": nodes, "changes": f"marks copies on {where}",
                                "copies": _copy_scope(cluster, spec, purge=False)},
                               authority=False, entries=cluster.entries))
    if not pinned and not loose and cluster.caller:
        plan["blocked"].append(f"{name} has no serving copies. {cluster.action(READY_LABEL)} makes them.")
    elif not pinned and not loose:
        plan["blocked"].append(f"{name} has no copies on its serving nodes to keep; {cluster.action(READY_LABEL)} "
                               "makes them.")
    plan["footer"] = ["Nothing is copied or deleted."]
    if cluster.caller:
        plan["done"] = f"serving copies of {name} are protected" if pin else f"removed protection from {name}"
    else:
        plan["done"] = f"{name} is kept on the cluster" if pin else f"{name} is no longer kept"


def _restore_plan(cluster: Cluster, plan: dict, target: str) -> None:
    """Each file set has its own read-only preview and locked restore."""
    spec, node, files = archive_restore.selected(cluster, target)
    row = cluster.catalog[spec]
    host = cluster.host(node)
    plan["title"] = f"Restore {cluster.name(spec)}"
    remaining = sum(item["total_bytes"] for item in files)
    for item in files:
        roles = " and ".join(role or "target" for role in item["roles"])
        what = f"{clean(roles)} · {clean(item['model_id'])}"
        role = item["roles"][0]
        command = ["./pulsar", "model", "restore", spec, *_snapshot_args(row, role),
                   "--node", cluster.names.selector(node)]
        size = item["total_bytes"]
        facts = {"spec": spec, "snapshot": role, "manifest": item["snapshot_manifest_id"], "node": node,
                 "hostname": cluster.hostname(node), "size": size, "count": item["file_count"],
                 "remaining": remaining,
                 "archive_root": cluster.archive_root, "changes": f"restores original files on {host}"}
        plan["steps"].append(_step(
            "restore", f"Restore {what} to {host} ({_size(size)}).",
            [*command, "--yes"], [*command, "--plan", "--json"], facts,
            authority=False, entries=cluster.entries, summary=f"Restore {what} to {host}"))
        remaining -= size
    plan["footer"] = ["Pulsar found matching archive manifests. Each restore checks every file hash before copying.",
                      "Completed restores stay on disk if a later step fails. No service starts. No archive is deleted."]
    plan["done"] = f"restored the selected files of {cluster.name(spec)} to {host}"


def _backup_plan(cluster: Cluster, plan: dict, spec: str) -> None:
    row = _spec(cluster, spec)
    name = cluster.name(spec)
    plan["title"] = f"Back up {name}"
    if cluster.archive_location != "configured":
        plan["blocked"].append("Backups need the archive location; Cluster… → Settings… sets it.")
    homes = cluster.homes(spec)
    archives = cluster.archives(spec)
    copied, skipped = [], []
    for snapshot, roles in cluster.file_sets(spec).items():
        what = _what(row, snapshot)
        if all(archives[role][0] == "verified" for role in roles):
            skipped.extend(clean(role) for role in roles if role)
            age = archives[snapshot][1]
            plan["notes"].append(f"{what[0].upper() + what[1:]}: archived already, verified "
                                 f"{age_text(age) if age is not None else '(age unknown)'}; {cluster.action(CHECK_LABEL)} checks "
                                 "it again.")
            continue
        location = homes.get(snapshot)
        if not location:
            if cluster.caller:
                plan["blocked"].append(f"Missing original files for {what}. A complete backup needs all file sets.")
            else:
                plan["blocked"].append(f"{what[0].upper() + what[1:]}: no home on the cluster to copy from, so this "
                                       "model cannot be backed up whole.")
            continue
        copied.extend(clean(role) for role in roles if role)
        size = _size(cluster.snapshot_size(spec, snapshot))
        args = _snapshot_args(row, snapshot)
        plan["steps"].append(_step(
            "archive", _backup_sentence(cluster, what, location["node_id"], size),
            ["./pulsar", "model", "archive", "create", spec, *args, "--yes"],
            ["./pulsar", "model", "archive", "create", spec, *args, "--plan", "--json"],
            {"spec": spec, "snapshot": snapshot, "node": location["node_id"], "changes": "writes the archive",
             "manifest": cluster.manifests(spec)[snapshot]},
            authority=False, entries=cluster.entries))
    effect = ("Original files stay in place. No backup is replaced or deleted." if cluster.caller else
              "Nothing on the nodes changes. No archive is replaced or deleted.")
    plan["footer"] = [effect + " If a step fails, the steps before it stay done and the plan stops there."]
    plan["done"] = f"{name} is backed up"
    if copied and skipped:
        plan["done"] = (f"backed up {_list(copied)} for {name}. "
                        f"Pulsar did not recheck the backup for {_list(skipped)}")


def _check_plan(cluster: Cluster, plan: dict, spec: str) -> None:
    row = _spec(cluster, spec)
    name = cluster.name(spec)
    plan["title"] = cluster.verify_label(name)
    if cluster.archive_location != "configured":
        plan["blocked"].append("Checking archives needs the archive location; Cluster… → Settings… sets it.")
    for snapshot, (kind, _) in cluster.archives(spec).items():
        what = _what(row, snapshot)
        if kind not in ("verified", "present"):
            plan["notes"].append(f"{what[0].upper() + what[1:]}: no archive recorded; {cluster.action(BACKUP_LABEL)} makes one.")
            continue
        size = _size(cluster.snapshot_size(spec, snapshot))
        args = _snapshot_args(row, snapshot)
        plan["steps"].append(_step(
            "verify", _verify_sentence(cluster, what, size),
            ["./pulsar", "model", "archive", "verify", spec, *args], None,
            {"spec": spec, "snapshot": snapshot, "changes": "nothing"}, authority=False, entries=cluster.entries))
    noun = "backup" if cluster.caller else "archive"
    article = "a" if cluster.caller else "an"
    plan["footer"] = [f"Nothing is changed. If {article} {noun} does not match, Pulsar says so and the plan stops there."]
    plan["done"] = f"every {noun} of {name} matched its expected file hashes"
    if isinstance(row.get("snapshots"), dict) and plan["steps"]:
        checked = [step["facts"]["snapshot"] for step in plan["steps"]]
        skipped = [role for role in row["snapshots"] if role not in checked]
        plan["done"] = f"verified backup files for {name} ({_list([clean(role) for role in checked])})"
        if skipped:
            plan["done"] += f". No backup was checked for {_list([clean(role) for role in skipped])}"


def registration_label(cluster: Cluster, spec: str) -> str:
    length = id_width(cluster.catalog, minimum=8)
    return f"{cluster.name(spec)} · {spec[:length]}"


def confirmed_files(cluster: Cluster, step: dict) -> dict | None:
    """Match the reviewed set, catalog role and registered location against a fresh scan."""
    facts = step["facts"]
    manifest, spec = facts["manifest"], facts.get("spec")
    matches = [entry for entry in cluster.snapshots if entry["snapshot_manifest_id"] == manifest]
    if len(matches) != 1:
        return None
    entry = matches[0]
    recipes = model_recipes(cluster, entry)
    if recipes is None or (spec and (facts.get("snapshot") or "target") not in recipes.get(spec, [])):
        return None
    if not spec and (recipes or model_key(entry) != facts.get("model_key")):
        return None
    node = facts["to"] if step["kind"] == "move" else facts["node"]
    locations = [loc for loc in entry.get("locations") or []
                 if loc.get("registered_home") and loc.get("state") == "present"]
    if (not cluster.current_machine(node) or len(locations) != 1 or locations[0].get("node_id") != node
            or not locations[0].get("hub_path")):
        return None
    if step["kind"] == "restore" and facts.get("hostname") != cluster.hostname(node):
        return None
    if step["kind"] == "archive":
        if (not cluster.archive_root or facts.get("archive_root") != cluster.archive_root
                or cluster.backup_age(entry.get("archive"), manifest) is None):
            return None
    return entry


def restore_inspection(cluster: Cluster, plan: dict, *, width: int) -> str:
    """Report observed originals independently, even after a partially completed restore."""
    if plan["intent"] != "restore" or not plan["steps"] or any(step["kind"] != "restore" for step in plan["steps"]):
        raise ValueError("no reviewed restore is available")
    output = io.StringIO()
    out = TerminalWriter(width=width, stream=output)
    out.emit("Files after the restore attempt", role="heading")
    for step in plan["steps"]:
        out.blank()
        out.emit(step["summary"])
        out.field("Manifest", step["facts"]["manifest"])
        entry = confirmed_files(cluster, step)
        if entry is None:
            out.emit("Original files not confirmed at the reviewed destination. Check File inventory before retrying.")
        else:
            home = next(loc for loc in entry["locations"] if loc.get("registered_home") and loc.get("state") == "present")
            out.field("Registered originals", clean(home["hub_path"]))
    out.blank()
    out.emit("This scan checks locations and records. It does not verify hashes or retry the restore.")
    out.emit("Open Restore a model again to review any remaining file sets.")
    return output.getvalue().replace(KEEP, " ")


def completed_options(cluster: Cluster, plan: dict) -> list[tuple[str, str, str]]:
    """Offer a new task only for the reviewed files confirmed by the new scan."""
    from model_library.catalog_menu import guided_recipe
    intent = plan["intent"]
    if not plan["steps"] or plan["blocked"] or intent not in (
            "restore", "backup", "backup-files", "move", "move-files"):
        return []
    entries = {}
    for step in plan["steps"]:
        entry = confirmed_files(cluster, step)
        if entry is None:
            return []
        entries[model_key(entry)] = entry

    options = []
    verb = "Inspect files"
    if intent == "restore":
        spec = plan["steps"][0]["facts"]["spec"]
        row = cluster.catalog[spec]
        if (guided_recipe(row) and archive_restore.destinations(cluster, row)
                and row["geometry"]["nodes"] <= len(cluster.names.order)):
            options.append(("ready", spec, "Prepare model…"))
    elif intent.startswith("backup"):
        target = plan["target"].replace("backup", "check", 1)
        if target in dict(check_options(cluster)[0]):
            options.append(("check", target, "Verify backup…"))
        verb = "Manage model"
    else:
        verb = "Review new location"
    length = id_width(cluster.by_manifest, minimum=8)
    for key, entry in entries.items():
        suffix = f" · {local_title(entry, length)}" if len(entries) > 1 else ""
        options.append(("manage" if intent.startswith("backup") else "info", key, f"{verb}{suffix}…"))
    return options


def registration_options(cluster: Cluster) -> list[tuple[str, str]]:
    """Offer every applicable recipe, including those sharing original files."""
    found = find_items(cluster)
    specs = {item["spec"] for item in found["adopt"]}
    specs.update(spec for spec, _ in found["waiting"])
    for item in found["register"]:
        entry = cluster.entry(item["manifest"])
        specs.update(spec for spec, _ in move_specs(cluster, entry, item["node"]))
    return [(spec, registration_label(cluster, spec)) for spec in sorted(specs)]


def registered_models(cluster: Cluster, plan: dict) -> list[tuple[str, str]]:
    """Match each reviewed folder to the new scan before offering management."""
    selected = set()
    for step in plan["steps"]:
        facts = step["facts"]
        for manifest, node, path in facts["folders"]:
            entry = cluster.entry(manifest)
            if not entry or node in cluster.unread or facts["spec"] not in (model_recipes(cluster, entry) or {}):
                raise ValueError("refresh model information to check the registered files")
            found = [loc for loc in entry["locations"] if loc.get("node_id") == node and loc.get("hub_path") == path
                     and loc.get("state") == "present"]
            if (len(found) != 1 or (step["kind"] == "register" and not found[0].get("registered_home"))
                    or (step["kind"] == "adopt" and not any(b.get("spec_id") == facts["spec"]
                                                            for b in found[0].get("bindings") or []))):
                raise ValueError("the registered folder could not be confirmed. Refresh model information")
            selected.add(model_key(entry))
    return [(key, label) for key, label in local_models(cluster) if key in selected]


def _find_plan(cluster: Cluster, plan: dict, selected: str) -> None:
    """Record what the scan found that no record names: each home folder through Download's own reuse,
    then each recipe's prepared copies through Prepare's --adopt-unrecorded, the only place the menu
    passes it (D7). What neither can record is listed with why and what gets the model back."""
    items = find_items(cluster, selected)
    plan["title"] = FIND_LABEL.rstrip("…")
    if selected:
        plan["title"] = "Register existing model files"
        if selected != "report":
            row = cluster.catalog[selected]
            plan["specs"] = [selected]
            plan["file_details"] = [f"Recipe {cluster.name(selected)} [{selected}]"]
            plan["file_summary"] = []
            for role, member in members(row).items():
                manifest = member["snapshot_manifest_id"]
                label = f"{role or 'target'} · {clean(member['model_id'])}"
                plan["file_details"].append(f"{label} · revision {member['model_commit']} · manifest {manifest}")
                plan["file_summary"].append(f"{label} · {member['model_commit'][:12]} · files {manifest[:12]}")
                entry = cluster.entry(manifest)
                if entry and selected not in (model_recipes(cluster, entry) or {}):
                    plan["blocked"].append(f"The files for {label} do not match the catalog. Refresh model information.")
    plan["cannot"] = items["cannot"]
    if items["unknown"]:
        hosts = cluster.hosts(items["unknown"])
        plan["unknown"] = (f"{hosts} could not be checked, so the files there are unknown, not absent, and nothing "
                           f"is offered there. Choose {cluster.action('Look again')} once "
                           f"{'it answers' if len(items['unknown']) == 1 else 'they answer'}.")
    for item in items["register"]:
        row = cluster.catalog[item["spec"]]
        host = cluster.host(item["node"])
        args = _snapshot_args(row, item["snapshot"])
        command = ["./pulsar", "model", "acquire", item["spec"], *args,
                   "--node", cluster.names.selector(item["node"])]
        # Download's own preview hashes every file of a folder no record names: it runs at the step's turn.
        plan["steps"].append(_step(
            "register", f"Record the files of {item['name']} found on {host} ({_size(item['size'])}) as its home, "
                        "the copy Pulsar keeps. Download checks them first; nothing is downloaded.",
            [*command, "--yes"], [*command, "--plan", "--json"],
            {"spec": item["spec"], "snapshot": item["snapshot"], "node": item["node"],
             "manifest": item["manifest"], "changes": f"records the files on {host}"},
            authority=False, at_turn=not selected, entries=cluster.entries,
            summary=f"Record the files of {item['name']} found on {host}"))
        if selected:
            plan["steps"][-1]["facts"]["folders"] = [[item["manifest"], item["node"], item["folder"]]]
            plan["file_details"].append(f"Original files on {host} · {clean(item['folder'])}")
    for item in items["adopt"]:
        spec = item["spec"]
        name = cluster.name(spec)
        where = cluster.hosts(item["nodes"])
        copies = "the copy" if len(item["nodes"]) == 1 else "the copies"
        placement = ["--node", cluster.names.selector(item["nodes"][0])] if item["one_node"] else []
        command = ["./pulsar", "model", "prepare", spec, *placement, "--adopt-unrecorded"]
        # Prepare has no preview before the model's home is recorded: an estimate until the steps before it ran.
        later = item["projected"]
        plan["steps"].append(_step(
            "adopt", f"Take over {copies} of {name} found on {where} after checking every file "
                     f"({_size(item['size'])}{' each' if len(item['nodes']) > 1 else ''}). Pulsar records "
                     f"{'it' if len(item['nodes']) == 1 else 'each'} only if every file matches; nothing is copied "
                     "or deleted.",
            [*command, "--yes"], [*command, "--plan", "--json"],
            {"spec": spec, "nodes": list(item["nodes"]), "copy_to": [] if later else None,
             "changes": f"records copies on {where}"},
            authority=False, now=not later, entries=cluster.entries,
            summary=f"Take over {copies} of {name} found on {where}"))
        if selected:
            count = cluster.catalog[spec]["geometry"]["nodes"]
            nodes = item["nodes"] if item["one_node"] else cluster.names.order[:count]
            plan["steps"][-1]["facts"].update(folders=item["folders"], placement=list(nodes),
                                               sets={k or "target": v for k, v in cluster.manifests(spec).items()},
                                               copy_to=[])
            plan["file_details"].append(f"Check serving files on {cluster.hosts(nodes)}")
            for manifest, node, path in item["folders"]:
                plan["file_details"].append(f"Serving copy on {cluster.host(node)} · files {manifest[:12]} · {clean(path)}")
    plan["footer"] = ["Every file is hashed when no record names the folder, so each step can take a while. "
                      "Nothing is downloaded, deleted or moved, and a folder whose files do not match stays as it is, "
                      "unrecorded. Each step checks first when its turn comes; if it is blocked or would do more than "
                      "it says, Pulsar stops and asks again. If a step fails, the steps before it stay done and the "
                      "plan stops there."]
    plan["done"] = "the files found are recorded"
    if selected:
        plan["footer"] = ["Check every file before registration. No download, copy, replacement or deletion is allowed.",
                          "If a later step fails, earlier registrations remain. Refresh model information before retrying."]


# ---------------------------------------------------------------------------
# A step's own preview
# ---------------------------------------------------------------------------

def _assess_original(facts: dict, document: dict, names: NodeNames) -> tuple[str, str]:
    home = document.get("home")
    if not isinstance(home, dict) or not isinstance(home.get("node_id"), str):
        return "blocked", "the preview did not identify the original files"
    if home["node_id"] != facts.get("node"):
        return "differs", f"the home is on {names(home['node_id'])} now"
    if any(not facts.get(key) or home.get(key) != facts[key] for key in ("hub_path", "path")):
        return "differs", "the original folder changed. Check the files again"
    return "same", ""


def assess(step: dict, preview: Any, rc: int = 0, names: NodeNames | None = None, *,
           initial: bool = False) -> tuple[str, str]:
    """Whether a step's own preview still does what the plan says: ("same" | "skip" | "differs" |
    "blocked", reason)."""
    names = names or NodeNames()
    document, error = envelope_result(preview)
    kind, facts = step["kind"], step.get("facts") or {}
    if rc != 0 or document is None:
        return "blocked", clean((error or {}).get("message") or (f"its preview exited {rc}" if rc else
                                                                 "its preview was unreadable"))
    action = {"purge": "purge", "remove": "remove", "move": "move", "pin": "pin", "unpin": "unpin",
              "archive": "archive"}.get(kind)
    if action and plan_blocked(document):
        lines = plan_summary(action, {"model_id": "it"}, document, names=names)
        return "blocked", " ".join(line.removeprefix("Blocked: ").rstrip(".") for line in lines)
    inner = _plan_document(document)
    if facts.get("manifest") and kind in ("remove", "move", "archive") \
            and document.get("snapshot_manifest_id") != facts["manifest"]:
        # The file selects the files; it was read again for this preview and may have changed.
        return "differs", "its manifest file names other files now than when the plan was made"
    if kind == "purge":
        if inner.get("kind") != "pulsar-purge-plan" or inner.get("eligible") is not True:
            return "blocked", "Purge's preview did not return its plan"
        pending = _pending_copies(document.get("incomplete_preparations"), facts["spec"], scan=False)
        if pending is None or facts.get("pending") is None:
            return "blocked", "Pulsar could not identify every unfinished copy. Check the files again"
        actions, views = inner.get("actions"), inner.get("views")
        if not isinstance(actions, list) or not isinstance(views, list) or any(
                not isinstance(item, dict) or item.get("action") not in ("remove-copy", "release-binding")
                or not isinstance(item.get("node_id"), str) or not item["node_id"] for item in actions):
            return "blocked", "Purge's preview did not identify its completed copies"
        if facts.get("clear") and (actions or views):
            return "differs", "it would remove copies too, not only unfinished ones"
        if not actions and not views and not pending:
            return "skip", "nothing is recorded for it any more"
        if pending != facts["pending"]:
            return "differs", "the unfinished copies changed. Check the files again"
        removed = {item["node_id"] for item in actions if item["action"] == "remove-copy"}
        extra = sorted(removed - set(facts.get("nodes") or []))
        if extra:
            return "differs", f"it would also delete copies on {_list([names(node) for node in extra])}"
        # The initial preview still sees other recipes' bindings. Only the last approved release
        # of a shared copy can delete it. Compare to that projected state at execution.
        wanted = facts.get("before", facts["copies"]) if initial else facts["copies"]
        if wanted is None or _preview_scope(views, facts["spec"], actions) != wanted:
            return "differs", "the serving copies or their use by other recipes changed. Check the files again"
        return "same", ""
    if kind == "remove":
        if document.get("kind") != "pulsar-home-removal-plan" or document.get("eligible") is not True:
            return "blocked", "Remove home's preview did not return its plan"
        return _assess_original(facts, document, names)
    if kind == "move":
        if document.get("kind") != "pulsar-home-move-plan":
            return "blocked", "Move home's preview did not return its plan"
        if not facts.get("manifest") or not isinstance(document.get("destination_present", False), bool):
            return "blocked", "the move preview did not identify the files or the destination"
        if document.get("transfer_route") == "already-home":
            return "skip", f"the files are already on {names(facts.get('to'))}"
        if document.get("transfer_route") not in ("direct-ssh-roce", "controller-stream-relay"):
            return "blocked", "the move preview did not identify its transfer route"
        if document.get("source_node") != facts.get("from") or document.get("destination_node") != facts.get("to"):
            return "differs", "it would move the files between other nodes than the plan said"
        return "same", ""
    if kind in ("pin", "unpin"):
        if document.get("kind") != "pulsar-retention-plan" or document.get("action") != kind:
            return "blocked", "its preview did not return its plan"
        if facts.get("copies") is None or _preview_scope(document.get("views"), facts["spec"]) != facts["copies"]:
            return "differs", "the serving copies or their protection changed. Check the files again"
        effect = plan_effect(kind, document)
        if effect["nothing"]:
            return "skip", "its copies are already " + ("kept" if kind == "pin" else "not kept")
        return "same", ""
    if kind == "archive":
        if document.get("kind") != "pulsar-archive-plan":
            return "blocked", "the archive preview did not return its plan"
        if "archive_action" in document and document["archive_action"] not in ("copy", "verify"):
            return "blocked", "the archive preview did not identify what would be copied"
        if not facts.get("manifest") or not isinstance(document.get("archive_root"), str) or not document["archive_root"]:
            return "blocked", "the archive preview did not identify the files and backup location"
        if "archive_root" in facts and facts["archive_root"] != document["archive_root"]:
            return "differs", "the backup location changed. Check the files again"
        return _assess_original(facts, document, names)
    if kind == "restore":
        return archive_restore.assess(facts, document)
    if kind == "register":
        # The step holds only if Download's own plan reuses the files found: it never downloads.
        if document.get("kind") != "pulsar-acquisition-plan":
            return "blocked", "Download's preview did not return its plan"
        if document.get("action") != "reuse":
            return "differs", (f"the files found on {names(facts.get('node'))} do not match the recipe, so Download "
                               "would fetch them from Hugging Face; this plan never downloads")
        home, manifest = document.get("home") or {}, document.get("manifest") or {}
        if (not facts.get("manifest") or manifest.get("manifest_id") != facts["manifest"]
                or home.get("snapshot_manifest_id") != facts["manifest"]):
            return "differs", "the files no longer match the selected manifest"
        node = home.get("node_id")
        if node != facts.get("node"):
            return "differs", f"Download would record the files on {names(node)}, not {names(facts.get('node'))}"
        if "folders" in facts and home.get("hub_path") != facts["folders"][0][2]:
            return "differs", "the original folder changed. Refresh model information"
        return "same", ""
    if kind == "adopt":
        if plan_blocked(document):
            lines = plan_summary("prepare", {"model_id": "it"}, document, names=names)
            return "blocked", " ".join(line.removeprefix("Blocked: ").rstrip(".") for line in lines)
        inner = _plan_document(document)
        if inner.get("kind") not in ("pulsar-preparation-plan", "pulsar-preparation-set-plan"):
            return "blocked", "Prepare's preview did not return its plan"
        if "folders" in facts:
            return check_registration(facts, inner)
        actions = _plan_actions(document)
        adopted = {str(action["node_id"]) for action in actions if action.get("action") == "adopt"}
        copied = {str(action["node_id"]) for action in actions if action.get("action") == "copy"}
        wanted = set(facts.get("nodes") or [])
        if not adopted:
            return "skip", "no copy is left that no record names"
        extra = sorted(adopted - wanted)
        if extra:
            return "differs", f"it would also take over a copy on {_list([names(node) for node in extra])}"
        if facts.get("copy_to") is not None:
            more = sorted(copied - set(facts["copy_to"]))
            if more:
                return "differs", (f"it would also copy the files to {_list([names(node) for node in more])}, "
                                   "which the plan did not say")
        return "same", ""
    return "same", ""


def check_registration(facts: dict, plan: dict) -> tuple[str, str]:
    """An adoption may depend on a preceding registration. Check every set even in that case."""
    plans = plan.get("snapshots") if plan.get("kind") == "pulsar-preparation-set-plan" else [plan]
    if (not plans or plan.get("eligible") is not True or plan.get("spec_id") != facts["spec"]
            or len(plans) != len(facts["sets"])
            or {p.get("snapshot") or "target": p.get("snapshot_manifest_id") for p in plans} != facts["sets"]):
        return "differs", "the recipe or its required files changed. Refresh model information"
    folders = set()
    for part in plans:
        actions = part.get("actions") or []
        if (part.get("eligible") is not True or part.get("spec_id") != facts["spec"]
                or [action.get("node_id") for action in actions] != facts["placement"]):
            return "differs", "the selected machines changed. Review registration again"
        for action in actions:
            if action.get("action") == "adopt":
                folders.add((part["snapshot_manifest_id"], action["node_id"], action.get("path")))
            elif action.get("action") not in ("home-view", "reuse"):
                return "differs", "preparation needs another operation. Check the files under Models before registering"
    if folders != {tuple(item) for item in facts["folders"]}:
        return "differs", "the serving copies changed. Review registration again"
    return "same", ""


def _reviewed_records(step: dict, document: dict) -> str:
    """Retain the original records even when an earlier step changes the expected releases."""
    facts = step["facts"]
    if "before" in facts and facts["before"] != facts["copies"]:
        # assess checks the exact actions at both stages, including the remaining reference counts.
        document = {**document, "plan": {**document["plan"], "actions": []}}
    return menu_review.fingerprint(step["kind"], facts.get("spec", ""), document)


def refine(step: dict, preview: Any, cluster: Cluster) -> None:
    """Put the size a step's own preview gives in its sentence, where the estimate had none."""
    document, _ = envelope_result(preview)
    if step["kind"] in menu_review.ACTIONS:
        step["review"] = _reviewed_records(step, document)
    if step["kind"] == "move":
        step["facts"]["reuse"] = bool(document.get("destination_present"))
        if document.get("destination_present"):
            step["sentence"] = (step["summary"] + ". Verify and reuse the files already there. "
                                "Remove the originals only after verification. No copy is made.")
        else:
            routes = copy_route_sentences(document, cluster.names)
            if document.get("transfer_route") == "controller-stream-relay":
                routes.insert(0, "The transfer goes through this machine.")
            if routes:
                step["sentence"] += " " + " ".join(routes)
    if step["kind"] == "archive":
        step["facts"]["archive_root"] = document["archive_root"]
    if step["kind"] == "restore":
        space = document.get("destination_space") or {}
        available = space.get("available") if isinstance(space, dict) else None
        destination = clean(document.get("destination_root") or "folder unknown")
        capacity = _size(available) if type(available) is int and available >= 0 else "unknown"
        step["sentence"] += f" Destination {destination}. Available space {capacity}."
        for line in copy_route_sentences(document, cluster.names):
            step["sentence"] += " " + line
    if step["kind"] == "purge" and isinstance(document, dict):
        size = plan_effect("purge", document).get("removed_bytes")
        if type(size) is int and STATUS_WORDS["size-unknown"] in step["sentence"]:
            step["sentence"] = step["sentence"].replace(STATUS_WORDS["size-unknown"], _size(size), 1)
    if step["kind"] == "archive" and "archive_action" in document:
        step["facts"]["archive_action"] = document["archive_action"]
    if step["kind"] == "adopt" and isinstance(document, dict) and step["facts"].get("copy_to") is None:
        # Prepare acts on every serving node at once: a node with neither files nor a copy to take over
        # gets a copy in the same run. The plan says so, so the run never copies what it did not say.
        copied = cluster.ordered(str(action["node_id"]) for action in _plan_actions(document)
                                 if action.get("action") == "copy")
        step["facts"]["copy_to"] = copied
        if copied:
            where = cluster.hosts(copied)
            step["sentence"] = step["sentence"].replace("; nothing is copied or deleted.", "; nothing is deleted.")
            step["sentence"] += (f" Prepare also copies the files to {where}, which has no copy, since every "
                                 "serving node needs them before any copy is recorded." if len(copied) == 1 else
                                 f" Prepare also copies the files to {where}, which have no copy, since every "
                                 "serving node needs them before any copy is recorded.")
            step["facts"]["changes"] += f" and writes a copy on {where}"


# ---------------------------------------------------------------------------
# The plan screen and its outcome
# ---------------------------------------------------------------------------

def render(plan: dict, *, width: int | None = None) -> str:
    output = io.StringIO()
    out = TerminalWriter(width=width, stream=output)
    out.emit(plan["title"], role="heading")
    out.blank()
    steps = plan["steps"]
    if plan.get("unknown"):
        out.emit(plan["unknown"], "Not checked: ", "  ", prefix_role="warn")
        out.blank()
    if not steps and plan["intent"] == "find" and plan.get("specs"):
        out.emit("No files can be registered for the selected recipe yet.")
    elif not steps and plan["intent"] == "find":
        # Only what the nodes that answered hold: never that a model has no files.
        out.emit("Nothing was found that Pulsar can record" + (" on the nodes that answered." if plan.get("unknown")
                                                              else "."))
    elif not steps:
        out.emit("Nothing to do: " + ("; ".join(note.rstrip(".") for note in plan["notes"]) or "nothing is left to change")
                 + ".")
    else:
        out.emit("Pulsar will:")
        for index, step in enumerate(steps, 1):
            mark = f"  {index}. "
            out.emit(step["sentence"], mark, " " * len(mark))
        out.blank()
        for line in plan["footer"] + plan.get("move_help", []):
            out.emit(line)
        if plan.get("file_details"):
            out.blank()
            for line in plan["file_details"]:
                out.emit(line, role="heading" if line.startswith("Step ") else None)
        projected = [index + 1 for index in plan.get("projected") or []]
        if projected:
            # Record model files' footer already says that each step checks first.
            checks = ("." if plan["intent"] == "find" else ": each step checks first, and Pulsar stops and asks "
                      "again if one is blocked or would do more than it says.")
            out.emit(f"{'Step' if len(projected) == 1 else 'Steps'} {_list([str(n) for n in projected])} "
                     f"{'is an estimate' if len(projected) == 1 else 'are estimates'} until the steps before "
                     f"{'it run' if len(projected) == 1 else 'them run'}{checks}")
        for note in plan["notes"]:
            out.emit(note)
    if plan.get("cannot"):
        out.blank()
        out.emit("Found, but Pulsar cannot record it here:")
        for text in plan["cannot"]:
            out.emit(text, "  • ", "    ")
    if plan["blocked"]:
        out.blank()
        for reason in plan["blocked"]:
            out.emit(reason, "Blocked: ", "  ", prefix_role="fail")
    return output.getvalue().replace(KEEP, " ")


def decision(plan: dict, *, width: int | None = None) -> str:
    """The reviewed changes and retained files, without the page layout or instructions."""
    if plan["blocked"] or not plan["steps"]:
        return render(plan, width=width)
    output = io.StringIO()
    out = TerminalWriter(width=width, stream=output)
    specs = plan.get("specs") or []
    length = plan.get("spec_width", 12)
    suffix = f" [{specs[0][:length]}]" if len(specs) == 1 else ""
    out.emit(plan["title"] + suffix, role="heading")
    if plan.get("compact_removal"):
        for line in plan["compact_removal"]:
            out.emit(line)
        return output.getvalue().replace(KEEP, " ")
    for line in plan.get("file_summary") or []:
        out.emit(line)
    if plan.get("unknown"):
        out.emit(plan["unknown"])
    if plan.get("compact_sets") and any(step["kind"] == "archive" for step in plan["steps"]):
        out.emit("No backup is replaced.")
    for step in ([] if plan.get("compact_sets") else plan["steps"]):
        # Remove records a shorter sentence with the same file set, machine
        # and size. Keep every effect of the other steps, including releases
        # of shared copies and any additional copies needed for registration.
        if step["kind"] == "remove":
            out.emit(step["summary"] + ".")
        else:
            out.emit(step["sentence"])
    if plan["intent"] in ("cluster", "files"):
        out.emit(plan["footer"][0])  # Backup status and how to recover.
        kept = "No archive or manifest is deleted." if plan["intent"] == "files" else "No archive is deleted."
        if plan["projected"]:
            kept += " Later steps are estimates. Completed steps stay done."
        out.emit(kept)
    else:
        for line in plan["footer"]:
            out.emit(line)
    return output.getvalue().replace(KEEP, " ")


PLAN_ACTIONS = {
    "purge": "Remove serving copies", "clear": "Clear unfinished copies",
    "cluster": "Remove model from cluster", "files": "Remove files without a recipe",
    "move": "Move model files", "move-files": "Move model files",
    "keep": "Protect serving copies", "unkeep": "Remove protection",
    "backup": "Create backup", "backup-files": "Create backup",
    "check": "Verify backup", "check-files": "Verify backup",
    "find": "Register existing files", "restore": "Restore model files",
}


def plan_choices(plan: dict, *, home: bool = False) -> list[tuple[str, str]]:
    """Cancel first. Only the go action can approve the displayed steps."""
    found = [("cancel", "Cancel")]
    if plan["blocked"]:
        return found
    if plan["steps"]:
        label = "Go ahead"
        if home:
            label = PLAN_ACTIONS[plan["intent"]]
            if plan.get("archive_first") and any(step["kind"] == "archive" for step in plan["steps"]):
                label = "Back up, then remove model files"
        found.append(("go", label))
    for action, label in plan.get("choices") or []:
        if home and action == "archive-first":
            # This choice only rebuilds the plan. A separate decision follows.
            label = "Back up first, then remove…"
        found.append((action, label))
    return found


def outcome(plan: dict, *, done: int, failed: int | None = None, rc: int = 0, ran: list[str] = (),
            halted: str | None = None, width: int | None = None) -> str:
    output = io.StringIO()
    out = TerminalWriter(width=width, stream=output)
    steps = plan["steps"]
    if halted is not None and failed is not None:
        out.emit(f"Step {failed + 1} did not run: {halted}. Pulsar stopped before it, so it can ask again.",
                 "✗ ", "  ", prefix_role="fail")
        out.emit(f"Done: {_count(done, 'step')} before it." if done else "Nothing was changed.")
    elif failed is None:
        out.emit(f"Done: {plan['done']}.", "✓ ", "  ")
    else:
        what = steps[failed].get("summary") or steps[failed]["sentence"].split(". ")[0]
        if rc in (3, 130) or 128 < rc < 160:
            out.emit(f"Step {failed + 1} was interrupted: {what}. Its outcome is not confirmed; this page looks at "
                     "the files again before it offers anything.", "✗ ", "  ", prefix_role="fail")
        elif rc == 2:
            # Recording a verified backup can fail after its files have been published.
            out.emit(f"Step {failed + 1} did not finish: {what}.", "✗ ", "  ", prefix_role="fail")
            if steps[failed]["kind"] == "archive":
                out.emit("The backup may already exist. Check it before retrying.")
            else:
                out.emit("Check the files again before retrying.")
        else:
            out.emit(f"Step {failed + 1} did not finish: {what}. The reason is above.", "✗ ", "  ",
                     prefix_role="fail")
        out.emit(f"Done: {_count(done, 'step')} before it." if done else "No step before it ran.")
    if failed is not None:
        for step in steps[:done]:
            if step["kind"] == "archive":
                out.emit(f"Completed backup step: {step['summary']}.")
            elif step["kind"] == "restore":
                out.emit(f"Completed restore step: {step['summary']}.")
        if plan.get("archive_first") and all(step["kind"] == "archive" for step in steps[:done]) and (
                halted is not None or steps[failed]["kind"] == "archive"):
            out.emit("No removal ran. Check the backups and the files again.")
    # Selected registration forbids downloads and copies. The public acquire
    # and prepare commands can do both if the files change after the scan.
    if ran and not plan.get("target", "").startswith("find:"):
        out.blank()
        out.emit("Same as:")
        for command in ran:
            out.emit_command(command, "  ", "    ")
    return output.getvalue().replace(KEEP, " ")


# ---------------------------------------------------------------------------

def _entries(stream) -> list[dict]:
    try:
        return json.load(stream).get("entries") or []
    except (ValueError, AttributeError):
        raise ValueError("the catalog document could not be read")


def _cluster(args, entries: list[dict]) -> Cluster:
    files = files_document(args.files)
    if files is None:
        raise ValueError("the model files scan could not be read")
    nodes, checked_at = budget_observation(args.budget)
    return observed_cluster(args.repo_root, entries, files, nodes, args.archive_location, budget_checked_at=checked_at)


def observed_cluster(repo_root, entries, files, budget, location=None, *, budget_checked_at=None):
    archive_root = None
    if location is None:
        from model_library.configuration import effective
        from model_library.integrity import StorageError
        try:
            setting = effective(repo_root)
            location = setting["status"]
            if location == "configured":
                # Empty distinguishes an inaccessible location from disabled archives.
                archive_root = setting["path"] if setting["health"]["directory_exists"] and setting["health"]["readable"] else ""
        except (StorageError, OSError):
            location = "not-configured"
    names = NodeNames.saved(repo_root)
    ring = {}
    if names.ring:
        from scripts.serve_plan import _saved_topology, _topology_id, ring_pairs
        ring = {"pairs": ring_pairs(_saved_topology(repo_root)), "topology_id": _topology_id(repo_root)}
    snapshots = {entry["snapshot_manifest_id"]: entry for entry in files.get("snapshots") or [] if isinstance(entry, dict)}
    return Cluster(entries, files, budget, names=names, archive_location=location, archive_root=archive_root,
                   saved=saved_manifests(repo_root, snapshots), budget_checked_at=budget_checked_at, **ring)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("archive-status")
    readers = []
    for name in ("page", "choices"):
        readers.append(sub.add_parser(name))
    for name in ("screen", "options"):
        command = sub.add_parser(name)
        command.add_argument("intent", choices=("free", "keep", "backup", "check", "move"))
        readers.append(command)
    local = sub.add_parser("local")
    local.add_argument("--selected")
    local.add_argument("--info", action="store_true")
    readers.append(local)
    destinations = sub.add_parser("destinations")
    destinations.add_argument("--manifest", required=True)
    readers.append(destinations)
    restore = sub.add_parser("restore-options")
    restore.add_argument("--spec", default="")
    restore.add_argument("--selection", default="")
    readers.append(restore)
    completed = sub.add_parser("completed")
    completed.add_argument("--plan", required=True)
    completed.add_argument("--inspect-restore", action="store_true")
    readers.append(completed)
    registration = sub.add_parser("registration")
    registration.add_argument("--plan", help="Review successfully registered files after a rescan")
    readers.append(registration)
    recipes = sub.add_parser("move-recipes")
    recipes.add_argument("--target", required=True)
    readers.append(recipes)
    refresh = sub.add_parser("after-backup")
    refresh.add_argument("--plan", required=True)
    readers.append(refresh)
    for name in ("previews", "compose"):
        command = sub.add_parser(name)
        command.add_argument("--target", required=True)
        command.add_argument("--archive-first", action="store_true")
        command.add_argument("--selected-removal", help="Recheck the removal selected before archive setup")
        command.add_argument("--preview", action="append", default=[], help="INDEX=FILE: a step's preview output")
        command.add_argument("--preview-rc", action="append", default=[], help="INDEX=RC: its exit status")
        command.add_argument("--out")
        readers.append(command)
    for command in readers:
        command.add_argument("--files", required=True)
        command.add_argument("--budget")
        command.add_argument("--catalog", help="the catalog list JSON; standard input when omitted")
        command.add_argument("--archive-location", choices=sorted(ARCHIVE_LOCATION))
        command.add_argument("--caller", choices=("models", "storage"), default="")
    for name in ("render", "steps", "choices-of"):
        command = sub.add_parser(name)
        command.add_argument("--plan", required=True)
        if name == "render":
            command.add_argument("--brief", action="store_true")
        elif name == "choices-of":
            command.add_argument("--from-home", action="store_true")
    command_ = sub.add_parser("command")
    command_.add_argument("--plan", required=True)
    command_.add_argument("--step", type=int, required=True)
    command_.add_argument("--preview", action="store_true")
    check = sub.add_parser("check-step")
    check.add_argument("--plan", required=True)
    check.add_argument("--step", type=int, required=True)
    check.add_argument("--preview-file")
    check.add_argument("--preview-rc", type=int, default=0)
    result = sub.add_parser("outcome")
    result.add_argument("--plan", required=True)
    result.add_argument("--done", type=int, required=True)
    result.add_argument("--failed", type=int)
    result.add_argument("--rc", type=int, default=0)
    result.add_argument("--ran-step", type=int, action="append", default=[])
    result.add_argument("--halted")
    for command in sub.choices.values():
        command.add_argument("--repo-root", type=Path, default=ROOT)
        command.add_argument("--width", type=int)
    args = parser.parse_args(argv)
    width = max(MIN_WIDTH, min(MAX_WIDTH, args.width or terminal_width()))
    try:
        if args.command == "archive-status":
            from model_library.configuration import display, effective
            setting = effective(args.repo_root)
            display(setting, width=width)
            health = setting["health"]
            if setting["source"] == "process" and setting["path"] == setting["persisted_path"]:
                TerminalWriter(width=width).emit("The process value overrides any new setting in .env.")
            if setting["status"] != "configured" or not health["directory_exists"] or not health["readable"]:
                return 4
            return 0
        if args.command in ("page", "choices", "screen", "options", "previews", "compose", "destinations",
                            "move-recipes", "after-backup", "local", "registration", "restore-options", "completed"):
            if args.catalog:
                with open(args.catalog, encoding="utf-8") as stream:
                    entries = _entries(stream)
            else:
                entries = _entries(sys.stdin)
            cluster = _cluster(args, entries)
            cluster.caller = args.caller
            if args.command == "local":
                local_menu(cluster, args.selected, info=args.info, width=width)
            elif args.command == "after-backup":
                approved = load_json(args.plan)
                if not isinstance(approved, dict) or approved.get("kind") != PLAN_KIND:
                    raise ValueError("the backup plan could not be read")
                print(clean(after_backup(cluster, approved)))
            elif args.command == "page":
                sys.stdout.write(page(cluster, width=width))
            elif args.command == "choices":
                # ACTION, the label alone, then its card. Only the card's label carries styles
                # (PULSAR_COLOR=always in menus), and the menu passes it to Gum without parsing it.
                writer = TerminalWriter(width=width, stream=sys.stdout)
                for action, label, card in page_cards(cluster, width,
                                                      lambda line: writer.paint(line, ["choice"] * len(line))):
                    print(f"{action}\t{label}\t{card}")
            elif args.command == "restore-options":
                for kind, key, label in archive_restore.choices(cluster, args.spec, args.selection):
                    print(f"{kind}\t{key}\t{label}")
            elif args.command == "completed" and args.inspect_restore:
                sys.stdout.write(restore_inspection(cluster, load_json(args.plan), width=width))
            elif args.command == "completed":
                for action, key, label in completed_options(cluster, load_json(args.plan)):
                    print(f"{action}\t{key}\t{label}")
            elif args.command == "registration":
                options = (registered_models(cluster, load_json(args.plan)) if args.plan else registration_options(cluster))
                for key, label in options:
                    print(f"{key}\t{label}")
            elif args.command == "move-recipes":
                for target, label in move_recipes(cluster, args.target):
                    print(f"{target}\t{choice_label(label, width)}")
            elif args.command == "destinations":
                for target, label in move_destinations(cluster, args.manifest):
                    print(f"{target}\t{choice_label(label, width)}")
            elif args.command == "screen":
                sys.stdout.write(intent_screen(cluster, args.intent, width=width))
            elif args.command == "options":
                for action, label in intent_choices(cluster, args.intent):
                    print(f"{action}\t{choice_label(label, width)}")
            else:
                loaded, codes = {}, {}
                for value in args.preview_rc:
                    name, _, rc = value.partition("=")
                    codes[name] = int(rc)
                for value in args.preview:
                    name, separator, path = value.partition("=")
                    if not separator:
                        raise ValueError("previews must use INDEX=FILE")
                    loaded[name] = (load_json(path), codes.get(name, 0))
                plan = compose(cluster, args.target, previews=loaded, archive_first=args.archive_first)
                if args.selected_removal:
                    check_removal_selection(cluster, load_json(args.selected_removal), plan,
                                            before_previews=args.command == "previews")
                if args.command == "previews":
                    # INDEX, a tab, then the preview's arguments, each after a tab.
                    for index, step in enumerate(plan["steps"]):
                        if step["preview_now"]:
                            print("\t".join([str(index), *step["preview"]]))
                    return 0
                if not args.out:
                    raise ValueError("compose needs --out")
                if (plan["intent"] == "restore" and not plan["blocked"]
                        and any("review" not in step for step in plan["steps"])):
                    plan["blocked"].append("A restore preview is missing. Review the available backups again.")
                Path(args.out).write_text(json.dumps(plan, sort_keys=True), encoding="utf-8")
            return 0
        plan = load_json(args.plan)
        if not isinstance(plan, dict) or plan.get("kind") != PLAN_KIND:
            raise ValueError("the plan could not be read")
        if args.command == "render":
            sys.stdout.write(decision(plan, width=width) if args.brief else render(plan, width=width))
        elif args.command == "steps":
            # INDEX, KIND, whether it has a preview, and its sentence.
            for index, step in enumerate(plan["steps"]):
                print(f"{index}\t{step['kind']}\t{int(bool(step.get('preview')))}\t"
                      f"{clean(step['sentence'].replace(KEEP, ' '))}")
        elif args.command == "choices-of":
            for action, label in plan_choices(plan, home=args.from_home):
                print(f"{action}\t{label}")
        elif args.command == "command":
            step = plan["steps"][args.step]
            command = step["preview"] if args.preview else step["command"]
            if not command:
                raise ValueError("that step has no preview command")
            print("\n".join(command))
        elif args.command == "check-step":
            step, preview = plan["steps"][args.step], load_json(args.preview_file)
            verdict, reason = assess(step, preview, args.preview_rc, NodeNames.saved(args.repo_root))
            review = "-"
            if verdict == "same" and step["kind"] in menu_review.ACTIONS:
                document, _ = envelope_result(preview)
                review = menu_review.fingerprint(step["kind"], step["facts"].get("spec", ""), document)
                if "review" in step and step["review"] != _reviewed_records(step, document):
                    verdict, reason = "differs", "the storage records changed after review. Check the files again"
            print(f"{verdict}\t{review}\t{clean(reason)}")
        elif args.command == "outcome":
            ran = [plan["steps"][index].get("shown") or " ".join(plan["steps"][index]["command"])
                   for index in args.ran_step]
            sys.stdout.write(outcome(plan, done=args.done, failed=args.failed, rc=args.rc, ran=ran,
                                     halted=args.halted, width=width))
        return 0
    except (ValueError, OSError, KeyError, TypeError, IndexError) as exc:
        from scripts.terminal_format import error_line
        error_line(exc, tag="models and disk space")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
