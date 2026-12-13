"""Select existing archives by catalog identity, independently of local receipts."""
from __future__ import annotations

from model_library.archive_search import find_archives
from model_library.catalog_menu import clean, members
from model_library.file_inventory import OUTSIDE_MEMBERSHIP, id_width
from model_library.render import short_size


def destinations(cluster, row: dict) -> list[tuple[str, str]]:
    """A restore checks for existing originals on every confirmed machine."""
    order = cluster.names.order
    nodes = row["geometry"]["nodes"]
    # The inventory also lists saved file records for retired machines.
    seen = sum(item.get("error") != OUTSIDE_MEMBERSHIP for item in cluster.nodes)
    if (not order or type(nodes) is not int or nodes < 1 or len(order) != seen
            or not all(cluster.current_machine(node) for node in order)):
        return []
    allowed = order if nodes == 1 else order[:nodes]
    return [(node, cluster.host(node)) for node in allowed]


def lookup(cluster, row: dict) -> tuple[dict, list[str]]:
    """Find exact manifests. A match is a candidate until Restore verifies every hash."""
    if not cluster.archive_root:
        return {}, ["The archive location is unavailable. Check Archive location."]
    found, notes, identities = {}, [], {}
    for role, member in members(row).items():
        model = member["model_id"]
        revision = member["model_commit"]
        manifest = member["snapshot_manifest_id"]
        label = f"{clean(role or 'target')} · {clean(model)} @ {clean(revision)[:8]}"
        # A role without a matching backup can precede one with the same manifest.
        identity = model, revision
        if manifest and identities.setdefault(manifest, identity) != identity:
            raise ValueError("the catalog assigns conflicting models or revisions to one archive manifest")
        if not manifest or not revision:
            notes.append(f"{label} has no exact manifest or revision.")
            continue
        if manifest in found:
            found[manifest]["roles"].append(role)
            continue
        original = [loc for loc in (cluster.entry(manifest) or {}).get("locations") or []
                    if loc.get("kind") == "home" and loc.get("state") == "present"]
        if original:
            hosts = cluster.hosts(loc["node_id"] for loc in original)
            notes.append(f"{label} already has original files on {hosts}. Check or register them under Models.")
            continue
        result = find_archives(cluster.archive_root, model, revision)
        matches = [item for item in result["archives"] if item["snapshot_manifest_id"] == manifest]
        if len(matches) != 1:
            reason = ("the backup could not be checked" if result["state"] != "searched" or result["unread"]
                      else "no matching archive manifest was found")
            notes.append(f"{label} · {reason}. Check Archive location.")
            continue
        found[manifest] = {**matches[0], "roles": [role], "model_id": model, "revision": revision,
                           "recorded": bool(member.get("home"))}
    return dict(sorted(found.items(), key=lambda pair: pair[1]["recorded"])), notes


def choices(cluster, spec: str = "", selection: str = ""):
    """Each row has a stable key. Notes cannot be selected."""
    if not spec:
        length = id_width(cluster.catalog, minimum=8)
        for key in sorted(cluster.catalog, key=cluster.name):
            yield "option", key, f"{cluster.name(key)} · {key[:length]}"
        if not cluster.catalog:
            yield "note", "-", "No current catalog recipes are available."
        return
    if spec not in cluster.catalog:
        yield "note", "-", "The selected recipe is no longer in the catalog. Go back to the recipe list."
        return
    row = cluster.catalog[spec]
    found, notes = lookup(cluster, row)
    for note in notes:
        yield "note", "-", note
    if selection:
        if not set(selection.split(",")) <= set(found):
            yield "note", "-", "The available backups changed. Select the files again."
            return
        options = destinations(cluster, row)
        if not options:
            yield "note", "-", "Refresh storage information. Every saved machine must answer before restoration."
        for node, host in options:
            yield "option", node, host
        return
    if len(found) > 1:
        size = short_size(sum(item["total_bytes"] for item in found.values()))
        yield "option", ",".join(found), f"All matching file sets · {len(found)} sets · {size}"
    for manifest, item in found.items():
        roles = " and ".join(role or "target" for role in item["roles"])
        label = f"{clean(roles)} · {clean(item['model_id'])} @ {item['revision'][:8]} · {short_size(item['total_bytes'])}"
        yield "option", manifest, label


def selected(cluster, target: str):
    """Resolve the same file sets for preview and review, without silently adding any."""
    spec, selection, node = target.split(":", 2)
    row = cluster.catalog[spec]
    if node not in dict(destinations(cluster, row)):
        raise ValueError("the restore destination is unavailable. Refresh storage information")
    found, _ = lookup(cluster, row)
    ids = selection.split(",")
    if not ids or len(set(ids)) != len(ids) or not set(ids) <= set(found):
        raise ValueError("the selected archives changed. Review the available backups again")
    return spec, node, [found[key] for key in ids]


def assess(facts: dict, document: dict) -> tuple[str, str]:
    """The destination, archive root, payload and remaining capacity must agree."""
    if document.get("kind") != "pulsar-restore-plan" or document.get("eligible", True) is not True:
        return "blocked", "the restore preview did not confirm an available route"
    if (not facts.get("archive_root") or document.get("archive_root") != facts["archive_root"]
            or document.get("selected_node") != facts["node"]
            or document.get("snapshot_manifest_id") != facts["manifest"]
            or type(document.get("total_bytes")) is not int or type(document.get("file_count")) is not int
            or document.get("total_bytes") != facts["size"] or document.get("file_count") != facts["count"]):
        return "differs", "the archive location, required files or destination changed. Review the backups again"
    space = document.get("destination_space") or {}
    available = space.get("available") if isinstance(space, dict) else None
    if type(available) is int and available >= 0 and available < facts["remaining"]:
        return "blocked", (f"the destination has {short_size(available)} available and the remaining files need "
                           f"{short_size(facts['remaining'])}")
    return "same", ""
