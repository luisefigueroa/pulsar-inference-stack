#!/usr/bin/env python3
"""Serve a model…: the model list's readiness phrases and the plan it runs.

    python3 -m scripts.serve_plan entry [--discovered | --explain]
    python3 -m scripts.serve_plan running --inventory FILE < CATALOG_JSON
    python3 -m scripts.serve_plan list [--inventory FILE] [--leave-out SPEC]... < CATALOG_JSON
    python3 -m scripts.serve_plan nodes --spec-id S < CATALOG_JSON
    python3 -m scripts.serve_plan previews --spec-id S [--node ID] [--files FILE] [--source WHERE]
            [--files-node ID] [--not-found NAME] [--ready-only] [--image-source pull]
            [--stop SPEC | --restart] < CATALOG_JSON
    python3 -m scripts.serve_plan compose --spec-id S --out FILE [same options, --inventory FILE,
            --preview NAME=FILE..., --hf FILE] < CATALOG_JSON
    python3 -m scripts.serve_plan render --plan FILE [--brief]
    python3 -m scripts.serve_plan save-plan --service NAME HOSTS... [--remove-missing] [--brief]
    python3 -m scripts.serve_plan steps|choices|facts --plan FILE
    python3 -m scripts.serve_plan command --plan FILE (--step I [--preview] | --restart I [--shown]
            | --accept-memory-warning [--shown] | --inspect {files,image})
    python3 -m scripts.serve_plan check-step --plan FILE --step I --preview-file FILE [--preview-rc N]
    python3 -m scripts.serve_plan outcome --plan FILE --done N [--failed I --rc N] [--halted WHY]
            [--blockers FILE] [--ran-step I]... [--choices]

The plan is an ordered list of steps. Each has a sentence for the operator,
the `./pulsar` command it runs, what it changes, and whether it needs
authority of its own: stopping a service, pulling an image from a registry,
or anything that deletes. Those are always listed as their own steps; no step
passes `--replace` or `--pull-image`, and a pull is only ever a listed
`image stage --pull` step.

The first screen is a projection: saved records, a service inventory, and the
previews that can run now (`model restore|prepare --plan --json`, `image
stage --plan --json`, `start --dry-run --json`, and the `hf` prerequisites of
a node a plan downloads to). Prepare has no preview before a home exists, and
Start's dry run leaves later checks unrun after a blocking group, so those
steps are marked projected. When a step's turn comes the menu runs its own
preview again, and `check-step` says whether it still does what the approved
plan said: `same`, `skip` (nothing left to do), `differs` or `blocked`, each
with a reason. Nothing here contacts a node; the menu runs every command.

Step order is fixed: files (found, restored or downloaded, per required
snapshot), copies to the serving nodes, the serving image, then Stop of
whatever is in the way, then Start, so a failed download or copy never stops
what is serving. Output for the Bash menu is tab-separated lines.
"""
from __future__ import annotations

import argparse
from collections import Counter
import io
import json
import os
from pathlib import Path
import re
import shlex
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from model_library.catalog import archive_facts, flare_summary, recipe_text  # noqa: E402
from model_library.catalog_menu import (ARCHIVE_LOCATION, SERVICE_STATES, CARD_NAME_COLUMN,  # noqa: E402
                                        CARD_SPEC_COLUMN, CARD_WRAP_COLUMN, _fit_name, _plan_actions,
                                        _plan_document, clean, copy_route_sentences, distinguishing_facts,
                                        add_filter_arguments, discovered_files, filter_cards, guided_recipe, members,
                                        node_count, plan_blocked, plan_effect, plan_summary, recorded_node,
                                        services_in_the_way, short_model_names, start_unsupported,
                                        taken_over_reason)
from model_library.node_names import NodeNames  # noqa: E402
from model_library.render import short_size  # noqa: E402
from release_spec.serving_requirements import FLARE_ACCESS  # noqa: E402
from scripts.spec_selector import displayed_command, human_reference  # noqa: E402
from scripts.terminal_format import MAX_WIDTH, MIN_WIDTH, TerminalWriter, terminal_width  # noqa: E402

# The model list's readiness phrases, one per recipe. Each has a row under
# Catalog labels in docs/OPERATIONS.md (Serve: …); tests/test_help.py checks it.
READINESS = {
    "running": "running on {hosts}",
    "service": "{state} on {hosts}",
    "ready": "ready to start",
    "copy": "needs copying to {count} · {size}",
    "verify": "needs its files checked",
    "restore": "needs restoring from its archive",
    "download": "needs downloading · {size}",
    "too-big": "needs {needed}; the cluster has {have}",
    "ring": "needs every machine cabled to every other machine; the cluster is a ring",
    "loop": "needs {needed} cabled in a closed loop; the ring has {have}",
    "unsupported": "start unsupported",
    "saved-ring": "Flare needs the verified four-machine ring in its saved order with two rails per link",
    "flare-files": "files ready · Flare access and site checks still required",
    "unknown": "size unknown",
    # On a saved ring a one- or two-node recipe can serve on several
    # placements, so its phrase names the nodes it is about; a pair is named
    # in role order, "first + second", and the first serves the API.
    "ready-on": "ready to start on {hosts}",
    "verify-on": "needs its files checked on {hosts}",
    # Placements in the same state, the default first: each has its copies
    # recorded under this saved cluster and none has a saved check.
    "verify-or": "needs its files checked on {hosts} or {others}",
    "copy-to": "needs copying to {hosts} · {size}",
    "copies-recorded": "copies recorded on {hosts}",
}
# The plan screen's choices, in order; the cursor starts on Cancel (D1).
CHOICES = (("cancel", "Cancel"), ("go", "Go ahead"), ("ready", "Get it ready, but do not start"),
           ("change", "Change…"), ("details", "Details"))
# Start blockers a planned step resolves: they are expected in the dry run.
COVERED_BY = {"model_files_not_ready": ("register", "restore", "download", "prepare"),
              "image_missing": ("image",),
              "port_in_use": ("stop",), "memory_insufficient": ("stop",), "memory_warning": ("stop",),
              "service_exists": ("stop",)}
SERVING_STOP_BLOCKERS = ("port_in_use", "memory_insufficient", "memory_warning")
ACTIVE = ("running", "partial", "degraded")
FILE_STEPS = ("register", "restore", "download")
PLAN_KIND = "pulsar-serve-plan"
GRANT_OPTION = FLARE_ACCESS["prepare_option"]


# A no-break space keeps a size or a choice together when a sentence wraps; it prints as a space.
KEEP = " "


def _kept(text: str) -> str:
    return text.replace(" ", KEEP)


def _list(names: list[str]) -> str:
    names = [str(name) for name in names]
    if len(names) < 2:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def _count(number: int, one: str, many: str | None = None) -> str:
    return f"{number} {one if number == 1 else (many or one + 's')}"


# ---------------------------------------------------------------------------
# Saved facts about one recipe
# ---------------------------------------------------------------------------

def snapshot_sizes(repo: Path, spec_id: str) -> dict:
    """Bytes of each required snapshot, by the row's snapshot name (None for
    schema 2), read from the spec's manifests; {} when the spec cannot be read."""
    from release_spec.serving import required_snapshots
    try:
        spec = json.loads((Path(repo) / "releases" / f"{spec_id}.json").read_text(encoding="utf-8"))
        sizes = {name: int(model["snapshot_manifest"]["total_bytes"])
                 for name, model in required_snapshots(spec).items()}
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    if spec.get("schema_version") != 3:
        return {None: sizes.get("target")}
    return sizes


def serving_nodes(row: dict, order: list[str], node: str | None) -> list[str]:
    """The serving node_ids: a one-node recipe's chosen node, or the first saved
    nodes in their saved order, as Start uses them. Empty when unknown.

    For a multi-node recipe NODE may name its nodes in role order, comma-
    separated: Restart of a service Start ran on named nodes."""
    count = row["geometry"]["nodes"]
    if count == 1:
        return [node] if node else []
    if node and ("," in node or requires_saved_ring(row)):
        chosen = node.split(",")
        return chosen if len(chosen) == count else []
    return list(order[:count]) if len(order) >= count else []


def placement_args(row: dict, names: NodeNames, serving: list[str], node: str | None) -> list[str]:
    """How Prepare, the serving image and Start name the serving nodes: a
    one-node recipe's machine; a multi-node recipe's nodes in role order when
    NODE named them and they differ from the default order (role rank r on
    saved rank r). Otherwise nothing: Start uses the default order."""
    selectors = [names.selector(item) for item in serving]
    if row["geometry"]["nodes"] == 1:
        return ["--node", selectors[0]] if selectors else []
    if node and "," in node and serving and serving != list(names.order[:len(serving)]):
        return ["--placement-nodes", ",".join(selectors)]
    return []


def ring_pairs(topology: dict | None) -> list[tuple[str, str]]:
    """The neighbouring pairs of a saved ring as node_ids in role order (the
    first serves the API): this machine (saved rank 0) with its rank-1
    neighbour, which is the default order; this machine with its other
    neighbour; then the other pairs in cable order, each led by its lower
    saved rank. Empty unless the saved links make rank 0 and 1 neighbours."""
    try:
        nodes = sorted((topology or {}).get("nodes") or [], key=lambda node: node["rank"])
        ids = [str(node["node_id"]) for node in nodes]
        cables = {tuple(sorted(int(rank) for rank in link["ranks"])) for link in (topology or {}).get("links") or []}
    except (KeyError, TypeError, ValueError):
        return []
    if (0, 1) not in cables or any(len(cable) != 2 or max(cable) >= len(ids) for cable in cables):
        return []
    mine = [(0, 1)] + sorted(cable for cable in cables if cable[0] == 0 and cable != (0, 1))
    rest = sorted(cable for cable in cables if cable[0] != 0)
    return [(ids[first], ids[second]) for first, second in mine + rest]


def copies_recorded(row: dict, placement, topology_id: str | None) -> bool:
    """Whether saved records hold a prepared copy of every required snapshot
    on every node of PLACEMENT in that role order: role rank r on its r-th
    node, recorded under TOPOLOGY_ID (any saved cluster when None). A saved
    record is not proof the copy still verifies, nor a saved check: only the
    plan's own preview, or a saved check, says the files are ready. The pair
    question's "its copies are recorded here" and the ring's "copies recorded
    on" both mean this."""
    if not placement:
        return False
    views = [view for view in row.get("prepared_copies") or []
             if topology_id is None or view.get("topology_id") in (None, topology_id)]
    # Each required snapshot by its manifest; schema 2 has one, unnamed.
    manifests = {member.get("snapshot_manifest_id") for member in members(row).values()} \
        if isinstance(row.get("snapshots"), dict) else {None}
    return all(any(view.get("rank") == rank and view.get("node_id") == node
                   and (manifest is None or view.get("snapshot_manifest_id") == manifest) for view in views)
               for manifest in manifests for rank, node in enumerate(placement))


def ring_placements(row: dict, order: list[str], pairs: list[tuple[str, str]]) -> list[tuple[str, ...]]:
    """Where a recipe can serve on a saved ring, in the order the readiness
    phrase names them: each saved node, in saved order, for a one-node
    recipe; for a two-node recipe each pair of neighbours in ring_pairs'
    order, each followed by its reverse (role order matters: the first node
    serves the API)."""
    if row["geometry"]["nodes"] == 1:
        return [(node,) for node in order]
    return [placement for pair in pairs for placement in (tuple(pair), tuple(reversed(pair)))]


def offered_order(row: dict, pair, topology_id: str | None) -> tuple[str, ...]:
    """The order the pair question offers one cable in: the order whose copies
    this saved cluster's records show complete when exactly one order has
    them (it is the order Prepare used, so Start finds each rank's copy),
    else ring_pairs' order, its lower saved rank first."""
    pair, reverse = tuple(pair), tuple(reversed(pair))
    if topology_id and copies_recorded(row, reverse, topology_id) and not copies_recorded(row, pair, topology_id):
        return reverse
    return pair


def asks_for_a_pair(row: dict, names: NodeNames) -> bool:
    """Whether Serve a model… asks which two neighbours serve ROW: a two-node
    recipe Start can run, on a saved ring, that does not pass data around a
    loop of its nodes (such a recipe serves on the ring's own order)."""
    return (names.ring and row["geometry"]["nodes"] == 2 and not ring_pattern(row)
            and not start_unsupported(row))


def pair_lines(row: dict, pairs: list[tuple[str, str]], names: NodeNames, *, width: int,
               inventory: dict | None = None, entries: list[dict] = (), topology_id: str | None = None) -> list[str]:
    """The pair question of a two-node recipe on a ring: a title, the pair the
    cursor starts on (the first choice), then one choice per neighbouring
    pair, in ring_pairs' order, each cable in offered_order: the order its
    copies are recorded in, when only one is. Each names both machines and
    the one that serves the API, says which is what Start uses when no
    machines are named, and what saved records and the captured service
    inventory already show there: the recipe's copies recorded in this
    order, its model files on one of them, a service running. A choice too
    wide goes on to "line" rows."""
    import textwrap
    model = clean(row["model_id"])
    lines = [f"title\tWhich two neighbouring machines should serve {model}?"]
    pairs = [offered_order(row, pair, topology_id) for pair in pairs]
    default = tuple(names.order[:2])
    if pairs:
        lines.append(f"default\t{','.join(pairs[0])}")
    homes = {(member.get("home") or {}).get("node_id") for member in members(row).values()}
    services = []
    if inventory:
        from scripts.inventory_menu import project, project_others
        catalog = [{"spec_id": entry["spec_id"], "model_id": entry["model_id"], "nodes": entry["geometry"]["nodes"]}
                   for entry in entries]
        try:
            found = {**project(inventory, catalog), **project_others(inventory, catalog)}
        except ValueError:
            found = {}
        services = [service for service in found.values() if service["state"] in ACTIVE]
    for index, pair in enumerate(pairs):
        hosts = [names(node) for node in pair]
        hints = [f"{hosts[0]} and {hosts[1]}, API on {hosts[0]}"]
        if pair == default:
            hints.append("what Start uses when no machines are named")
        if copies_recorded(row, pair, topology_id):
            hints.append("its copies are recorded here")
        else:
            hints += [f"its model files are on {names(node)}" for node in pair if node in homes][:1]
        for service in services:
            there = [host for host in service["hosts"] if host in hosts]
            if there:
                hints.append(f"{clean(service['model_id'])} is {SERVICE_STATES.get(service['state'], service['state'])}"
                             f" on {_list(there)}")
        wrapped = textwrap.wrap("; ".join(hints), max(MIN_WIDTH, width - 2), subsequent_indent="  ",
                                break_long_words=True, break_on_hyphens=False)
        lines.append(f"node\t{','.join(pair)}\t{wrapped[0]}")
        lines += [f"line\t{text}" for text in wrapped[1:]]
    return lines


def without_home(row: dict) -> list:
    """Required snapshots with no recorded home, in the order they are recovered."""
    snapshots = members(row)
    return [name for name in sorted(snapshots, key=lambda name: (name != "target", name or ""))
            if not snapshots[name].get("home")]


def archive_available(row: dict, name, archive_location: str, *, archives: dict | None = None) -> bool:
    if archive_location != "configured":
        return False
    kind = (archives if archives is not None else archive_facts(row))[name][0]
    return kind in ("present", "verified")


def running_nodes(inventory: dict | None, spec_id: str) -> list[str]:
    """The node_ids SPEC_ID's service runs on in the inventory, in role order
    (rank 0 first); empty when the inventory does not say."""
    from scripts.inventory_menu import rank_order
    for service in (inventory or {}).get("services") or []:
        if isinstance(service, dict) and service.get("conf") == spec_id:
            ranks = sorted((rank for rank in service.get("ranks") or [] if isinstance(rank, dict)), key=rank_order)
            nodes = [((inventory.get("nodes") or {}).get(rank.get("node")) or {}).get("node_id") for rank in ranks]
            return [str(node) for node in nodes] if nodes and all(nodes) else []
    return []


def own_service(row: dict, inventory: dict | None, entries: list[dict]) -> dict | None:
    """This recipe's service in the inventory, projected (state, hosts, node_id), or None."""
    if not inventory:
        return None
    from scripts.inventory_menu import project
    catalog = [{"spec_id": entry["spec_id"], "model_id": entry["model_id"], "nodes": entry["geometry"]["nodes"]}
               for entry in entries]
    try:
        return project(inventory, catalog).get(row["spec_id"])
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# The model list
# ---------------------------------------------------------------------------

def ring_pattern(row: dict) -> bool:
    """Older vLLM rows carry only the environment declaration."""
    from release_spec.serving_requirements import ring_pattern as declares
    if "serving_requirements" in row:
        return row["serving_requirements"]["placement"]["cabling"] == "loop"
    return row["geometry"]["nodes"] > 1 and declares(row.get("container_env"))


def is_flare(row):
    return row.get("serving_requirements", {}).get("engine") == "flare"


def requires_saved_ring(row):
    return row.get("serving_requirements", {}).get("placement", {}).get("saved_order_required", False)


def saved_ring_error(row, topology, serving, topology_id):
    """Only Flare requires the entire verified ring in its original order."""
    if not requires_saved_ring(row):
        return None
    from scripts.flare_plan import checked_placement
    try:
        checked_placement(topology, serving, topology_id)
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        return READINESS["saved-ring"]
    return None


def placement_blocker(row, names, serving, inventory=None, topology=None):
    """Check the operator's selection and any inventory against the same saved record."""
    if not requires_saved_ring(row):
        return None
    if topology is None:
        topology = names.topology
    from scripts.topology_manifest import extract_topology
    try:
        topology_id = extract_topology(topology)["topology_id"]
    except (ValueError, KeyError, TypeError, AttributeError):
        topology_id = None
    error = saved_ring_error(row, topology, serving, topology_id)
    if error or inventory is None:
        return error
    return placement_error(inventory, serving, names, topology_id)


def machine_count(count: int) -> str:
    return node_count(count, unit="machine")


def readiness(row: dict, *, order: list[str], archive_location: str, sizes: dict,
              service: dict | None, ring: bool = False, host=None, pairs: list[tuple[str, str]] = (),
              topology_id: str | None = None, archives: dict | None = None, topology: dict | None = None) -> str:
    """One phrase for where the recipe stands, from saved records and the inventory.

    RING: the saved cluster is a ring. Its ranks 0 and 1 are neighbours, so a
    two-node recipe fits; three or more nodes always include two that are not.
    A recipe that passes data around a loop of its nodes fits on the whole ring,
    whose saved order follows the cables, and on no fewer nodes than that.

    HOST names a node_id for people. With it, on a ring, a one-node recipe and
    a two-node recipe that does not pass data around a loop name the nodes the
    phrase is about (see ring_readiness); PAIRS are ring_pairs' and
    TOPOLOGY_ID the saved cluster's. Without it, or on a full mesh, the phrase
    is the default placement's alone. "ready to start" carries the age of the
    saved check it rests on."""
    if service and service["state"] in ACTIVE:
        hosts = ", ".join(service["hosts"]) or "machines not identified"
        if service["state"] == "running":
            return READINESS["running"].format(hosts=hosts)
        return READINESS["service"].format(state=SERVICE_STATES[service["state"]], hosts=hosts)
    nodes = row["geometry"]["nodes"]
    if start_unsupported(row):
        return READINESS["unsupported"]
    if error := saved_ring_error(row, topology, order, topology_id):
        return error
    if order and nodes > len(order):
        return READINESS["too-big"].format(needed=machine_count(nodes), have=machine_count(len(order)))
    if ring and nodes > 2 and not ring_pattern(row):
        return READINESS["ring"]
    if ring and nodes > 2 and nodes != len(order):
        return READINESS["loop"].format(needed=machine_count(nodes), have=machine_count(len(order)))
    missing = without_home(row)
    if missing:
        if all(archive_available(row, name, archive_location, archives=archives) for name in missing):
            return READINESS["restore"]
        size = [sizes.get(name) for name in missing]
        text = short_size(sum(size)) if size and all(value is not None for value in size) else READINESS["unknown"]
        return READINESS["download"].format(size=text)
    if ring and host is not None and (nodes == 1 or not ring_pattern(row)):
        return ring_readiness(row, order=order, sizes=sizes, host=host, pairs=pairs, topology_id=topology_id)
    if row.get("checked_at") and row.get("local_state") == "ready":
        # The last saved check found the files ready; the list repeats no check, so it says when that was.
        from model_library.catalog import _checked
        label = "flare-files" if is_flare(row) else "ready"
        return f"{READINESS[label]} ({_checked(row.get('observation_age_seconds'))})"
    count = copies_needed(row, serving_nodes(row, order, recorded_node(row)))
    if not count:
        return READINESS["verify"]
    total = [sizes.get(name) for name in members(row)]
    text = (short_size(sum(total) * count) if total and all(value is not None for value in total)
            else READINESS["unknown"])
    return READINESS["copy"].format(count=machine_count(count), size=text)


def keep_pairs(text: str, room: int) -> str:
    """TEXT with each pair "first + second" that fits in ROOM columns held
    together by no-break spaces, so a wrapped line never splits a pair or
    starts with "+". Hostnames hold no spaces."""
    return re.sub(r"\S+ \+ \S+", lambda pair: pair.group().replace(" ", KEEP) if len(pair.group()) <= room
                  else pair.group(), text)


def placement_words(host, placement) -> str:
    """A placement for people: one node by its name; a pair in role order,
    "first + second", where the first serves the API."""
    return " + ".join(host(node) for node in placement)


def ring_readiness(row: dict, *, order: list[str], sizes: dict, host, pairs: list[tuple[str, str]],
                   topology_id: str | None) -> str:
    """The readiness phrase on a saved ring, where a recipe on one or two nodes
    can serve on several placements. It names the default placement
    (serving_nodes: a one-node recipe's machine its saved records name, where
    the machine question starts; a pair's ranks 0 and 1, which Start uses when
    no machines are named) and, when that is not ready to start, the first
    other placement whose copies this saved cluster's records show complete,
    in ring_placements' order, with how many more there are. When the
    default's own copies are recorded too and it needs only a check, those
    placements are in the same state, so one phrase names them all:
    "needs its files checked on DEFAULT or OTHER". Records alone never make
    files "ready": only the saved check does. Copies recorded for an earlier
    saved cluster, or without the saved cluster's topology_id, never
    count."""
    default = serving_nodes(row, order, recorded_node(row))
    if row.get("checked_at") and row.get("local_state") == "ready":
        # The saved check does not record which nodes it covered: name them
        # only when this cluster's records show the default placement complete.
        # The list repeats no check, so it says when that check was.
        from model_library.catalog import _checked
        checked = f" ({_checked(row.get('observation_age_seconds'))})"
        if topology_id and copies_recorded(row, default, topology_id):
            return READINESS["ready-on"].format(hosts=placement_words(host, default)) + checked
        return READINESS["ready"] + checked
    count = copies_needed(row, default)
    if not count:
        phrase = (READINESS["verify-on"].format(hosts=placement_words(host, default)) if default
                  else READINESS["verify"])
    else:
        # The same rule as the count: a node with one snapshot's home still needs the others.
        targets = nodes_needing_copies(row, default)
        total = [sizes.get(name) for name in members(row)]
        size = (short_size(sum(total) * count) if total and all(value is not None for value in total)
                else READINESS["unknown"])
        phrase = READINESS["copy-to"].format(hosts=_list([host(node) for node in targets]), size=size)
    if not topology_id:
        return phrase
    recorded = [placement for placement in ring_placements(row, order, pairs)
                if list(placement) != list(default) and copies_recorded(row, placement, topology_id)]
    if not recorded:
        return phrase
    if not count and copies_recorded(row, default, topology_id):
        return same_state(row, default, recorded, host)
    if row["geometry"]["nodes"] == 1:
        # One-node placements are short: up to two by name, then how many more.
        names = [host(placement[0]) for placement in recorded]
        hosts = _list(names) if len(names) <= 2 else f"{', '.join(names[:2])} and {len(names) - 2} more"
    else:
        hosts = placement_words(host, recorded[0])
        if len(recorded) > 1:
            hosts += f" and {_count(len(recorded) - 1, 'more pair', 'more pairs')}"
    return f"{phrase} · {READINESS['copies-recorded'].format(hosts=hosts)}"


def same_state(row: dict, default: list[str], recorded: list[tuple[str, ...]], host) -> str:
    """One phrase for placements in the same state: the default and every
    other placement whose copies are recorded, none checked. One-node: the
    default and up to two others by name, then how many more nodes; a pair:
    the default and the first other pair, then how many more pairs. The
    last alternative follows "or"."""
    one = row["geometry"]["nodes"] == 1
    named = [placement_words(host, placement) for placement in recorded[:2 if one else 1]]
    rest = len(recorded) - len(named)
    if rest:
        others = _count(rest, "more machine" if one else "more pair", "more machines" if one else "more pairs")
    else:
        others = named.pop()
    return READINESS["verify-or"].format(hosts=", ".join([placement_words(host, default), *named]), others=others)


def nodes_needing_copies(row: dict, serving: list[str]) -> list[str]:
    """Serving nodes still to receive a copy, from saved records: those that hold
    neither the home of every required snapshot nor a prepared copy recorded
    for this recipe. A node with one snapshot's home still needs a copy of a
    snapshot whose home is elsewhere. A saved record is not proof the copy
    still verifies; the plan's own preview says."""
    homes = [(member.get("home") or {}).get("node_id") for member in members(row).values()]
    copied = {view.get("node_id") for view in row.get("prepared_copies") or []}
    return [node for node in serving
            if not (homes and all(home == node for home in homes)) and node not in copied]


def copies_needed(row: dict, serving: list[str]) -> int:
    """How many serving nodes still need a copy, from saved records."""
    return len(nodes_needing_copies(row, serving))


def _listed_recipes(entries: list[dict]) -> list[dict]:
    """The Serve catalog before temporary search, comparison and machine filters."""
    return [row for row in entries if not row.get("historical")]


def _facts(rows: list[dict]) -> dict[str, list[str]]:
    """What tells each recipe apart from others of its model, without a digest or
    spec ID long enough to read as one (FORBIDDEN in the vocabulary test): an
    image is named by 8 characters. Number recipes in catalog order when
    their displayed facts match, including after shortening image digests."""
    found: dict[str, list[str]] = {}
    for spec, facts in distinguishing_facts(rows, unit="machine").items():
        words = []
        for part in facts.sets[0]:
            if match := re.fullmatch(r"image (?:sha256:)?([0-9a-f]{8})[0-9a-f]{4,}", part):
                part = "image " + match[1]
            words.append(part)
        found[spec] = words if facts.unique else []
    groups: dict[str, list[str]] = {}
    for row in rows:
        groups.setdefault(row.get("model_id"), []).append(row["spec_id"])
    for specs in groups.values():
        if len(specs) > 1:
            counts = Counter(tuple(found.get(spec, ())) for spec in specs)
            for index, spec in enumerate(specs, 1):
                if not found.get(spec) or counts[tuple(found[spec])] > 1:
                    found[spec] = [f"recipe {index} of {len(specs)}"]
    return found


def list_lines(entries: list[dict], *, width: int, inventory: dict | None, archive_location: str,
               order: list[str], repo: Path, writer: TerminalWriter | None = None,
               leave_out: frozenset = frozenset(), ring: bool = False, host=None,
               pairs: list[tuple[str, str]] = (), topology_id: str | None = None) -> list[str]:
    """The Serve list: a card per recipe grouped by model, each line the facts
    that tell it apart, its node count and one readiness phrase. Lines are
    KIND<TAB>TEXT, as the catalog list's cards: heading, spec, line, gap.
    LEAVE_OUT names recipes not to list, as Compare with another recipe
    leaves out the one it compares. HOST, PAIRS and TOPOLOGY_ID let a ring's
    phrases name their nodes (see readiness); on a ring each part of the
    phrase is a card part of its own, so a line breaks only between them."""
    width = max(MIN_WIDTH, min(MAX_WIDTH, width))
    recipes = _listed_recipes(entries)
    facts, names = _facts(recipes), short_model_names(recipes)
    shown = [row for row in recipes if row["spec_id"] not in leave_out]
    lines = []
    for index, row in enumerate(shown):
        if index == 0 or shown[index - 1].get("model_id") != row.get("model_id"):
            name = _fit_name(clean(row["model_id"]), clean(names[row["spec_id"]]) if row["spec_id"] in names
                             else None, width - CARD_NAME_COLUMN)
            if writer is not None:
                name = writer.paint(name, ["choice"] * len(name))
            lines.append("heading\t" + " " * CARD_NAME_COLUMN + name)
        parts = list(facts.get(row["spec_id"]) or [])
        if is_flare(row) and "Flare" not in parts:
            parts.insert(0, "Flare")
        phrase = readiness(row, order=order, archive_location=archive_location,
                           sizes=snapshot_sizes(repo, row["spec_id"]),
                           service=own_service(row, inventory, entries), ring=ring, host=host, pairs=pairs,
                           topology_id=topology_id, topology=getattr(host, "topology", None))
        # Keep one machine count, even when it also distinguishes this recipe.
        count = machine_count(row["geometry"]["nodes"])
        if phrase.startswith(f"needs {count}"):
            parts = [part for part in parts if part != count]
        elif count not in parts:
            parts.append(count)
        if (row.get("review") or {}).get("status") == "withdrawn":
            parts.insert(0, "withdrawn")
        if ring and host is not None:
            parts += [keep_pairs(part, width - CARD_WRAP_COLUMN) for part in phrase.split(" · ")]
        else:
            parts.extend(phrase.split(" · "))
        text = _card(parts, width)
        lines.append(f"spec\t{row['spec_id']}\t{text[0]}")
        lines += [f"line\t{line}" for line in text[1:]]
        if index == len(shown) - 1 or shown[index + 1].get("model_id") != row.get("model_id"):
            lines.append("gap")
    return lines


def _card(parts: list[str], width: int) -> list[str]:
    """PARTS on card lines, " · " between parts that share a line. A no-break
    space (KEEP) in a part holds its words on one line; it prints as a space."""
    import textwrap
    hang = " " * CARD_WRAP_COLUMN
    lines = textwrap.wrap(clean(parts[0]), width, initial_indent=" " * CARD_SPEC_COLUMN,
                          subsequent_indent=hang, break_long_words=True, break_on_hyphens=False)
    for part in parts[1:]:
        part = KEEP.join(clean(piece) for piece in part.split(KEEP))
        if len(lines[-1]) + 3 + len(part) <= width:
            lines[-1] += " · " + part
        else:
            lines.extend(textwrap.wrap(part, width, initial_indent=hang, subsequent_indent=hang,
                                       break_long_words=True, break_on_hyphens=False))
    return [line.replace(KEEP, " ") for line in lines]


def runs_on(inventory: dict | None, conf: str, node_ids: list[str]) -> bool:
    """Whether the inventory saw a rank of service CONF on one of NODE_IDS."""
    nodes = (inventory or {}).get("nodes") or {}
    for service in (inventory or {}).get("services") or []:
        if not isinstance(service, dict) or service.get("conf") != conf:
            continue
        for rank in service.get("ranks") or []:
            node = nodes.get(rank.get("node")) if isinstance(rank, dict) and isinstance(rank.get("node"), str) else None
            if isinstance(node, dict) and node.get("node_id") in node_ids:
                return True
    return False


def eligible_node_lines(row: dict, names: NodeNames, inventory: dict, checks: dict, width: int, catalog: list[dict],
                        switch_from: str | None = None, ready_only: bool = False) -> list[str]:
    """Prefer machines that can start now. Otherwise offer an explicit stop of a running service.
    SWITCH_FROM is the service Switch to another model… stops anyway: its machine stays on offer.
    READY_ONLY (Get a model ready…) starts and stops nothing: a machine without the memory to
    start now still receives the files, after the machines that could start."""
    import textwrap
    from math import isfinite
    nodes = inventory.get("nodes") or {}
    running = {(rank.get("node"), service.get("conf")) for service in inventory.get("services") or []
               for rank in service.get("ranks") or []
               if rank.get("running", service.get("state") == "running") is True}
    occupied = {key for key, _ in running}
    occupied.update(p.get("node") for field in ("unmanaged_gpu_processes", "unknown_gpu_processes")
                    for p in inventory.get(field) or [])
    available = {}
    needs_stop = {}
    in_place = {}
    short = set()
    unknown = set(names.order)
    for key, observation in nodes.items():
        node = observation.get("node_id")
        if node not in names.order or observation.get("probe_status") != "ok" or not observation.get("confirmed"):
            continue
        try:
            status, output = checks[node]
            check = json.loads(Path(output).read_text())
            free = float(check["head_available_gib"])
            if (check["kind"] != "pulsar-memory-check" or check["mode"] != "cold-start"
                    or check["result"] != {0: "pass", 1: "fail", 2: "warn"}[int(status)]
                    or not isfinite(free) or free < 0):
                continue
        except (OSError, KeyError, TypeError, ValueError):
            continue
        unknown.discard(node)
        if check["result"] == "fail" and ready_only:
            short.add(node)
            available[node] = (key in occupied, False, free)
            continue
        if check["result"] == "fail":
            stops, notes = services_in_the_way(inventory, row, [node], catalog)
            freed = {stop["conf"] for stop in stops if (key, stop["conf"]) in running}
            if freed and not any(note.blocks for note in notes):
                needs_stop[node] = (True, False, free)
                # Switch replaces the service it stops on its own machine, too.
                if switch_from in freed:
                    in_place[node] = needs_stop[node]
            continue
        available[node] = (key in occupied, check["result"] == "warn", free)
    # If no machine can start now, preserve the existing explicit Stop-then-Start plan.
    available = {**available, **in_place} if available else needs_stop
    unobserved = ", ".join(names(n) for n in names.order if n in unknown)
    if not available and unknown:
        return [f"unavailable\tNo eligible machine was established. Could not check: {unobserved}."]
    if not available:
        return ["unavailable\tNo confirmed machine passed the Docker and cold-start memory checks."]
    preferred = recorded_node(row)
    default = min((n for n in names.order if n in available),
                  key=lambda n: (n in short, *available[n][:2], n != preferred, -available[n][2]))
    lines = [f"title\tWhich machine should serve {clean(row['model_id'])}?", f"default\t{default}"]
    if unknown:
        lines[0] += f" Could not check: {unobserved}."
    for node in names.order:
        if node not in available:
            continue
        busy, warn, free = available[node]
        label = f"{names(node)} · {free:g} GiB available · Docker OK · {'occupied' if busy else 'idle'}"
        if node in needs_stop:
            label += " · stop required; memory rechecked afterward"
        if node in short:
            label += " · files only; not enough free memory to start now"
        if warn:
            label += " · memory warning"
        if node == default:
            label += " · recommended"
        parts = textwrap.wrap(label, width=max(16, width - 4))
        lines.append(f"node\t{node}\t{parts[0]}")
        lines.extend(f"line\t{part}" for part in parts[1:])
    return lines


def node_lines(row: dict, order: list[str], names: NodeNames, *, width: int) -> list[str]:
    """The machine question of a one-node recipe: a title, the node the cursor
    starts on (where its files are), then one choice per confirmed node."""
    model = clean(row["model_id"])
    lines = [f"title\tWhich machine should serve {model}?"]
    files = recorded_node(row)
    if files in order:
        lines.append(f"default\t{files}")
    homes = {(member.get("home") or {}).get("node_id") for member in members(row).values()}
    copies = {view.get("node_id") for view in row.get("prepared_copies") or []}
    for node in order:
        host = names(node)
        if node in homes:
            label = f"{host} — its model files are here"
        elif node in copies:
            label = f"{host} — a copy of its files is here"
        else:
            label = host
        lines.append(f"node\t{node}\t{label if len(label) <= width - 2 else host}")
    return lines


# ---------------------------------------------------------------------------
# Where missing files come from
# ---------------------------------------------------------------------------

def home_nodes(count: int, serving: list[str], order: list[str]) -> list[str]:
    """Where Download, Restore and Register may put the home of a recipe on
    COUNT nodes. One node: any confirmed node. More: Acquire and Restore take
    a home only on a saved rank below COUNT, so its serving nodes among those;
    when the chosen nodes hold none of them, such as a pair at saved ranks 2
    and 3 of a ring, those default nodes, and Prepare copies to the pair. The
    home may be outside the nodes that serve."""
    if count == 1:
        return list(order)
    default = list(order[:count])
    return [node for node in serving if node in default] or default


def file_sources(row: dict, *, serving: list[str], order: list[str], archive_location: str,
                 files: dict[str, list[str]] | None = None, source: str | None = None,
                 files_node: str | None = None, not_found: frozenset = frozenset()) -> list[dict]:
    """Where each snapshot without a home comes from, in the design's order:
    files found on a node with no record naming them, then the archive, then
    a download. SOURCE (archive or download) is the operator's Change…, which
    skips found files. FILES_NODE is where restored or downloaded files go:
    the first serving machine unless the operator changes it (D9); a multi-node
    recipe keeps them on a node that home_nodes allows, one of its serving
    nodes where it can. NOT_FOUND names snapshots whose found files
    Download's own plan did not take."""
    allowed = home_nodes(row["geometry"]["nodes"], serving, order)
    first = serving[0] if serving and serving[0] in allowed else (allowed[0] if allowed else None)
    destination = files_node if files_node in allowed else first
    result = []
    snapshots = members(row)
    for name in without_home(row):
        manifest = str(snapshots[name].get("snapshot_manifest_id"))
        holders = [node for node in (files or {}).get(manifest, []) if node in allowed]
        archive = archive_available(row, name, archive_location)
        if source is None and holders and name not in not_found:
            result.append({"snapshot": name, "kind": "register", "node": holders[0], "archive": archive})
        elif (source == "archive" or source is None) and archive:
            result.append({"snapshot": name, "kind": "restore", "node": destination, "archive": True})
        else:
            result.append({"snapshot": name, "kind": "download", "node": destination, "archive": archive})
    return result


# ---------------------------------------------------------------------------
# Previews
# ---------------------------------------------------------------------------

def load_json(path: str | None) -> Any:
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def envelope_result(document: Any) -> tuple[dict | None, dict | None]:
    """(result, error) of a public JSON envelope; a bare document is its own result."""
    if not isinstance(document, dict):
        return None, None
    if "ok" in document:
        if document.get("ok") is True and isinstance(document.get("result"), dict):
            return document["result"], None
        error = document.get("error")
        return None, error if isinstance(error, dict) else {"message": "the preview failed"}
    return document, None


def reviewed_preview(name: str, document: Any, failed: bool) -> dict:
    """Keep a command's refusal. A failed command cannot establish readiness."""
    if (isinstance(document, dict) and type(document.get("schema_version")) is int
            and document["schema_version"] == 1 and not ("result" in document and "error" in document)):
        if document.get("ok") is False and isinstance(document.get("error"), dict):
            return document
        if not failed and document.get("ok") is True and isinstance(document.get("result"), dict):
            return document
    step = {"image": "serving image", "prepare": "file preparation", "start": "Start"}.get(name, "restore")
    return {"ok": False, "error": {"message": f"the {step} preview did not finish successfully"}}


def review_flare_grants(plan, step, document, row, topology_id):
    """Require the same storage review for grants from every menu entry point."""
    from model_library.planning import flare_grant
    home = row["home"]
    selection = {**plan, "membership": {"id": topology_id},
                 "file_sets": {"target": {"manifest": row["snapshot_manifest_id"]}}}
    stamp = storage_review(selection, step, document)
    if document.get("blockers") or document.get("blocker_details") or not home:
        raise ValueError("missing eligible preparation")
    grants = []
    for item in document["actions"]:
        is_home = item["node_id"] == home["node_id"]
        if item.get("flare_access") == "verify" and "flare_grant" not in item and item["action"] != "copy":
            continue
        grant = item["flare_grant"]
        path = grant["path"]
        if (item.get("flare_access") != "grant" or grant != flare_grant(path, is_home)
                or type(grant["is_home_view"]) is not bool or type(grant["uid"]) is not int
                or not path.isprintable() or not Path(path).is_absolute() or ".." in Path(path).parts
                or not path.endswith("/snapshots/" + row["snapshot_revision"])
                or (is_home and path != home["path"])
                or item["action"] not in ("reuse", "rebind", "home-view" if is_home else "copy")):
            raise ValueError("unexpected Flare grant")
        grants.append({**grant, "host": plan["hosts"][item["rank"]]})
    if not grants:
        raise ValueError("no permission changes")
    step["storage_review"] = stamp
    step["facts"]["flare_grants"] = grants
    step["authority"] = True
    step["preview"].insert(-2, GRANT_OPTION)
    step["command"].insert(-1, GRANT_OPTION)


def image_lacking(plan: dict | None) -> list[str] | None:
    """Topology indexes of serving nodes without the pinned image, or None when unreadable."""
    if not isinstance(plan, dict) or plan.get("kind") != "pulsar-image-check":
        return None
    ranks = plan.get("ranks")
    if not isinstance(ranks, list):
        return None
    return [str(rank.get("topology_index")) for rank in ranks
            if isinstance(rank, dict) and rank.get("state") in ("missing", "other-name")]


def image_mode(plan: dict) -> str:
    """copy when this machine (topology index 0) is a serving node with the
    image; otherwise pull, which needs authority: whether this machine holds
    the image is not observed when it does not serve."""
    for rank in plan.get("ranks") or []:
        if isinstance(rank, dict) and rank.get("topology_index") == 0 and rank.get("state") == "ok":
            return "copy"
    return "pull"


def hf_finding(document: Any, host: str) -> tuple[str | None, str | None]:
    """(blocker, warning) for downloads to HOST from its prerequisites answer.

    A missing or unusable CLI blocks that destination; a rejected login warns;
    a Hub that could not be reached is not checked, never a failure."""
    from scripts.prerequisites import rows
    try:
        found = {identifier: (level, message) for level, identifier, message in rows(document)}
        hf = document["prerequisites"]["hf"]
    except (KeyError, TypeError, AttributeError):
        return None, f"hf on {host} was not checked: its prerequisites could not be read"
    blocker = warning = None
    if hf.get("state") != "ok":
        message = found.get("hf_cli", ("", "hf CLI not usable"))[1].replace("this node", host)
        blocker = f"Downloads to {host} need the hf CLI: {message}"
    login = hf.get("login")
    if not blocker and login in ("rejected", "not-reached"):
        warning = found["hf_login"][1].replace("this node", host)
    return blocker, warning


# ---------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------

def spec_ref(spec_id: str, entries: list[dict]) -> str:
    """How a command the menu runs names a spec: by its complete ID. `--json`
    requires it (the exact-ID contract), and `image` takes no shortened ID."""
    return spec_id


def shown(command: list[str], entries: list[dict]) -> str:
    """Show a pasteable command with an unambiguous spec reference."""
    return shlex.join(displayed_command(command, (entry["spec_id"] for entry in entries)))


def compose(row: dict, entries: list[dict], *, names: NodeNames, node: str | None = None,
            archive_location: str = "not-configured", sizes: dict | None = None,
            inventory: dict | None = None, inventory_error: str | None = None,
            sources: list[dict] | None = None, previews: dict | None = None,
            hf: Any = None, unanswered: list[str] = (), ready_only: bool = False,
            api_key: str | None = None, image_source: str | None = None, stop: str | None = None,
            restart: bool = False, from_home: bool = False, repo_root: Path | None = None) -> dict:
    """The plan for serving ROW, from saved records and the previews given.

    PREVIEWS maps "restore:NAME", "prepare", "image" and "start" to their
    parsed documents (an envelope or a bare plan); a missing key is a preview
    that did not run. SOURCES comes from file_sources. HF is the download
    destination's prerequisites answer. UNANSWERED lists node_ids that did not
    answer the last discovery: a plan that serves on one does not run.
    IMAGE_SOURCE "pull" is the operator's Change… to pull the serving image
    from its registry where a copy from this machine is possible too.

    STOP names a service the operator chose to stop, by its spec ID: Switch
    to another model… stops it directly before Start even when it runs on
    other nodes. RESTART plans Stop then Start of ROW's own service on the
    nodes it runs on, and nothing else: no files, copies or image."""
    previews = previews or {}
    sizes = sizes or {}
    spec = row["spec_id"]
    model = clean(row["model_id"])
    order = names.order
    nodes = row["geometry"]["nodes"]
    serving = serving_nodes(row, order, node)
    hosts = [names(item) for item in serving]
    ref = spec_ref(spec, entries)
    # Named nodes (the pair question, or Restart of a service Start ran on
    # them): Prepare, the image and Start name them, in the same order.
    placement = placement_args(row, names, serving, node)
    facts = _facts(_listed_recipes(entries)).get(spec, [])
    told = [part for part in facts if part != machine_count(nodes)]
    plan: dict = {"kind": PLAN_KIND, "spec_id": spec, "model_id": model, "ready_only": ready_only,
                  "restart": restart, "pair_choice": bool(node and "," in node and asks_for_a_pair(row, names)),
                  "title": (f"{'Get' if ready_only else 'Restart' if restart else 'Serve'} {model}"
                            + (f" ({' · '.join(told)})" if told else "")
                            + (" ready" if ready_only else "") + (f" on {_list(hosts)}" if hosts else "")),
                  "serving": serving, "hosts": hosts, "steps": [], "blocked": [], "warnings": [], "notes": [],
                  "projected": [], "stopped": [], "already": None, "api_key": api_key}
    blocked, steps = plan["blocked"], plan["steps"]
    requirements = row.get("serving_requirements", {})
    if requirements.get("authentication") == "required_rank_zero":
        plan["api_key"] = KEY_ON_RANK_ZERO
        plan["engine"] = requirements["engine"]
        access = requirements["snapshot_access"]
        plan["access"] = (f"Flare user {access['uid']} needs read access to files and read and traverse access "
                          "to directories on every serving machine. Prepare requires separate approval for grants.")
    if start_unsupported(row):
        blocked.append(f"This Stack cannot start this recipe: {start_unsupported(row)}.")
        return plan
    if not serving:
        blocked.append(f"It needs {machine_count(nodes)}; the cluster has {machine_count(len(order))}."
                       if nodes > 1 else "No machine was chosen to serve it.")
        return plan
    if error := placement_blocker(row, names, serving, inventory):
        blocked.append(error)
        return plan
    if names.ring and nodes > 2 and not ring_pattern(row):
        from scripts.topology_manifest import RING_CABLING
        blocked.append(f"Start refuses it: {RING_CABLING}.")
        return plan
    if names.ring and nodes > 2 and nodes != len(order):
        from scripts.topology_manifest import RING_LOOP
        blocked.append(f"Start refuses it: {RING_LOOP}; on this ring only all {machine_count(len(order))} form one.")
        return plan
    silent = [names(item) for item in serving if item in unanswered]
    if silent:
        blocked.append(f"{_list(silent)} did not answer the last cluster check, so Pulsar cannot tell whether "
                       f"{'it is' if len(silent) == 1 else 'they are'} down or gone. Review detected changes… "
                       "under Cluster… keeps or leaves out a machine that does not answer.")
    # What runs now, from one inventory: this recipe's own service, and others on its nodes.
    if inventory_error or not inventory:
        blocked.append(f"Running services could not be checked: {inventory_error or 'no inventory'}. "
                       "Unknown is not absent, so the plan does not run.")
        return plan
    service = own_service(row, inventory, entries)
    if from_home and service and service["modified"] and not service["catalog_conflict"]:
        plan["modified_service"] = True
    if service and service["state"] == "running" and not ready_only and not restart:
        plan["already"] = f"{model} is already running on {_list(service['hosts'])}."
        running = running_nodes(inventory, spec)
        if running and running != list(serving):
            # The operator chose other machines: there is something to do, but not here.
            chosen = _list(plan["hosts"])
            plan["already"] = (f"{model} already runs on {_list(service['hosts'])}, not on {chosen}. A recipe runs "
                               f"as one service: to serve it on {chosen}, stop it first with Running services… → "
                               "Stop…, then serve it again. Restart… there starts it again where it runs.")
            plan["elsewhere"] = True
        return plan
    from scripts.service_status import unobserved_nodes
    # A node the inventory did not observe matters when it serves, or when it cannot be identified.
    unseen = [clean(item["node"]) for item in unobserved_nodes(inventory["nodes"])
              if not item.get("node_id") or item["node_id"] in serving]
    if unseen:
        blocked.append(f"The service inventory did not observe {_list(unseen)}, so what runs there is unknown, "
                       "not absent. The plan does not run until it does.")
    catalog = [{"spec_id": entry["spec_id"], "model_id": entry["model_id"], "nodes": entry["geometry"]["nodes"]}
               for entry in entries]
    start = previews.get("start")
    start_result, start_error = envelope_result(start)
    records = [record for record in (start_error or {}).get("details") or [] if isinstance(record, dict)]
    ports = [int(match.group(1)) for record in records if record.get("blocker") == "port_in_use"
             for match in [re.fullmatch(r"port ([0-9]+)", clean(record.get("detail") or record.get("message") or ""))]
             if match]
    try:
        stops, notes = services_in_the_way(inventory, row, serving, catalog, ports)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        blocked.append(f"The service inventory could not be read: {exc}.")
        return plan
    if restart:
        if is_flare(row):
            if repo_root is not None and not from_home:
                blocked.append("Use Running services from Home to review Stop before restarting Flare.")
            if stops or any(getattr(note, "blocks", True) for note in notes):
                blocked.append("Another service or container occupies the Flare ring. Review Running services first.")
            if blocked:
                return plan
        from scripts.serve_recovery import restart_blocker
        if reason := restart_blocker(row, repo_root, inventory, target=plan):
            blocked.append(reason)
            return plan
        return _restart(plan, row, entries, inventory, service, stops, hosts, placement, ref)
    # Keep the dry run's port conflicts for the final check before Stop.
    # Restart has no earlier Start preview. It checks its own service instead.
    plan["port_conflicts"] = [record for record in records if record.get("blocker") == "port_in_use"]
    if stop and stop != spec:
        _switch_from(plan, stop, stops, inventory, catalog)
    # What this plan cannot stop. GPU processes are notes: Start measures the
    # memory. So are containers Pulsar did not start that have all exited:
    # they hold no port or memory. Anything else on a serving node blocks.
    # A plan that only gets the model ready starts nothing, so what runs on
    # its nodes neither blocks it nor needs a note: Prepare's own preview
    # says what keeps it from writing a copy.
    for note in [] if ready_only else notes:
        if getattr(note, "exited", False):
            plan["notes"].append(f"{note}. The plan leaves them alone; Start checks the port and memory itself.")
        elif not getattr(note, "blocks", True):
            plan["notes"].append(str(note))
        else:
            blocked.append(f"{note}. Pulsar cannot stop it from this plan.")

    # 1. Files: found, restored or downloaded, per required snapshot without a home.
    for found in sources or []:
        name, kind, where = found["snapshot"], found["kind"], found["node"]
        host = names(where) if where else "the first serving machine"
        selector = names.selector(where) if where else host
        snapshot = ["--snapshot", str(name)] if name is not None else []
        what = "the model files" if name in (None, "target") else f"the files of {name}, a model it also loads"
        size = sizes.get(name)
        amount = _kept(short_size(size)) if size is not None else "size unknown"
        step = {"kind": kind, "snapshot": name, "node": where, "authority": False, "projected": False,
                "archive": bool(found.get("archive")), "facts": {"kind": kind, "node": where}}
        if kind == "register":
            step["sentence"] = (f"Check and record {what} found on {host}, which Pulsar has no record of; nothing "
                                "is downloaded when they match. They become its home, the copy Pulsar keeps.")
            step["changes"] = f"records the files on {host}"
            step["command"] = ["./pulsar", "model", "acquire", ref, *snapshot, "--node", selector, "--yes"]
            step["preview"] = ["./pulsar", "model", "acquire", ref, *snapshot, "--node", selector, "--plan", "--json"]
            step["projected"] = True
        elif kind == "restore":
            preview = previews.get(f"restore:{name}")
            document, error = envelope_result(preview)
            free = ""
            if document and document.get("kind") == "pulsar-restore-plan":
                if document.get("eligible") is False:
                    # Such as a copy route through the neighbours that cannot be proven.
                    blocked.append(f"Restoring {what} to {host} cannot run: {_restore_blockers(document, names)}.")
                space = (document.get("destination_space") or {}).get("available")
                if type(space) is int and space >= 0:
                    free = f"; {_kept(short_size(space))} free there"
                    if size is not None and space < size:
                        blocked.append(f"{host} has {short_size(space)} free; restoring {what} needs {amount}.")
            elif error is not None or preview is not None:
                blocked.append(f"Restoring {what} to {host} cannot run: "
                               f"{clean((error or {}).get('message') or 'its preview did not finish')}.")
            else:
                step["projected"] = True
            step["sentence"] = (f"Restore {what} from the archive to {host} ({amount}{free}). They become its "
                                "home, the copy Pulsar keeps.")
            step["changes"] = f"writes {amount} on {host}"
            step["command"] = ["./pulsar", "model", "restore", ref, *snapshot, "--node", selector, "--yes"]
            step["preview"] = ["./pulsar", "model", "restore", ref, *snapshot, "--node", selector, "--plan", "--json"]
        else:
            step["sentence"] = (f"Download {what} from Hugging Face to {host} ({amount}). They become its home, "
                                "the copy Pulsar keeps.")
            step["changes"] = f"writes {amount} on {host}"
            step["command"] = ["./pulsar", "model", "acquire", ref, *snapshot, "--node", selector, "--yes"]
            step["preview"] = ["./pulsar", "model", "acquire", ref, *snapshot, "--node", selector, "--plan", "--json"]
            step["projected"] = True
            blocker, warning = hf_finding(hf, host) if hf is not None else (
                None, f"hf on {host} was not checked")
            if blocker:
                blocked.append(blocker + " Change… keeps the files on another machine.")
                plan["change_node"] = True
            if warning:
                plan["warnings"].append(warning)
        steps.append(step)

    # 2. Copies to every serving node.
    prepare = previews.get("prepare")
    homes = {(member.get("home") or {}).get("node_id") for member in members(row).values()}
    homes |= {found["node"] for found in sources or []}
    homes.discard(None)
    # Where each required snapshot's files are, or will be after its files step.
    placed = {name: (member.get("home") or {}).get("node_id") for name, member in members(row).items()}
    placed.update({found["snapshot"]: found["node"] for found in sources or []})

    def without_every_snapshot(nodes: list[str]) -> list[str]:
        """The serving nodes that lack a required snapshot. Each node needs every
        snapshot, so a node that holds one snapshot's home still needs a copy of
        a snapshot whose home is on another node."""
        return [item for item in nodes if not placed or any(node != item for node in placed.values())]

    each = [sizes.get(name) for name in members(row)]
    amount = _kept(short_size(sum(each))) if each and all(value is not None for value in each) else None

    def copy_sentence(targets: list[str], tail: str) -> str:
        """Copy … to TARGETS: "them" after a files step, else from where the files are."""
        lead = "Copy them" if sources else (
            f"Copy the model files from {_list([names(item) for item in sorted(homes)])}" if homes
            else "Copy the model files")
        # A node that holds one snapshot's home needs the others only: the figure is a ceiling there.
        most = "up to " if any(item in homes for item in targets) else ""
        size = f" ({most}{amount}{' each' if len(targets) > 1 else ''})" if amount else ""
        return f"{lead} to {_list([names(item) for item in targets])}{size}{tail}"

    if prepare is not None or sources or row.get("local_state") != "ready" or not row.get("checked_at"):
        step = {"kind": "prepare", "authority": False, "projected": prepare is None, "node": None,
                "command": ["./pulsar", "model", "prepare", ref, *placement, "--yes"],
                "preview": ["./pulsar", "model", "prepare", ref, *placement, "--plan", "--json"]}
        document, error = envelope_result(prepare)
        kind = _plan_document(document).get("kind") if isinstance(document, dict) else None
        if kind in ("pulsar-preparation-plan", "pulsar-preparation-set-plan"):
            effect = plan_effect("prepare", document)
            copied = sorted({str(action["node_id"]) for action in _plan_actions(document)
                             if action.get("action") == "copy"}, key=lambda item: order.index(item)
                            if item in order else len(order))
            step["facts"] = {"copy_to": copied}
            if plan_blocked(document):
                for line in plan_summary("prepare", row, document, names=names):
                    blocked.append(line.removeprefix("Blocked: "))
            elif is_flare(row) and any(item.get("flare_access") == "grant" for item in _plan_actions(document)):
                try:
                    review_flare_grants(plan, step, document, row, inventory["topology_id"])
                except (AttributeError, KeyError, TypeError, ValueError):
                    blocked.append("The Flare snapshot permissions could not be verified. Preview Prepare again.")
            taken = effect["taken_over"]
            takeover = (f" It takes over {_count(taken, 'copy', 'copies')} "
                        f"{taken_over_reason(taken, effect['taken_over_reordered'])}, whose files still verify; "
                        "they are not copied again." if taken else "")
            # A bind records, for this recipe, files another recipe's prepared
            # copy already holds on that node; the two recipes then share it.
            bound = sorted({str(action["node_id"]) for action in _plan_actions(document)
                            if action.get("action") == "bind"}, key=lambda item: order.index(item)
                           if item in order else len(order))
            shared = (f" {_list([names(item) for item in bound])} already "
                      f"{'holds' if len(bound) == 1 else 'hold'} them as another recipe's prepared copy, which "
                      "this recipe will share." if bound else "")
            if copied:
                # A copy to a node that shares no cable with this one says what it passes through.
                route = "".join(" " + line for line in copy_route_sentences(document, names))
                step["sentence"] = copy_sentence(copied, "." + route + takeover + shared)
                step["changes"] = f"writes a prepared copy on {_list([names(item) for item in copied])}"
            else:
                step["sentence"] = (f"Check the files on {_list(hosts)} and record them for this recipe; nothing "
                                    "is copied." + takeover + shared)
                step["changes"] = "records only"
                # Only "reuse" writes nothing: every other action (home-view,
                # bind, rebind, adopt, copy) records a prepared copy for this
                # recipe, which Start needs, so its step stays.
                writes = [action for action in _plan_actions(document) if action.get("action") != "reuse"]
                if not writes and not step["authority"] and row.get("local_state") == "ready" and not sources:
                    step = None
            if step and step["authority"]:
                step["sentence"] += " Ask before granting Flare access to the listed copies."
                step["changes"] = ("records the files" if not copied else step["changes"]) + " and grants Flare access"
        elif prepare is not None:
            error = error or {"message": "its preview did not return a plan"}
            blocked.append(f"Copying the files cannot be planned: {clean(error.get('message') or 'its preview failed')}.")
            step["facts"] = {"copy_to": without_every_snapshot(serving)}
            step["sentence"] = "Copy the model files to the serving machines that lack them."
            step["changes"] = "writes prepared copies"
        else:
            # No home yet, or no preview: Prepare's own plan runs when its turn comes.
            targets = without_every_snapshot(serving)
            step["facts"] = {"copy_to": targets}
            if targets:
                tail = ("." if from_home else "; a copy there that still verifies is taken over, not copied again.")
                step["sentence"] = copy_sentence(targets, tail)
                step["changes"] = f"writes a prepared copy on {_list([names(item) for item in targets])}"
            else:
                step["sentence"] = f"Check the files on {_list(hosts)} and record them for this recipe."
                step["changes"] = "records only"
        if step is not None:
            if step["projected"] and is_flare(row):
                step["sentence"] += " If Flare needs new permissions, review a new plan after the files arrive."
            steps.append(step)

    # 3. The serving image.
    image = previews.get("image")
    image_doc, image_error = envelope_result(image)
    lacking = image_lacking(image_doc)
    if image is None:
        plan["notes"].append("The serving image was not checked yet; Start checks it.")
    elif lacking is None:
        blocked.append("The serving image could not be checked: "
                       f"{clean((image_error or {}).get('message') or 'its preview did not finish')}.")
    elif lacking and is_flare(row):
        blocked.append("Flare needs its verified image on every machine. Review it separately with pulsar image stage SPEC --plan.")
    elif lacking:
        by_index = {str(index): item for index, item in enumerate(order)}
        targets = [by_index.get(index, index) for index in lacking]
        where = _list([names(item) for item in targets])
        mode = image_mode(image_doc)
        # Both sources are possible only where this machine's image was observed.
        copy_possible = mode == "copy"
        if image_source == "pull":
            mode = "pull"
        elif image_source == "copy" and not copy_possible:
            blocked.append("The selected image copy is unavailable. Review a registry pull separately.")
            mode = "copy"
        pull = ["--pull"] if mode == "pull" else []
        steps.append({"kind": "image", "authority": mode == "pull", "projected": False, "node": None,
                      "facts": {"mode": mode, "nodes": lacking, "copy_possible": copy_possible},
                      "sentence": (f"Pull the serving image on {where} (exact digest, from its registry)."
                                   if mode == "pull" else
                                   f"Copy the serving image from this machine to {where} (exact digest)."),
                      "changes": f"adds the image on {where}",
                      "command": ["./pulsar", "image", "stage", ref, *placement, *pull, "--yes"],
                      "preview": ["./pulsar", "image", "stage", ref, *placement, *pull, "--plan", "--json"]})

    # 4. Whatever is in the way, stopped directly before Start.
    if not ready_only:
        if service and service["state"] not in ("running",):
            where = _list(service["hosts"]) or "its machines"
            words = SERVICE_STATES.get(service["state"], service["state"])
            stops = [{"conf": spec, "name": model, "hosts": service["hosts"], "port": None, "mib": None,
                      "own": True, "words": words}] + stops
        for stop in stops:
            where = _list(stop["hosts"]) or "its machines"
            held = []
            if stop.get("port"):
                held.append(f"port {stop['port']}")
            if stop.get("mib") is not None:
                from model_library.catalog_menu import gib_text
                held.append(f"{_kept(gib_text(stop['mib']))} of memory"
                            + (" on each" if len(stop["hosts"]) > 1 else ""))
            if stop.get("own"):
                # Exited or stopped containers, or a service of this recipe only partly up.
                left = (f"the {stop['words']} of {stop['name']}" if stop["words"].endswith("containers")
                        else f"the containers of {stop['name']}, which is {stop['words']},")
                sentence = (f"Remove {left} on {where}; Start does not replace a service. Model files are "
                            "kept.")
            else:
                sentence = (f"Stop {stop['name']} on {where}"
                            + ("; you are switching from it." if stop.get("requested") else ".")
                            + (f" It holds {_list(held)}." if held else "") + " Its model files are kept.")
            own = next((entry for entry in entries if entry["spec_id"] == stop["conf"]), None)
            single = own is not None and own["geometry"]["nodes"] == 1
            steps.append({"kind": "stop", "authority": True, "projected": False, "node": None,
                          "facts": {"conf": stop["conf"], "requested": bool(stop.get("requested"))},
                          "sentence": sentence,
                          "changes": f"removes the service containers on {where}",
                          "command": ["./pulsar", "stop", spec_ref(stop["conf"], entries)],
                          "preview": None})
            if not stop.get("own"):
                # Starting it again after a failed Start is offered only for a
                # catalog recipe whose node is known when it serves on one.
                again = service_node(inventory, stop["conf"]) if single else None
                modified = any(item.get("conf") == stop["conf"] and item.get("matches_selected_spec") is False
                               for item in inventory.get("services") or [] if isinstance(item, dict))
                # A multi-node service starts again on the nodes it ran on, in role
                # order, named as Start names them; unknown nodes offer no restart.
                ran_on = (service_nodes(inventory, stop["conf"], strict=is_flare(own))
                          if own is not None and not single else [])
                known = single or len(ran_on) == (own or {}).get("geometry", {}).get("nodes")
                if own and placement_blocker(own, names, ran_on, inventory):
                    known = False
                where_again = (["--node", names.selector(again)] if again else
                               placement_args(own, names, ran_on, ",".join(ran_on)) if not single and known else [])
                restart = (["./pulsar", "start", stop["conf"], *where_again]
                           if own is not None and (not modified or is_flare(own))
                           and (again or (not single and known)) else None)
                replay = {}
                if restart:
                    from scripts.serve_recovery import restart_blocker
                    if (restart_blocker(own, repo_root, inventory, target=replay)
                            or (modified and not replay.get("flare_replay"))):
                        restart = None
                plan["stopped"].append({**replay, "conf": stop["conf"], "name": stop["name"], "hosts": stop["hosts"],
                                        "in_catalog": restart is not None, "node": again, "restart": restart,
                                        "restart_shown": shown(restart, entries) if restart else None})

    # 5. Start, and what its dry run said.
    if not ready_only:
        key = key_sentence(plan["api_key"])
        step = {"kind": "start", "authority": False, "projected": True, "node": None, "facts": {},
                "sentence": f"Start the service and wait until it answers. This can take several minutes. {key}",
                "changes": f"starts the service on {_list(hosts)}",
                "command": ["./pulsar", "start", ref, *placement], "preview": None}
        kinds = {item["kind"] for item in steps}
        # A port or memory refusal is answered only by stopping a service that
        # runs on a serving machine. Switch stops the service it leaves wherever
        # it runs, which frees neither the port nor the memory here.
        freeing = any(item["kind"] == "stop" and runs_on(inventory, item["facts"]["conf"], serving)
                      for item in steps)
        checks = (start_result or start_error or {}).get("checks") or []
        if start is None:
            plan["notes"].append("Start's checks were not run yet; Start runs them when its turn comes.")
        elif start_result is not None:
            step["projected"] = bool(steps)
        elif start_error is not None:
            if not records:
                blocked.append(f"Start's checks could not run: {clean(start_error.get('message') or 'unknown')}.")
            for record in records:
                code = record.get("blocker")
                covered = any(kind in kinds for kind in COVERED_BY.get(code, ()))
                if covered and (code not in SERVING_STOP_BLOCKERS or freeing):
                    continue
                message = clean(record.get("message") or code)
                fix = clean(record.get("fix") or "")
                blocked.append(f"{message}." + (f" Next: {fix}" if fix else "") if not message.endswith(".")
                               else message + (f" Next: {fix}" if fix else ""))
        # Checks the dry run left unrun make Start an estimate, which the footer says.
        if any(isinstance(check, dict) and check.get("outcome") == "not_run" for check in checks):
            step["projected"] = True
        # A dry run accepts a memory warning; Start itself refuses on one, and
        # this plan never passes --accept-memory-warn. Only the outcome of a
        # Start refused for nothing else offers it, as a choice of its own.
        if not is_flare(row) and any(isinstance(check, dict) and check.get("id") == "memory" and check.get("outcome") == "info"
               for check in checks):
            plan["warnings"].append("Start's dry run found free memory below the recommended headroom. If it is "
                                    "still low when Start runs, Start refuses and this plan stops there; its "
                                    "outcome then offers to start it with less free memory than recommended.")
        steps.append(step)
    for step in steps:
        step["shown"] = shown(step["command"], entries)

    # Only step sentences keep their no-break spaces, for the screen's wrapping.
    for key in ("blocked", "warnings", "notes"):
        plan[key] = [text.replace(KEEP, " ") for text in plan[key]]
    for index, step in enumerate(steps):
        if step["projected"]:
            plan["projected"].append(index)
    return plan


def _switch_from(plan: dict, conf: str, stops: list[dict], inventory: dict, catalog: list[dict]) -> None:
    """Add the service the operator is switching from to STOPS, last, so it is
    stopped directly before Start wherever it runs; or say why it cannot be."""
    from scripts.inventory_menu import project, project_others
    found = next((stop for stop in stops if stop["conf"] == conf), None)
    if found is not None:
        stops.remove(found)
        stops.append({**found, "requested": True})
        return
    services = {**project(inventory, catalog), **project_others(inventory, catalog)}
    target = services.get(conf)
    if target is None:
        plan["notes"].append("The service you are switching from was not seen just now, so there is nothing to "
                             "stop for it.")
    elif target["stop_reason"]:
        plan["blocked"].append(f"Pulsar cannot stop {clean(target['model_id'])}, which you are switching from: "
                               f"{clean(target['stop_reason']).rstrip('.')}.")
    else:
        stops.append({"conf": conf, "name": clean(target["model_id"]), "hosts": list(target["hosts"]),
                      "port": target["port"], "mib": None, "requested": True})


def _restart(plan: dict, row: dict, entries: list[dict], inventory: dict, service: dict | None,
             beside: list[dict], hosts: list[str], placement: list[str], ref: str) -> dict:
    """Restart: Stop then Start of ROW's own service on the nodes it runs on.

    BESIDE are the other services on those nodes; they ran beside it, so
    the Stop step's own check does not count them as new."""
    from scripts.inventory_menu import project
    spec, model = row["spec_id"], plan["model_id"]
    blocked = plan["blocked"]
    catalog = [{"spec_id": entry["spec_id"], "model_id": entry["model_id"], "nodes": entry["geometry"]["nodes"]}
               for entry in entries]
    observed = project(inventory, catalog).get(spec)
    if service is None or observed is None:
        blocked.append(f"{model} was not seen running just now, so there is nothing to restart; Serve a model… "
                       "starts it.")
        return plan
    if observed["stop_reason"]:
        blocked.append(f"Pulsar cannot stop {model}: {clean(observed['stop_reason']).rstrip('.')}.")
    if observed["modified"] and not plan.get("flare_replay"):
        blocked.append(f"{model} was started from a modified recipe, so Start would not start the same service.")
    # Two machines can have the same hostname. Each role must stay on its original machine.
    current = service_nodes(inventory, spec, strict=is_flare(row))
    if current != plan["serving"] or len(set(current)) != len(current):
        blocked.append(f"{model} runs on {_list(observed['hosts'])}, but Start serves it on {_list(hosts)}, so a "
                       "restart would not use the same machines.")
    if blocked and is_flare(row):
        return plan
    plan["coexisting"] = [item["conf"] for item in beside]
    where = _list(observed["hosts"]) or "its machines"
    start = ["./pulsar", "start", ref, *placement]
    plan["steps"] += [
        {"kind": "stop", "authority": True, "projected": False, "node": None,
         "facts": {"conf": spec, "requested": True},
         "sentence": f"Stop {model} on {where}. Its model files are kept.",
         "changes": f"removes the service containers on {where}",
         "command": ["./pulsar", "stop", spec_ref(spec, entries)], "preview": None},
        {"kind": "start", "authority": False, "projected": True, "node": None, "facts": {},
         "sentence": ("Start it again on the same machines and wait until it answers. This can take several "
                      "minutes. " + key_sentence(plan.get("api_key"))),
         "changes": f"starts the service on {where}", "command": start, "preview": None}]
    plan["stopped"].append({"conf": spec, "name": model, "hosts": list(observed["hosts"]), "in_catalog": True,
                            "node": observed.get("node_id"), "restart": start,
                            "restart_shown": shown(start, entries)})
    if "restart_site" in plan:
        plan["stopped"][-1]["restart_site"] = plan["restart_site"]
    if "flare_replay" in plan:
        plan["stopped"][-1].update(engine="flare", flare_replay=plan["flare_replay"],
                                   launch_settings=plan["launch_settings"])
    for step in plan["steps"]:
        step["shown"] = shown(step["command"], entries)
    plan["projected"] = [1]
    return plan


def service_nodes(inventory: dict, conf: str, *, strict: bool = False) -> list[str]:
    """The node_ids a service's ranks ran on, in role order; [] when a rank's
    node is not identified."""
    for service in inventory.get("services") or []:
        if isinstance(service, dict) and service.get("conf") == conf:
            raw = service.get("ranks") or []
            if strict:
                # Inventory records rank labels as strings. Sorting alone hides gaps and duplicates.
                if (not isinstance(raw, list) or any(not isinstance(item, dict) for item in raw)
                        or {str(item.get("rank")) for item in raw} != {str(i) for i in range(len(raw))}):
                    return []
            ranks = sorted((rank for rank in raw if isinstance(rank, dict)),
                           key=lambda rank: int(rank.get("rank")) if str(rank.get("rank")).isdigit() else -1)
            ids = [((inventory.get("nodes") or {}).get(rank.get("node")) or {}).get("node_id") for rank in ranks]
            return ids if ids and all(isinstance(item, str) and item for item in ids) else []
    return []


def service_node(inventory: dict, conf: str) -> str | None:
    """The node_id a one-node service ran on, for starting it again after a failed Start."""
    for service in inventory.get("services") or []:
        if isinstance(service, dict) and service.get("conf") == conf:
            ranks = [rank for rank in service.get("ranks") or [] if isinstance(rank, dict)]
            if len(ranks) == 1:
                node = (inventory.get("nodes") or {}).get(ranks[0].get("node")) or {}
                return node.get("node_id")
    return None


# ---------------------------------------------------------------------------
# The plan screen
# ---------------------------------------------------------------------------

def save_plan(services: list[list[str]], *, remove_missing: bool, brief: bool, width: int) -> str:
    """Describe the immediate stops and the separate questions that follow."""
    output = io.StringIO()
    out = TerminalWriter(width=width, stream=output)
    if not brief:
        out.emit("Stop, save the change, then continue", role="heading")
        out.blank()
        out.emit("Pulsar will:")
    steps = [f"Stop {name} on {hosts}. Its model files are kept." for name, hosts in services]
    change = "without the missing machines" if remove_missing else "as it is now"
    steps.append(f"Ask before saving the cluster {change}.")
    steps.append("For multiple machines, show the SSH fingerprints and ask before recording them.")
    for index, sentence in enumerate(steps, 1):
        number = "" if brief else f"  {index}. "
        out.emit(sentence, number, " " * len(number))
    if brief:
        out.emit("Stopped services stay down until you start a model.")
    else:
        out.emit("Then choose the model to serve. Its plan copies the files again where needed, "
                 "taking over copies that still verify, and starts it. Nothing serves from step 1 until that Start.")
    return output.getvalue()


def review_membership(names: NodeNames, repo: Path) -> dict:
    """Describe the saved cluster behind the machine names and default role order."""
    topology = _saved_topology(repo) or {}
    nodes = topology.get("nodes")
    identifier = topology.get("topology_id")
    if (not isinstance(identifier, str) or not re.fullmatch("[0-9a-f]{64}", identifier)
            or not isinstance(nodes, list) or not names.order or len(set(names.order)) != len(names.order)
            or len(nodes) != len(names.order) or not names.hostnames
            or any(not isinstance(node, dict) or node.get("rank") != rank
                   or node.get("node_id") != names.order[rank] or not node.get("hostname")
                   or node["hostname"] != names.hostnames.get(names.order[rank]) for rank, node in enumerate(nodes))):
        raise ValueError("the saved cluster or its machine order could not be checked")
    return {"id": identifier, "members": [[node["node_id"], node["hostname"]] for node in nodes]}


def diagnosis_target(row: dict, names: NodeNames, repo: Path, node: str | None) -> str:
    """Bind a diagnostic result to the selected recipe and ordered machines."""
    import hashlib
    from scripts.container_runtime import service_identifier

    membership = review_membership(names, repo)
    serving = serving_nodes(row, names.order, node)
    if node and (node.split(",") != serving or len(set(serving)) != row["geometry"]["nodes"]
                 or not set(serving) <= set(names.order)):
        raise ValueError("the machines selected for diagnosis are no longer available")
    if not node and (row["geometry"]["nodes"] == 1 or asks_for_a_pair(row, names)):
        raise ValueError("select the serving machines again")
    identity = [row["spec_id"], membership, serving]
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    hosts = [names(item) for item in serving]
    if len(set(hosts)) != len(hosts):
        hosts = [f"{names(item)} ({item})" for item in serving]
    label = " → ".join(hosts) if hosts else f"needs {row['geometry']['nodes']}, only {len(names.order)} saved"
    service = service_identifier(row["spec_id"], membership["id"], serving) if serving else "unavailable"
    return f"{membership['id']}\n{digest}\n{service}\n{label}"


def checked_membership(plan: dict, names: NodeNames, repo: Path) -> str:
    """A default placement must still mean the same ordered machines as at review."""
    current = review_membership(names, repo)
    serving = plan["serving"]
    if plan.get("engine") == "flare":
        from scripts.flare_plan import checked_placement
        checked_placement(names.topology, serving, current["id"])
    if (not plan.get("review") or current != plan.get("membership") or not serving
            or len(set(serving)) != len(serving) or not set(serving) <= set(names.order)
            or [names(item) for item in serving] != plan["hosts"]):
        raise ValueError("the saved cluster or serving machines changed. Review a new plan")
    return current["id"]


def storage_review(plan: dict, step: dict, document: dict) -> str:
    """Check the exact files, ordered actions and source before passing a review to storage."""
    from model_library.menu_review import fingerprint
    from model_library.source import validate_source
    from model_library.state import validate_home
    kind = step["kind"]
    expected = plan["file_sets"]
    spec = plan["spec_id"]
    if kind == "prepare":
        parts = document.get("snapshots") if document.get("kind") == "pulsar-preparation-set-plan" else [document]
        if (document.get("spec_id") != spec or document.get("eligible") is not True
                or len(parts) != len(expected)
                or {part.get("snapshot") or "target" for part in parts} != set(expected)):
            raise ValueError("the preparation no longer covers the selected recipe")
        for part in parts:
            selected = expected[part.get("snapshot") or "target"]
            actions = part["actions"]
            if (part.get("kind") != "pulsar-preparation-plan" or part.get("eligible") is not True
                    or part.get("spec_id") != spec or part.get("snapshot_manifest_id") != selected["manifest"]
                    or part.get("topology_id") != plan["membership"]["id"]
                    or [a["node_id"] for a in actions] != plan["serving"]
                    or any(type(a.get("rank")) is not int or a["rank"] != rank
                           or a.get("action") not in ("copy", "reuse", "bind", "rebind", "home-view")
                           for rank, a in enumerate(actions))):
                raise ValueError("the files or serving machines changed")
            # After a download, the plan can only project original files and ordinary copies.
            # Taking over or sharing an existing copy needs an explicit new review.
            if step["projected"] and any(a["action"] in ("bind", "rebind") for a in actions):
                raise ValueError("the existing copies need another review")
    else:
        selected = expected[step.get("snapshot") or "target"]
        node = step["facts"]["node"]
        if kind == "restore":
            if (document.get("kind") != "pulsar-restore-plan" or document.get("selected_node") != node
                    or document.get("eligible") is False or not document.get("archive_root")
                    or document.get("snapshot_manifest_id") != selected["manifest"]):
                raise ValueError("the archive or destination changed")
        elif document.get("kind") != "pulsar-acquisition-plan":
            raise ValueError("missing file plan")
        elif kind == "register":
            home = validate_home(document["home"])
            if (document.get("action") != "reuse" or home["node_id"] != node
                    or home["snapshot_manifest_id"] != selected["manifest"]
                    or document["manifest"]["manifest_id"] != selected["manifest"]):
                raise ValueError("the discovered files changed")
        elif kind == "download":
            source = validate_source(document["source"])
            if (document.get("action") != "download" or document.get("selected_node") != node
                    or document.get("snapshot_revision") != selected["revision"]
                    or document.get("model_id") != selected["model"]
                    or source["snapshot_revision"] != selected["revision"] or source["model_id"] != selected["model"]):
                raise ValueError("the download source or destination changed")
        else:
            raise ValueError("unrecognized file operation")
    return fingerprint("acquire" if kind == "download" else kind, spec, document)


def review_files(plan: dict, row: dict, previews: dict) -> None:
    """Retain exact identities for projected steps and the full scope of concrete proposals."""
    from model_library.state import checked_id
    steps = [step for step in plan["steps"] if step["kind"] in FILE_STEPS + ("prepare",)]
    if plan["blocked"]:
        return
    # A preparation with only an image step may still have files to inspect.
    if not steps and not (any(step["kind"] == "image" for step in plan["steps"])
                          and all(item.get("snapshot_manifest_id") for item in members(row).values())):
        return
    try:
        plan["file_sets"] = {name or "target": {"manifest": checked_id(item["snapshot_manifest_id"]),
                                               "model": item["model_id"], "revision": item["model_commit"]}
                             for name, item in members(row).items()}
        for step in steps:
            if step["kind"] in FILE_STEPS:
                selected = plan["file_sets"][step.get("snapshot") or "target"]
                step["sentence"] += f" {clean(selected['model'])} at {clean(selected['revision'])}."
            if step["kind"] == "prepare" and step["projected"]:
                step["sentence"] += " Sharing or taking over an existing copy needs another review."
                continue
            if step["kind"] not in ("prepare", "restore"):
                continue
            key = "prepare" if step["kind"] == "prepare" else f"restore:{step['snapshot']}"
            document, _ = envelope_result(previews[key])
            step["storage_review"] = storage_review(plan, step, document)
            if step["kind"] == "restore":
                step["sentence"] += f" Archive location {clean(document['archive_root'])}."
    except (AttributeError, KeyError, TypeError, ValueError):
        plan["blocked"].append("The required files, source or serving machines could not be verified. "
                               "Check model files again.")


def placement_error(inventory: dict, serving: list[str], names: NodeNames, topology_id: str | None) -> str | None:
    """Require one observation of each selected machine at its saved position."""
    if not topology_id or inventory.get("topology_id") != topology_id:
        return "the inventory does not identify the saved cluster"
    nodes = inventory.get("nodes")
    if not isinstance(nodes, dict) or any(not isinstance(item, dict) for item in nodes.values()):
        return "the inventory has no usable machine list"
    for node in serving:
        if node not in names.order:
            return "the selected machine is no longer in the saved cluster"
        index = names.order.index(node)
        matches = [item for item in nodes.values()
                   if item.get("node_id") == node or item.get("topology_index") == index]
        if (len(matches) != 1 or matches[0].get("node_id") != node
                or type(matches[0].get("topology_index")) is not int or matches[0]["topology_index"] != index
                or matches[0].get("confirmed") is not True or matches[0].get("probe_status") != "ok"):
            return f"the inventory did not confirm {names(node)} at its saved position"
    return None


def review_image(plan: dict, row: dict, preview: Any, names: NodeNames, repo: Path) -> None:
    """Bind a Home stage to the image, ordered node IDs and source shown at review."""
    from scripts.image_review import checked_preview, fingerprint, question
    if plan["blocked"] or plan.get("restart") or plan.get("already") or not plan["serving"] or not plan.get("membership"):
        return
    try:
        # Flare previews a registry pull. Any transfer has its own review outside Serve.
        default_mode = "pull-exact-digest" if is_flare(row) else "stream-from-controller"
        proposal = checked_preview(row, preview, range(len(names.order)), default_mode, repo)
        step = next((item for item in plan["steps"] if item["kind"] == "image"), None)
        if is_flare(row) and (step or proposal.get("target_ranks") != [] or proposal.get("state") != "ok"
                              or proposal.get("topology_id") != plan["membership"]["id"]
                              or proposal.get("preview") is not True
                              or proposal.get("selected_spec_id") != plan["spec_id"]
                              or proposal.get("effective_spec_id") != plan["spec_id"]):
            raise ValueError("Flare needs a current preview with no image transfers")
        mode = "pull-exact-digest" if step and step["facts"]["mode"] == "pull" else default_mode
        stamp = fingerprint(proposal, plan["spec_id"], proposal["image"], mode, plan["membership"]["id"],
                            names.order, plan["serving"])
        if step:
            step["facts"].update(review=stamp, reference=proposal["image"],
                                 question=question(proposal, mode, [names(item) for item in names.order]))
            step["sentence"] += f" Image {proposal['image']}."
    except (ValueError, KeyError, TypeError, OSError):
        plan["blocked"].append("The serving image, source or selected machines could not be verified. "
                               "Check the serving image again.")


def prepare_only(plan: dict) -> dict:
    """Take only the reviewed preparation steps. A different plan needs a new decision."""
    if not plan.get("review") or not any(action == "ready" for action, _ in choices(plan)):
        raise ValueError("no reviewed preparation steps")
    steps = []
    for step in plan["steps"]:
        if step["kind"] in ("stop", "start"):
            break
        if step["kind"] not in ("register", "restore", "download", "prepare", "image"):
            raise ValueError("unrecognized preparation step")
        steps.append(step)
    if not steps:
        raise ValueError("no reviewed preparation steps")
    plan = {key: value for key, value in plan.items() if key not in
            ("settings_file", "launch_settings", "launch_controls", "launch_defaults", "pending_checks", "restart_site", "flare_replay")}
    return {**plan, "ready_only": True, "stopped": [], "steps": steps,
            "projected": [index for index in plan["projected"] if index < len(steps)]}


def prepared_files(plan: dict, document: dict) -> list[str]:
    """Inspect just the reviewed files. Reject a partial or ambiguous match before rendering."""
    if not plan.get("ready_only") or not plan.get("file_sets"):
        raise ValueError("No file sets were recorded for this preparation.")
    manifests = []
    for item in plan["file_sets"].values():
        manifest = item["manifest"]
        found = [row for row in document["snapshots"] if row["snapshot_manifest_id"] == manifest]
        if (len(found) != 1 or found[0].get("model_id") != item["model"]
                or found[0].get("model_commit") != item["revision"]):
            raise ValueError("The scan could not confirm the prepared files. Check the file inventory.")
        if manifest not in manifests:
            manifests.append(manifest)
    return manifests


def prepared_report(plan: dict, path: Path, width: int) -> str:
    """Keep the report off the terminal until every selected file set can be shown."""
    from model_library.file_inventory import read_inventory, render as render_files

    output = io.StringIO()
    writer = TerminalWriter(width=width, stream=output)
    try:
        document = read_inventory(path)
        for manifest in prepared_files(plan, document):
            render_files(document, snapshot=manifest, writer=writer, management=True)
    except (AttributeError, IndexError, KeyError, OSError, TypeError, ValueError) as exc:
        raise ValueError("The scan could not confirm the prepared files. Check the file inventory.") from exc
    return output.getvalue()


def review_identity(row: dict, entries: list[dict], names: NodeNames) -> list[str]:
    """Identify the recipe and the original files behind a Home plan."""
    spec = row["spec_id"]
    prefix = human_reference(spec, (entry["spec_id"] for entry in entries))
    lines = [f"Selected spec  {prefix}", f"Recipe  {recipe_text(row['geometry'], unit='machine')}"]
    requirements = row.get("serving_requirements", {})
    if requirements.get("engine") == "flare":
        lines.append("Recipe defaults  " + flare_summary(requirements))
        lines.append("Speculative decoding is locked.")
    for role, member in members(row).items():
        home = (member.get("home") or {}).get("node_id")
        location = names(home) if home else "no recorded location"
        suffix = f" ({clean(role)})" if role else ""
        lines.append(f"Original files{suffix}  {location}")
    return lines


def review_flare_settings(plan, selected, entry, reported, settings_file):
    """Bind the site even when Start uses only the selected recipe and site settings."""
    from scripts.launch_review import site_digest
    if reported.get("preview_only", False) is not False:
        raise ValueError("Start returned a preview only. Check the Stack installation and review the plan again.")
    if "api_port" in reported and type(reported["api_port"]) is not int:
        raise ValueError("Start did not confirm the API port. Review the launch again.")
    if not settings_file and ("launch_settings" in reported or "settings_id" in reported
                              or reported.get("lifecycle_action", "dry-run") != "dry-run"
                              or reported.get("api_port", entry["port"]) != entry["port"]
                              or reported.get("selected_spec_id", plan["spec_id"]) != plan["spec_id"]
                              or reported.get("spec_id", plan["spec_id"]) != plan["spec_id"]):
        raise ValueError("The Flare preview used different settings. Review the plan again.")
    plan["restart_site"] = site_digest(selected, entry)


def review_settings(plan, row, repo, settings_file, preview, topology_id, *, from_home):
    """Offer edits only for the current catalog selection. Bind them to Start's preview."""
    requirements = row.get("serving_requirements", {})
    flare = is_flare(row)
    if plan.get("ready_only") or plan.get("restart") or plan.get("already"):
        if settings_file:
            raise ValueError("launch settings apply only to a fresh Serve or Switch")
        return
    if not requirements.get("mutable_controls"):
        if flare:
            plan["preview_only"] = True
            plan["blocked"].append("The catalog does not confirm Flare launch settings. Refresh the catalog.")
            return
        if settings_file:
            raise ValueError("this recipe does not allow launch settings")
        return
    from release_spec import serving, launch_settings, speculative_modes
    from scripts import launch_review, release_consumer

    def check_port():
        if plan.get("port_conflicts"):
            raise ValueError("A port is busy. Choose a free port or check the service before a separate Stop.")

    try:
        selected = release_consumer.load_release(repo, plan["spec_id"])
        entry = launch_review.site_entry(selected, repo)
        pairs = {} if flare else speculative_modes.reviews_for(selected)
        plan["launch_controls"] = launch_settings.controls(selected, pairs=pairs)
        plan["launch_defaults"] = launch_review.defaults(selected, entry, pairs=pairs)
        if pairs:
            plan["has_mode_reviews"] = True
        launch, error = envelope_result(preview)
        reported = launch or error or {}
        if flare:
            review_flare_settings(plan, selected, entry, reported, settings_file)
        if (flare or settings_file) and not from_home and any(step["kind"] == "stop" for step in plan["steps"]):
            raise ValueError("Use Serve from Home to review the service stop with these settings.")
        if not settings_file:
            if flare:
                check_port()
            return
        path = str(Path(settings_file).absolute())
        if any(char in path for char in "\n\t\r"):
            raise ValueError("invalid settings file name")
        # Only Start can resolve a shell expression in .env. Keep its requirement,
        # never a credential. A change forces another preview before Start or Stop.
        confirmed = reported.get("launch_settings")
        auth = confirmed.get("api_auth") if isinstance(confirmed, dict) else None
        if type(auth) is not bool or (flare and not auth):
            raise ValueError("Start could not confirm API access. Review the launch again.")
        master = (requirements["constraints"]["rendezvous_port"] if flare
                  else int(os.environ.get("MASTER_PORT") or "29500"))
        expected = launch_review.review(selected, serving.load_json(path), entry, topology_id, plan["serving"],
                                        master, api_auth=auth)
        if (reported.get("launch_settings") != expected or reported.get("settings_id") != expected["settings_id"]
                or (flare and "api_port" in reported and reported["api_port"] != expected["resolved"]["api_port"])
                or (launch is not None and (launch.get("selected_spec_id") != plan["spec_id"]
                    or launch.get("spec_id") != expected["effective_spec_id"]
                    or launch.get("lifecycle_action") != "dry-run"))):
            raise ValueError("Start did not confirm these settings. Review the launch again.")
        plan.update(launch_settings=expected, settings_file=path)
        pending = reported.get("pending_checks", [])
        if pending:
            from scripts.start_checks import CHECK_IDS
            if not isinstance(pending, list) or any(name not in CHECK_IDS for name in pending):
                raise ValueError("Start did not confirm the pending checks.")
            plan["pending_checks"] = pending
        check_port()
        for index, step in enumerate(plan["steps"]):
            if step["kind"] == "start":
                if pending and index not in plan.setdefault("projected", []):
                    plan["projected"].append(index)
                    step["projected"] = True
                step["command"].extend(["--settings-file", path, "--settings-id", expected["settings_id"]])
                step["shown"] = shlex.join(step["command"])
    except (OSError, ValueError) as exc:
        if flare:
            plan["preview_only"] = True
        plan["blocked"].append(clean(str(exc)))


def grant_summary(out: TerminalWriter, grants: list[dict], *, brief: bool) -> None:
    out.emit(f"Let Flare user {FLARE_ACCESS['uid']} read files ({FLARE_ACCESS['files']}) "
             f"and list and enter directories ({FLARE_ACCESS['directories']}), including each snapshot root.")
    for grant in grants:
        label = "Serving home" if grant["is_home_view"] else "Prepared copy"
        out.emit(f"{label} on {grant['host']}")
        if not brief:
            out.emit(grant["path"], "  ", "  ", role="literal")
    out.emit("No write access. Completed grants stay in place if a later step fails.")


def review_heading(out: TerminalWriter, plan: dict, *, brief=False) -> None:
    out.emit(plan["title"], role="heading")
    grants = [grant for step in plan.get("steps", ()) for grant in step.get("facts", {}).get("flare_grants", [])]
    if grants:
        grant_summary(out, grants, brief=brief)
    elif plan.get("access"):
        out.emit(plan["access"])
    for line in plan.get("review", ()):
        out.emit(line)
    if plan.get("launch_settings"):
        from scripts.launch_review import lines
        for line in lines(plan["launch_settings"], brief=brief):
            out.emit(line)
        if plan.get("pending_checks"):
            out.emit("Pending checks  " + ", ".join(plan["pending_checks"]))
    elif plan.get("launch_controls") and not plan.get("ready_only"):
        if plan.get("engine") == "flare" and not plan.get("preview_only"):
            from scripts.settings_menu import display
            defaults = plan["launch_defaults"]
            out.emit(f"API port {defaults['api_port']} · Shared cache {display('kv_cache', defaults['kv_cache'])}")
        if not brief:
            out.emit("Change plan to edit launch settings.")
        if not brief and plan.get("engine") != "flare":
            if "speculative_decoding" in plan["launch_controls"]:
                out.emit("Speculative decoding is on. You can turn it off in Advanced settings.")
            else:
                out.emit("Speculative decoding is locked. No paired review matches these settings.")
    if plan.get("modified_service"):
        out.emit("The observed service used a modified recipe.", role="warn")


def decision(plan: dict, *, width: int | None = None) -> str:
    """Keep each effect, the ordered placement and the failure consequences at the choice."""
    if not plan["blocked"] and (plan.get("already") or not plan["steps"]):
        return render(plan, width=width)
    output = io.StringIO()
    out = TerminalWriter(width=width, stream=output)
    review_heading(out, plan, brief=True)
    if plan["blocked"]:
        for reason in plan["blocked"]:
            out.emit(reason, "Blocked: ", "  ", prefix_role="fail")
        return output.getvalue().replace(KEEP, " ")
    for index, step in enumerate(plan["steps"], 1):
        number = f"{index}. "
        sentence = step["sentence"]
        if step["kind"] == "start":
            sentence = f"Start the service. {key_sentence(plan.get('api_key'))}"
        out.emit(sentence, number, " " * len(number))
    if plan["stopped"]:
        out.emit("If Start fails, stopped services stay down. Model files are kept.")
    else:
        out.emit("No model files are deleted. Completed steps stay done.")
    estimates = [str(index + 1) for index in plan["projected"]]
    if estimates:
        if len(estimates) == 1:
            out.emit(f"Step {estimates[0]} is an estimate. Pulsar checks it again.")
        else:
            out.emit(f"Steps {_list(estimates)} are estimates. Pulsar checks each one again.")
    for note in plan["warnings"]:
        out.emit(note, "Warning: ", "  ", prefix_role="warn")
    for note in plan["notes"]:
        out.emit(note)
    return output.getvalue().replace(KEEP, " ")


def render(plan: dict, *, width: int | None = None) -> str:
    output = io.StringIO()
    out = TerminalWriter(width=width, stream=output)
    review_heading(out, plan)
    out.blank()
    if plan.get("preview_only"):
        for reason in plan["blocked"]:
            out.emit(reason, "Blocked: ", "  ", prefix_role="fail")
        return output.getvalue().replace(KEEP, " ")
    if plan.get("already"):
        # "Nothing to do" only when it runs on the machines chosen.
        out.emit(plan["already"] + ("" if plan.get("elsewhere") else " Nothing to do."))
        return output.getvalue()
    steps = plan["steps"]
    if not steps:
        out.emit("No steps are available." if plan["blocked"] else
                 "Nothing to do: the files are ready on every serving machine.")
    else:
        out.emit("Planned steps:" if plan["blocked"] else "Pulsar will:")
        for index, step in enumerate(steps, 1):
            mark = f"  {index}. "
            out.emit(step["sentence"], mark, " " * len(mark))
    out.blank()
    for line in footer(plan):
        out.emit(line)
    for note in plan["warnings"]:
        out.emit(note, "Warning: ", "  ", prefix_role="warn")
    for note in plan["notes"]:
        out.emit(note)
    if plan["blocked"]:
        out.blank()
        for reason in plan["blocked"]:
            out.emit(reason, "Blocked: ", "  ", prefix_role="fail")
    return output.getvalue().replace(KEEP, " ")


def footer(plan: dict) -> list[str]:
    """What the plan leaves untouched, and what a failure leaves."""
    steps = plan["steps"]
    lines = ["Model files are kept." if plan.get("review") else "Nothing is deleted."]
    serving = {item["conf"] for item in plan.get("stopped") or []}
    stops = [index for index, step in enumerate(steps, 1)
             if step["kind"] == "stop" and (step.get("facts") or {}).get("conf") in serving]
    start = next((index for index, step in enumerate(steps, 1) if step["kind"] == "start"), None)
    others = [item["name"] for item in plan.get("stopped") or []]
    if plan.get("review") and any(step["kind"] == "stop" for step in steps):
        lines.append("Review the listed stops separately. Stopped services stay down if startup fails.")
    elif stops and others:
        lines[0] += (f" {_list(others)} keeps serving until step {stops[0]}."
                     + (f" If step {start} fails, nothing is serving; Pulsar says so and offers to start "
                        f"{'it' if len(others) == 1 else 'them'} again." if start else ""))
    elif steps:
        if plan.get("review"):
            lines.append("No running services will stop. Completed steps stay done if a later step fails.")
        else:
            lines[0] += " If a step fails, the steps before it stay done and the plan stops there."
    projected = [index + 1 for index in plan.get("projected") or []]
    if projected:
        lines.append(f"{'Step' if len(projected) == 1 else 'Steps'} {_list([str(n) for n in projected])} "
                     f"{'is an estimate' if len(projected) == 1 else 'are estimates'} until {'it runs' if len(projected) == 1 else 'they run'}: "
                     "each step checks first, and Pulsar stops and asks again if one is blocked or would do more "
                     "than it says.")
    return lines


def choices(plan: dict) -> list[tuple[str, str]]:
    """Keep Cancel first and offer execution only for runnable plans."""
    found = [("cancel", "Cancel")]
    home = bool(plan.get("review"))
    browse = [("details", "Recipe details…" if home else "Details")]
    if (home and plan.get("membership") and plan.get("serving") and not plan.get("ready_only")
            and not plan.get("launch_settings") and not plan.get("preview_only")):
        browse.append(("diagnose", "Diagnose startup problems…"))
    if plan.get("already"):
        return found + browse
    runnable = plan["steps"] and not plan["blocked"] and not plan.get("preview_only")
    if runnable and not plan.get("ready_only"):
        if plan.get("restart"):
            label = "Restart service"
        else:
            label = "Switch model" if plan.get("stopped") else "Start model"
        found.append(("go", label if home else "Go ahead"))
    if plan.get("restart"):
        return found + browse
    if runnable and any(step["kind"] not in ("stop", "start") for step in plan["steps"]):
        label = "Go ahead" if plan.get("ready_only") else "Get it ready, but do not start"
        found.append(("ready", "Prepare without starting" if home else label))
    # If the chosen copy source disappeared, Home can still offer a new pull review.
    image = next((step.get("facts") for step in plan["steps"] if step["kind"] == "image"), None) or {}
    change_image = image.get("copy_possible") or (home and image.get("mode") == "copy")
    if (plan.get("launch_controls") or len(plan.get("serving") or []) == 1 or (home and plan.get("pair_choice")) or change_image
            or any(step["kind"] in ("restore", "download") for step in plan["steps"])):
        found.append(("change", "Change plan…" if home else "Change…"))
    return found + browse


# ---------------------------------------------------------------------------
# Running a step
# ---------------------------------------------------------------------------

def _restore_blockers(document: dict, names: NodeNames) -> str:
    """What a restore plan that is not eligible says is in the way, each node
    by its hostname, as Prepare's blockers are named."""
    from model_library.render import blocker_message
    found = [clean(blocker_message(str(item), names)).rstrip(".") for item in document.get("blockers") or [] if item]
    return "; ".join(found) or "its preview says it cannot run"


def stop_request(plan: dict) -> list[str]:
    """Collect the adjacent steps just before Start for one locked operation."""
    from model_library.state import checked_id
    steps = plan["steps"]
    indexes = [i for i, step in enumerate(steps) if step["kind"] == "stop"]
    if (plan.get("ready_only") or plan.get("blocked") or not indexes or steps[-1]["kind"] != "start"
            or indexes != list(range(indexes[0], len(steps) - 1))):
        raise ValueError("the serving plan does not have a single group of stops immediately before Start")
    facts = [steps[i]["facts"] for i in indexes]
    specs = [checked_id(row["conf"]) for row in facts]
    if len(specs) != len(set(specs)):
        raise ValueError("the plan names one service more than once")
    if plan.get("restart"):
        if specs != [plan["spec_id"]]:
            raise ValueError("Restart can only stop the service being restarted")
        return ["restart", *specs]
    return ["switch" if any(row.get("requested") for row in facts) else "blocker", *specs]


def check_step(plan: dict, index: int, preview: Any, rc: int = 0, *, names: NodeNames | None = None,
               entries: list[dict] = (), repo: Path = ROOT) -> tuple[str, str]:
    """Whether a step's own preview, run when its turn came, still does what the
    approved plan said: ("same" | "skip" | "differs" | "blocked", reason)."""
    names = names or NodeNames()
    step = plan["steps"][index]
    kind, facts = step["kind"], step.get("facts") or {}
    document, error = envelope_result(preview)
    if kind == "stop":
        if document is None:
            return "blocked", "the service inventory could not be read, so what runs now is unknown"
        row = {"spec_id": plan["spec_id"], "geometry": {"nodes": len(plan["serving"])}}
        catalog = [{"spec_id": entry["spec_id"], "model_id": entry["model_id"], "nodes": entry["geometry"]["nodes"]}
                   for entry in entries]
        approved = {item["facts"]["conf"] for item in plan["steps"] if item["kind"] == "stop"}
        try:
            stops, _ = services_in_the_way(document, row, plan["serving"], catalog)
        except (ValueError, KeyError, TypeError, AttributeError):
            return "blocked", "the service inventory could not be read, so what runs now is unknown"
        found = {stop["conf"] for stop in stops}
        # A service the operator chose to stop is found wherever it runs.
        present = {item.get("conf") for item in document.get("services") or [] if isinstance(item, dict)}
        found |= {item["facts"]["conf"] for item in plan["steps"]
                  if item["kind"] == "stop" and (item.get("facts") or {}).get("requested")} & present
        if facts["conf"] == plan["spec_id"]:
            mine = any(service.get("conf") == plan["spec_id"] for service in document.get("services") or [])
            found.discard(plan["spec_id"])
            if mine:
                found.add(plan["spec_id"])
        extra = sorted(found - approved - set(plan.get("coexisting") or []))
        if extra:
            other = next((stop["name"] for stop in stops if stop["conf"] == extra[0]), extra[0][:12])
            return "differs", f"{other} now runs on a serving machine too, and the plan did not say to stop it"
        if facts["conf"] not in found:
            return "skip", "it no longer runs"
        return "same", ""
    if rc != 0 or document is None:
        message = clean((error or {}).get("message") or (f"its preview exited {rc}" if rc else "its preview "
                                                                                                "was unreadable"))
        return "blocked", message
    if kind in ("register", "download"):
        if document.get("kind") != "pulsar-acquisition-plan":
            return "blocked", "Download's preview did not return its plan"
        reuse = document.get("action") == "reuse"
        node = (document.get("home") or {}).get("node_id") if reuse else document.get("selected_node")
        if kind == "register" and not reuse:
            return "differs", (f"the files found on {names(facts['node'])} do not match the recipe; Download would "
                               "fetch them from Hugging Face instead")
        if kind == "download" and reuse:
            return "differs", f"verified files are already on {names(node)}; nothing needs downloading"
        if node != facts["node"]:
            return "differs", f"the files would go to {names(node)}, not {names(facts['node'])}"
        return "same", ""
    if kind == "restore":
        if document.get("kind") != "pulsar-restore-plan":
            return "blocked", "Restore's preview did not return its plan"
        if document.get("eligible") is False:
            return "blocked", _restore_blockers(document, names)
        if document.get("selected_node") != facts["node"]:
            return "differs", f"the files would go to {names(document.get('selected_node'))}"
        return "same", ""
    if kind == "prepare":
        proposed = any(item.get("flare_access") == "grant" for item in _plan_actions(document))
        if proposed and not facts.get("flare_grants"):
            return "blocked", "Flare needs read access. Review a new preparation plan to approve the exact copies"
        if facts.get("flare_grants") or GRANT_OPTION in step["command"]:
            from model_library.menu_review import fingerprint
            if (not proposed or not step.get("authority") or not facts.get("flare_grants")
                    or GRANT_OPTION not in step["command"] or document.get("eligible") is not True
                    or fingerprint("prepare", plan["spec_id"], document) != step.get("storage_review")):
                return "differs", "the Flare permissions or copies changed. Review a new preparation plan"
        if plan_blocked(document):
            lines = plan_summary("prepare", {"model_id": plan["model_id"]}, document, names=names)
            return "blocked", " ".join(line.removeprefix("Blocked: ") for line in lines)
        copied = {str(action["node_id"]) for action in _plan_actions(document) if action.get("action") == "copy"}
        extra = sorted(copied - set(facts.get("copy_to") or []))
        if extra:
            return "differs", f"it would also copy the files to {_list([names(item) for item in extra])}"
        return "same", ""
    if kind == "image":
        if plan.get("review"):
            from scripts.image_review import checked_preview, fingerprint
            row = {"spec_id": plan["spec_id"], "image": {"digest": facts.get("reference")},
                   "geometry": {"nodes": len(plan["serving"])}}
            mode = "pull-exact-digest" if facts["mode"] == "pull" else "stream-from-controller"
            try:
                proposal = checked_preview(row, preview, range(len(names.order)), mode, repo)
                current = fingerprint(proposal, plan["spec_id"], facts["reference"], mode, _topology_id(repo),
                                      names.order, plan["serving"])
            except (ValueError, KeyError, TypeError, OSError):
                return "blocked", "the image, source or selected machines could not be verified"
            if current != facts.get("review"):
                return "differs", "the image staging plan changed. Check the serving image again"
            return "same", ""
        lacking = image_lacking(document)
        if lacking is None:
            return "blocked", "the image preview did not return its plan"
        if not lacking:
            return "skip", "the image is already on every serving machine"
        mode = "pull" if document.get("mode") == "pull-exact-digest" else "copy"
        if mode != facts["mode"] or set(lacking) - set(facts["nodes"]):
            return "differs", "the image would be staged on other machines or another way than the plan said"
        return "same", ""
    return "same", ""


def memory_warning(records: list[dict]) -> str | None:
    """What a Start refused for nothing but a memory warning said, or None.

    The same test the catalog menu uses before it offers the retry
    (`memory_warning_only`); "" when the record names no detail."""
    from model_library.catalog_menu import memory_warning_only
    if not memory_warning_only(records):
        return None
    details = [clean(record.get("detail") or "") for record in records]
    return "; ".join(dict.fromkeys(detail for detail in details if detail))


def outcome(plan: dict, *, done: int, failed: int | None = None, rc: int = 0, ran: list[str] = (),
            stopped_ran: bool = False, halted: str | None = None, memory: str | None = None,
            stop_result: str | None = None, recovery: dict | None = None,
            width: int | None = None) -> tuple[str, list[tuple[str, str]]]:
    """What happened: the steps done, a failed step and what it leaves, then the
    commands that ran under Same as. HALTED is why step FAILED did not run:
    its own preview found it blocked, or doing what the plan did not say.
    MEMORY is what a Start refused for nothing but a memory warning said
    (memory_warning); only then is starting it anyway offered, as its own
    choice. Returns (text, choices)."""
    output = io.StringIO()
    out = TerminalWriter(width=width, stream=output)
    steps = plan["steps"]
    choices_: list[tuple[str, str]] = []
    interrupted = rc in (3, 130) or 128 < rc < 160
    guided = bool(plan.get("review"))
    eligible = (recovery or {}).get("eligible", [])
    if stop_result:
        if stop_result == "declined":
            out.emit("Stop cancelled. No service was stopped. Start did not run.")
        elif stop_result == "review":
            out.emit("Check the services and machines again. Stop and Start did not run.")
            choices_.append(("again", "Plan again from the state as it is now"))
        else:
            out.emit("Stop did not finish. Check Running services before retrying. Start did not run.", role="fail")
        if done:
            out.emit(f"Done before Stop: {_count(done, 'step')}.")
    elif halted is not None and failed is not None:
        stopped = plan.get("stopped") or []
        out.emit(f"Step {failed + 1} did not run: {halted}. Pulsar stopped before it, so it can ask again.",
                 "✗ ", "  ", prefix_role="fail")
        out.emit(f"Done: {_count(done, 'step')} before it." if done else "Nothing was changed.")
        if stopped and not stopped_ran:
            if plan.get("review"):
                out.emit("This plan did not stop any service.")
            else:
                out.emit(f"Still serving: {_list([item['name'] for item in stopped])}.")
        elif stopped_ran:
            if guided:
                out.emit("The planned stop completed before this step.")
            else:
                out.emit("Nothing is serving now: the plan stopped what was in the way before this step.")
        choices_.append(("again", "Plan again from the state as it is now"))
    elif failed is None:
        if plan.get("ready_only") or not any(step["kind"] == "start" for step in steps):
            out.emit(f"Ready: {plan['model_id']} has its files and image on {_list(plan['hosts'])}. "
                     "Nothing was started.", "✓ ", "  ")
            if guided and plan.get("ready_only") and done == len(steps) and steps:
                choices_.append(("serve", "Serve model…"))
                if plan.get("file_sets"):
                    choices_.append(("files", "Inspect files"))
        elif guided:
            out.emit(f"{plan['model_id']} started on {_list(plan['hosts'])}.", "✓ ", "  ")
        else:
            out.emit(f"Serving: {plan['model_id']} started on {_list(plan['hosts'])}. Running services… shows how "
                     "to connect.", "✓ ", "  ")
    else:
        step = steps[failed]
        what = step["sentence"].split(". ")[0].rstrip(".")
        if interrupted:
            out.emit(f"Step {failed + 1} was interrupted: {what}. Its outcome is not confirmed; inspect before "
                     "retrying.", "✗ ", "  ", prefix_role="fail")
        elif rc == 2 and not guided:
            out.emit(f"Step {failed + 1} was refused before it changed anything: {what}.", "✗ ", "  ",
                     prefix_role="fail")
        else:
            out.emit(f"Step {failed + 1} did not finish: {what}. The reason is above.", "✗ ", "  ",
                     prefix_role="fail")
        out.emit(f"Done: {_count(done, 'step')} before it." if done else "No step before it ran.")
        stopped = plan.get("stopped") or []
        names = _list([item["name"] for item in stopped])
        were = "was" if len(stopped) == 1 else "were"
        if guided:
            if stopped_ran:
                out.emit(f"{names} {were} stopped before Start.")
                if plan.get("flare_replay"):
                    out.emit("Stop kept the prepared files. Start did not restore the previous service automatically.")
            elif stopped:
                out.emit("This plan did not stop any service.")
        elif stopped_ran and step["kind"] == "start" and interrupted:
            # An interrupted Start may have launched its service: what serves is not known.
            out.emit(f"{names} {were} stopped before Start. Whether this model's service started is not "
                     "confirmed.")
        elif stopped_ran and step["kind"] == "start":
            out.emit(f"Nothing is serving now: {names} {were} stopped before Start.")
            for index, item in enumerate(stopped):
                if item.get("in_catalog"):
                    choices_.append((f"restart:{index}", f"Start {item['name']} again"))
        elif stopped_ran and step["kind"] == "stop":
            out.emit("A service was stopped before this step; whether the one this step stops still runs is "
                     "not confirmed.")
        elif stopped and not stopped_ran:
            out.emit(f"Still serving: {_list([item['name'] for item in stopped])}; the plan stopped before "
                     "stopping it.")
        if step["kind"] == "start" and rc == 1 and memory is not None and plan.get("engine") != "flare":
            # Start refused for nothing but its memory warning: starting anyway
            # is the operator's own choice here, never part of the plan.
            out.emit("Start refused only because free memory is below the recommended headroom"
                     + (f": {memory}." if memory else ".")
                     + " Starting anyway can fail or slow other work on those machines.")
            if not guided or "memory" in eligible:
                choices_.append(("memory", f"Start {plan['model_id']} with less free memory than recommended"))
        if interrupted and step["kind"] in FILE_STEPS + ("prepare",):
            choices_.append(("inspect-files", "Check model files") if guided
                            else ("inspect", "Check its files now (read-only)"))
        elif guided and interrupted and step["kind"] == "image":
            choices_.append(("inspect-image", "Check serving image"))
        elif interrupted and step["kind"] in ("start", "stop"):
            choices_.append(("status", "Check the service now (read-only)"))
        elif not interrupted:
            out.emit("Choose Serve a model… again to plan from the state as it is now; finished steps drop out.")
    if guided and recovery is not None:
        out.blank()
        out.emit("Service inventory after this attempt", role="heading")
        for line in recovery["lines"]:
            out.emit(clean(line))
        if stopped_ran and not interrupted and failed is not None and steps[failed]["kind"] == "start":
            from scripts.serve_recovery import reference_width, targets
            prefix = reference_width(plan)
            models = [model for _, _, model in targets(plan)]
            for index, item in enumerate(plan["stopped"]):
                if f"restart:{index}" in eligible:
                    where = _list(item["hosts"])
                    reference = f"{item['name']} [{item['conf'][:prefix]}]"
                    label = reference if models.count(item["name"]) > 1 else item["name"]
                    if item.get("flare_replay"):
                        out.emit(f"Retry {reference} on {where} with the recorded Flare settings.")
                    else:
                        out.emit(f"Restore {reference} on {where} with a new Start.")
                    choices_.append((f"restart:{index}", f"Start {label} again on {where}"))
        if not eligible:
            out.emit("Check Running services before you try again.")
    if (guided and not plan.get("launch_settings") and failed is not None and not stop_result and halted is None
            and steps[failed]["kind"] == "start"):
        choices_.append(("diagnose", "Diagnose startup problems…"))
    if ran:
        out.blank()
        out.emit("Same as:")
        for command in ran:
            out.emit_command(command, "  ", "    ")
    return output.getvalue().replace(KEEP, " "), choices_ + [("back", "Back")]


# ---------------------------------------------------------------------------
# What the menu runs before it composes
# ---------------------------------------------------------------------------

# The pre-serve change check reuses a discovery of the saved membership this recent.
CHANGES_FRESH_SECONDS = 10 * 60


def entry_state(repo: Path, now=None, *, discovered: bool = False) -> str:
    """Where the pre-serve change check stands, from the saved records:

    discover     no discovery of the saved membership in the last ten minutes;
    unchanged    the last one saw the cluster as saved;
    kept         it saw only members the operator kept as only down;
    changed      it saw a change to review;
    not-checked  it did not finish (or, after DISCOVERED, saved nothing)."""
    from model_library.catalog import age_seconds
    from scripts.cluster_status import Records
    records = Records(repo, now)
    changes = records.changes
    age = age_seconds(changes["observed_at"], records.now) if changes else None
    stale = changes is None or age is None or age > CHANGES_FRESH_SECONDS
    if stale and not discovered:
        return "discover"
    # A discovery that saved nothing leaves an old record, which says nothing about now.
    if stale or changes["result"] == "not-checked":
        return "not-checked"
    if changes["result"] == "unchanged":
        return "unchanged"
    kept = set((changes.get("kept") or {}).get("missing") or [])
    missing = changes.get("missing") or []
    if (missing and not changes.get("found") and not changes.get("changed")
            and all(not item.get("answered") and item["node_id"] in kept for item in missing)):
        return "kept"
    return "changed"


def not_checked_text(repo: Path, now=None, *, width: int | None = None) -> str:
    """Why the change check could not say whether the cluster changed."""
    from scripts.cluster_status import Records
    records = Records(repo, now)
    issues = "; ".join((records.changes or {}).get("issues") or []) or "no reason was recorded"
    output = io.StringIO()
    TerminalWriter(width=width, stream=output).emit(
        f"The cluster check did not finish: {issues}. Pulsar can still serve on the cluster as saved; a plan "
        "that needs a machine that does not answer stops before it changes anything.", "✗ ", "  ", prefix_role="fail")
    return output.getvalue()


def preview_requests(row: dict, entries: list[dict], *, names: NodeNames, node: str | None,
                     sources: list[dict], files_scanned: bool, source: str | None,
                     ready_only: bool = False, restart: bool = False) -> list[tuple[str, list[str]]]:
    """The previews the first screen can run now, as (NAME, COMMAND), in order.

    A files scan comes first and alone when a snapshot has no home and no
    scan ran yet (unless the operator picked the archive or a download): the
    sources depend on it. Then a restore plan per restored snapshot, `hf` with
    the node_id a download goes to (its prerequisites, one Hub request), the
    prepare plan once every snapshot has a home, the image plan, and Start's
    dry run. A download's own plan resolves its source on the Hub, so it runs
    only when its turn comes, after the hf check."""
    serving = serving_nodes(row, names.order, node)
    if not serving or restart or placement_blocker(row, names, serving):
        return []
    if without_home(row) and not files_scanned and source is None:
        return [("files", ["./pulsar", "model", "files", "--json"])]
    ref = spec_ref(row["spec_id"], entries)
    placement = placement_args(row, names, serving, node)
    requests: list[tuple[str, list[str]]] = []
    for item in sources:
        name = "-" if item["snapshot"] is None else str(item["snapshot"])
        snapshot = ["--snapshot", name] if item["snapshot"] is not None else []
        if item["kind"] == "restore":
            requests.append((f"restore:{name}", ["./pulsar", "model", "restore", ref, *snapshot, "--node",
                                                 names.selector(item["node"]), "--plan", "--json"]))
        elif item["kind"] == "download" and ("hf", [item["node"]]) not in requests:
            requests.append(("hf", [item["node"]]))
    if not sources:
        # A read-only grant preview can be eligible. Only a separate decision can apply it.
        access = [GRANT_OPTION] if is_flare(row) else []
        requests.append(("prepare", ["./pulsar", "model", "prepare", ref, *placement, *access, "--plan", "--json"]))
    requests.append(("image", ["./pulsar", "image", "stage", ref, *placement, "--plan", "--json"]))
    if not ready_only:
        requests.append(("start", ["./pulsar", "start", ref, *placement, "--dry-run", "--json"]))
    return requests


def running_services(inventory: dict | None, entries: list[dict]) -> tuple[list[dict], list[str]]:
    """Pulsar services with a running container, for stopping them before a save:
    (stoppable services as {conf, name, hosts}, the ones Stop cannot be offered for)."""
    from scripts.inventory_menu import project, project_others
    if not inventory:
        return [], []
    catalog = [{"spec_id": entry["spec_id"], "model_id": entry["model_id"], "nodes": entry["geometry"]["nodes"]}
               for entry in entries]
    try:
        services = {**project(inventory, catalog), **project_others(inventory, catalog)}
    except ValueError:
        return [], ["the service inventory could not be read"]
    stops, refused = [], []
    for conf, service in services.items():
        if service["state"] not in ACTIVE:
            continue
        if service.get("stop_reason"):
            refused.append(f"{service['model_id']}: {service['stop_reason']}")
        else:
            stops.append({"conf": conf, "name": clean(service["model_id"]), "hosts": service["hosts"]})
    return stops, refused


# ---------------------------------------------------------------------------

def _entries(stream) -> list[dict]:
    try:
        return json.load(stream).get("entries") or []
    except (ValueError, AttributeError):
        raise ValueError("the catalog document could not be read")


def _row(entries: list[dict], spec_id: str) -> dict:
    rows = [row for row in entries if row.get("spec_id") == spec_id]
    if len(rows) != 1:
        raise ValueError("the selected recipe is not in the catalog")
    return rows[0]


def _unanswered(repo: Path, topology_id: str | None) -> list[str]:
    """Members that did not answer the last discovery of this membership, kept or not."""
    from scripts import saved_observations as saved
    try:
        record = saved.load_changes(saved.record_path(repo, saved.CHANGES_NAME))
    except (ValueError, OSError):
        return []
    if not record or record.get("topology_id") != topology_id:
        return []
    return [item["node_id"] for item in record.get("missing") or [] if not item.get("answered")]


def _saved_topology(repo: Path) -> dict | None:
    """The saved membership document, for its links; None when unreadable."""
    from model_library.node_names import topology_path
    from scripts.topology_manifest import extract_topology
    try:
        return extract_topology(json.loads(topology_path(repo).read_text(encoding="utf-8")))
    except (OSError, UnicodeError, ValueError, TypeError, KeyError, AttributeError):
        return None


def _topology_id(repo: Path) -> str | None:
    from scripts.cluster_status import membership
    state, topology = membership(repo)
    return topology["topology_id"] if state == "saved" else None


# The plan's `api_key` when .env sets the key with a shell expression: only start knows its value.
KEY_FROM_EXPRESSION = "expression"
KEY_ON_RANK_ZERO = "rank-zero"
KEY_UNREADABLE = "unreadable"


def _api_key(repo: Path) -> str | None:
    from scripts.cluster_status import api_key_source
    name, source = api_key_source(repo)
    if name == "unreadable":
        return KEY_UNREADABLE
    if name is None:
        return None
    if source == "expression":
        return KEY_FROM_EXPRESSION
    return {"process": "the environment that started Pulsar", "dotenv": "this checkout's .env file"}[source]


def key_sentence(api_key: str | None) -> str:
    """What start does about a key: API_KEY is where it is set, KEY_FROM_EXPRESSION, or None."""
    if api_key == KEY_ON_RANK_ZERO:
        return "Flare inference requires the private API key on the first machine (rank 0)."
    if api_key == KEY_UNREADABLE:
        return "The checkout settings could not be read. The API key requirement is unknown."
    if api_key == KEY_FROM_EXPRESSION:
        return ("Whether the API will require a key is not known: this checkout's .env file sets it with a "
                "shell expression, which only start reads.")
    if api_key:
        return f"The API will require the key set in {api_key}."
    return "The API will accept requests without a key."


def _archive_location(repo: Path) -> str:
    """The archive location's status as the catalog menu passes it; a setting
    that cannot be read is no archive Pulsar can restore from."""
    from scripts.setup_status import _archive_status
    status = _archive_status(Path(repo), None)["status"]
    return status if status in ARCHIVE_LOCATION else "not-configured"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    entry = sub.add_parser("entry", help="where the pre-serve change check stands")
    entry.add_argument("--discovered", action="store_true", help="a discovery just ran")
    entry.add_argument("--explain", action="store_true", help="why the check did not finish")
    entry.add_argument("--save-flags", action="store_true", help="save all or remove missing machines")
    entry.add_argument("--reviewed", help="the discovery selected for a membership change")
    running = sub.add_parser("running", help="running Pulsar services, to stop before a save")
    running.add_argument("--inventory")
    save = sub.add_parser("save-plan")
    save.add_argument("--service", nargs=2, action="append", required=True)
    save.add_argument("--remove-missing", action="store_true")
    save.add_argument("--brief", action="store_true")
    selected = sub.add_parser("selected", help="validate an exact selection before guided checks")
    selected.add_argument("--spec-id", required=True)
    selected.add_argument("--node")
    selected.add_argument("--diagnosis", action="store_true")
    selected.add_argument("--expected")
    selected.add_argument("--from-plan")
    listing = sub.add_parser("list")
    add_filter_arguments(listing)
    listing.add_argument("--inventory")
    listing.add_argument("--leave-out", action="append", default=[], help="a recipe not to list")
    nodes = sub.add_parser("nodes")
    nodes.add_argument("--spec-id", required=True)
    nodes.add_argument("--pairs", action="store_true",
                       help="a two-node recipe on a ring: its neighbouring pairs (Serve a model…'s question)")
    nodes.add_argument("--memory-check", nargs=3, action="append", metavar=("NODE", "STATUS", "FILE"))
    nodes.add_argument("--probe-nodes", action="store_true")
    nodes.add_argument("--inventory-error")
    nodes.add_argument("--eligible", action="store_true", help="check one-node cold-start capacity")
    nodes.add_argument("--stop", help="with --eligible: the service Switch to another model… stops before Start")
    nodes.add_argument("--ready-only", action="store_true",
                       help="with --eligible: Get a model ready… may prepare files on a machine without the memory to start")
    nodes.add_argument("--inventory", help="the captured service inventory, for what runs on each pair")
    previews = sub.add_parser("previews")
    compose_ = sub.add_parser("compose")
    for command in (previews, compose_):
        command.add_argument("--settings-file")
        command.add_argument("--spec-id", required=True)
        command.add_argument("--node")
        command.add_argument("--files")
        command.add_argument("--source", choices=("archive", "download"))
        command.add_argument("--files-node")
        command.add_argument("--not-found", action="append", default=[])
        command.add_argument("--ready-only", action="store_true")
        command.add_argument("--image-source", choices=("pull", "copy"), help="keep the selected serving image source")
        command.add_argument("--stop", help="a service to stop directly before Start (Switch to another model…)")
        command.add_argument("--restart", action="store_true", help="Stop, then Start, of the recipe's own service")
    compose_.add_argument("--inventory")
    compose_.add_argument("--inventory-error")
    compose_.add_argument("--failed-preview", action="append", default=[])
    compose_.add_argument("--preview", action="append", default=[], help="NAME=FILE: restore:SNAPSHOT, prepare, "
                          "image or start")
    compose_.add_argument("--hf")
    compose_.add_argument("--out", required=True)
    for command in (listing, previews, compose_):
        command.add_argument("--archive-location", choices=sorted(ARCHIVE_LOCATION))
    for name in ("render", "steps", "choices", "facts", "model", "stop-request", "prepare-only", "stage-review",
                 "checked-membership", "before-stop", "restart-ports", "prepared-files"):
        sub.add_parser(name).add_argument("--plan", required=True)
    sub.choices["prepared-files"].add_argument("--files", type=Path, required=True)
    precheck = sub.choices["before-stop"].add_mutually_exclusive_group()
    precheck.add_argument("--preview-rc", type=int)
    precheck.add_argument("--observation", action="store_true")
    sub.choices["render"].add_argument("--brief", action="store_true")
    sub.choices["render"].add_argument("--grants", action="store_true")
    compose_.add_argument("--from-home", action="store_true")
    command_ = sub.add_parser("command")
    command_.add_argument("--plan", required=True)
    which = command_.add_mutually_exclusive_group(required=True)
    which.add_argument("--step", type=int)
    which.add_argument("--restart", type=int, help="start the INDEXth stopped service again")
    which.add_argument("--inspect", choices=("files", "image"), help="check the reviewed machines after interruption")
    which.add_argument("--accept-memory-warning", action="store_true",
                       help="the plan's Start with Start's own memory-warning acknowledgement")
    command_.add_argument("--preview", action="store_true")
    command_.add_argument("--shown", action="store_true", help="with --restart: as the outcome names it")
    check = sub.add_parser("check-step")
    check.add_argument("--plan", required=True)
    check.add_argument("--step", type=int, required=True)
    check.add_argument("--preview-file")
    check.add_argument("--preview-rc", type=int, default=0)
    inspect = sub.add_parser("recovery")
    inspect.add_argument("--plan", required=True)
    inspect.add_argument("--inventory")
    inspect.add_argument("--catalog")
    inspect.add_argument("--started-ids", help="container IDs from this attempt in launch order")
    inspect.add_argument("--require", help="check a recovery choice against fresh service evidence")
    result = sub.add_parser("outcome")
    result.add_argument("--recovery", help="captured service evidence after an unsuccessful start")
    result.add_argument("--plan", required=True)
    result.add_argument("--done", type=int, required=True)
    result.add_argument("--failed", type=int)
    result.add_argument("--rc", type=int, default=0)
    result.add_argument("--ran-step", type=int, action="append", default=[], help="a step whose command ran")
    result.add_argument("--halted", help="why the failed step did not run")
    result.add_argument("--stop-result", choices=("declined", "review", "inspect"))
    result.add_argument("--blockers", help="the blockers the failed Start recorded (PULSAR_START_BLOCKERS_FILE)")
    result.add_argument("--choices", action="store_true")
    for command in sub.choices.values():
        command.add_argument("--repo-root", type=Path, default=ROOT)
        command.add_argument("--width", type=int)
    args = parser.parse_args(argv)
    width = args.width or terminal_width()
    try:
        if args.command == "save-plan":
            sys.stdout.write(save_plan(args.service, remove_missing=args.remove_missing, brief=args.brief, width=width))
            return 0
        names = NodeNames.saved(args.repo_root)
        location = getattr(args, "archive_location", None) or _archive_location(args.repo_root)
        if args.command == "entry":
            if args.save_flags:
                from scripts.saved_observations import reviewed_discovery
                changes = reviewed_discovery(args.repo_root, _topology_id(args.repo_root), args.reviewed)
                print("--remove-missing" if any(not row.get("answered") for row in changes["missing"]) else "save")
                return 0
            if args.explain:
                sys.stdout.write(not_checked_text(args.repo_root, width=width))
            else:
                print(entry_state(args.repo_root, discovered=args.discovered))
            return 0
        if args.command == "running":
            inventory = load_json(args.inventory)
            stops, refused = running_services(inventory if isinstance(inventory, dict) else None,
                                              _entries(sys.stdin))
            # CONF, NAME and hosts for each service Stop can remove; "refused" and why for the others.
            for stop in stops:
                print(f"{stop['conf']}\t{stop['name']}\t{', '.join(stop['hosts'])}")
            for reason in refused:
                print(f"refused\t{clean(reason)}")
            return 0
        if args.command == "selected":
            from model_library.state import checked_id
            row = _row(_entries(sys.stdin), checked_id(args.spec_id))
            if not guided_recipe(row):
                raise ValueError(start_unsupported(row) or "this historical recipe cannot be started")
            if args.from_plan:
                plan = load_json(args.from_plan)
                if (plan["spec_id"] != row["spec_id"] or plan.get("ready_only")
                        or plan["serving"] != serving_nodes(row, names.order, args.node)):
                    raise ValueError("the selected plan changed. Review the recipe and machines again")
                checked_membership(plan, names, args.repo_root)
            if args.diagnosis or args.expected:
                target = diagnosis_target(row, names, args.repo_root, args.node)
                if args.expected and target != args.expected:
                    raise ValueError("the machines changed since diagnosis. Select the recipe again")
                if args.diagnosis:
                    print(target)
            return 0
        if args.command == "list":
            entries = _entries(sys.stdin)
            inventory = load_json(args.inventory)
            # On a ring the phrases name their nodes and the placements whose files are ready.
            context = ({"host": names, "pairs": ring_pairs(_saved_topology(args.repo_root)),
                        "topology_id": _topology_id(args.repo_root)} if names.ring else {})
            hidden = filter_cards(entries, args.search, args.machines, serving=True)
            for line in list_lines(entries, width=width - 2, inventory=inventory if isinstance(inventory, dict)
                                   else None, archive_location=location,
                                   order=names.order, repo=args.repo_root,
                                   writer=TerminalWriter(width=width), leave_out=frozenset(args.leave_out) | hidden,
                                   ring=names.ring, **context):
                print(line)
            return 0
        if args.command == "nodes":
            # A one-node recipe's machine; with --pairs, a two-node recipe's
            # pair of neighbours on a ring; nothing for any other recipe, which
            # serves on the saved order.
            entries = _entries(sys.stdin)
            row = _row(entries, args.spec_id)
            if row["geometry"]["nodes"] == 1:
                if args.probe_nodes or args.eligible:
                    inventory = load_json(args.inventory)
                    if not isinstance(inventory, dict) or not inventory.get("nodes"):
                        print("unavailable\tRunning services could not be checked: " + (args.inventory_error or "no usable inventory"))
                        return 0
                    if args.probe_nodes:
                        for obs in inventory["nodes"].values():
                            node = obs.get("node_id")
                            if node in names.order and obs.get("confirmed") and obs.get("probe_status") == "ok":
                                print("probe\t" + node)
                        return 0
                    catalog = [{"spec_id": e["spec_id"], "model_id": e["model_id"], "nodes": e["geometry"]["nodes"]}
                               for e in entries]
                    print("\n".join(eligible_node_lines(row, names, inventory, {n: (s, f) for n, s, f in args.memory_check or []}, width, catalog,
                                                        switch_from=args.stop, ready_only=args.ready_only)))
                else:
                    print("\n".join(node_lines(row, names.order, names, width=width)))
            elif args.pairs and asks_for_a_pair(row, names):
                pairs = ring_pairs(_saved_topology(args.repo_root))
                inventory = load_json(args.inventory)
                if pairs:
                    print("\n".join(pair_lines(row, pairs, names, width=width,
                                               inventory=inventory if isinstance(inventory, dict) else None,
                                               entries=entries, topology_id=_topology_id(args.repo_root))))
            return 0
        if args.command in ("previews", "compose"):
            entries = _entries(sys.stdin)
            row = _row(entries, args.spec_id)
            if args.settings_file and (args.restart or args.ready_only or
                                       any(c in args.settings_file for c in "\n\r\t")):
                raise ValueError("invalid launch settings selection")
            serving = serving_nodes(row, names.order, args.node)
            discovered = discovered_files(args.files)
            found = file_sources(row, serving=serving, order=names.order, archive_location=location,
                                 files=discovered, source=args.source, files_node=args.files_node,
                                 not_found=frozenset(None if item == "-" else item for item in args.not_found))
            if args.command == "previews":
                # NAME, a tab, then the command's arguments, each after a tab;
                # "hf" names the node_id to probe instead.
                for name, command in preview_requests(row, entries, names=names, node=args.node, sources=found,
                                                      files_scanned=bool(args.files), source=args.source,
                                                      ready_only=args.ready_only, restart=args.restart):
                    if name == "start" and args.settings_file:
                        command[3:3] = ["--settings-file", str(Path(args.settings_file).absolute())]
                    print("\t".join([name, *command]))
                return 0
            # A schema-2 recipe's one snapshot has no name; its restore preview is restore:-.
            loaded = {}
            for value in args.preview:
                key, separator, path = value.partition("=")
                if not separator:
                    raise ValueError("previews must use NAME=FILE")
                document = load_json(path)
                if args.from_home:
                    document = reviewed_preview(key, document, key in args.failed_preview)
                loaded["restore:None" if key == "restore:-" else key] = document
            inventory = load_json(args.inventory)
            topology_id = _topology_id(args.repo_root)
            error = args.inventory_error
            if args.from_home and serving and isinstance(inventory, dict) and not error:
                error = placement_error(inventory, serving, names, topology_id)
            plan = compose(row, entries, names=names, node=args.node, archive_location=location,
                           sizes=snapshot_sizes(args.repo_root, row["spec_id"]),
                           inventory=inventory if isinstance(inventory, dict) else None,
                           inventory_error=error, sources=found, previews=loaded,
                           hf=load_json(args.hf) if args.hf else None,
                           unanswered=_unanswered(args.repo_root, topology_id),
                           ready_only=args.ready_only, api_key=None if is_flare(row) else _api_key(args.repo_root),
                           image_source=args.image_source, stop=args.stop, restart=args.restart,
                           from_home=args.from_home, repo_root=args.repo_root)
            review_settings(plan, row, args.repo_root, args.settings_file, loaded.get("start"), topology_id,
                            from_home=args.from_home)
            if args.from_home:
                plan["review"] = review_identity(row, entries, names)
                if discovered is None and found:
                    plan["warnings"].append("The file scan failed. Pulsar could not check for reusable originals. "
                                            "Review the source and destination before continuing.")
                try:
                    plan["membership"] = review_membership(names, args.repo_root)
                    if plan["membership"]["id"] != topology_id:
                        raise ValueError("the cluster changed while building the plan")
                    if plan["serving"]:
                        checked_membership(plan, names, args.repo_root)
                except ValueError:
                    plan.pop("membership", None)
                    plan["already"] = None
                    plan["blocked"].append("The saved machines could not be verified. Review the cluster again.")
                if plan["stopped"] and not plan["blocked"]:
                    from scripts.serve_recovery import previous_launches
                    previous_launches(args.repo_root, plan, inventory)
                review_files(plan, row, loaded)
                review_image(plan, row, loaded.get("image"), names, args.repo_root)
            from scripts.serve_recovery import materialize_restarts
            materialize_restarts(plan, args.out)
            Path(args.out).write_text(json.dumps(plan, sort_keys=True), encoding="utf-8")
            return 0
        plan = load_json(args.plan)
        if not isinstance(plan, dict) or plan.get("kind") != PLAN_KIND:
            raise ValueError("the plan could not be read")
        if plan.get("preview_only") and args.command not in ("render", "model", "facts", "choices"):
            raise ValueError("Review the Flare settings again. No step can run.")
        if (plan.get("engine") == "flare" and plan.get("restart_site")
                and args.command in ("steps", "command", "stop-request")):
            from scripts.serve_recovery import require_site
            require_site(plan, args.repo_root)
        if args.command == "render" and args.grants:
            step, = [s for s in plan["steps"] if s["kind"] == "prepare"]
            if plan["blocked"] or not step["facts"].get("flare_grants") or not step.get("storage_review"):
                raise ValueError("no eligible Flare permission changes")
            grant_summary(TerminalWriter(width=width), step["facts"]["flare_grants"], brief=args.brief)
        elif args.command == "render":
            sys.stdout.write((decision if args.brief else render)(plan, width=width))
        elif args.command == "prepare-only":
            print(json.dumps(prepare_only(plan), sort_keys=True))
        elif args.command == "prepared-files":
            sys.stdout.write(prepared_report(plan, args.files, width))
        elif args.command == "checked-membership":
            print(checked_membership(plan, names, args.repo_root))
        elif args.command == "stage-review":
            stages = [step["facts"] for step in plan["steps"] if step["kind"] == "image"]
            if len(stages) != 1 or not stages[0].get("review") or not stages[0].get("question"):
                raise ValueError("missing image staging review")
            print(stages[0]["review"])
            print(clean(stages[0]["question"]))
        elif args.command == "model":
            print(clean(plan["model_id"]))
        elif args.command == "restart-ports":
            if plan.get("engine") == "flare":
                from scripts.serve_recovery import wait_for_restart_ports
                checked_membership(plan, names, args.repo_root)
                wait_for_restart_ports(plan, args.repo_root, TerminalWriter(width=width))
        elif args.command == "before-stop":
            from scripts.serve_recovery import before_stop, reviewed_start
            stop_request(plan)
            checked_membership(plan, names, args.repo_root)
            row = {"geometry": {"nodes": len(plan["serving"])}}
            placement = placement_args(row, names, plan["serving"], ",".join(plan["serving"]))
            if args.observation:
                from scripts.serve_recovery import verify_restart
                reviewed_start(plan, placement, root=args.repo_root)
                print(verify_restart(plan, json.load(sys.stdin), args.repo_root))
            elif args.preview_rc is None:
                print(*reviewed_start(plan, placement, root=args.repo_root), sep="\n")
            else:
                print(before_stop(plan, placement, json.load(sys.stdin), args.preview_rc, root=args.repo_root))
        elif args.command == "stop-request":
            print(*stop_request(plan), sep="\n")
        elif args.command == "steps":
            # INDEX, KIND, whether it needs authority, whether it has a preview,
            # its snapshot (- when none or unnamed) and its sentence.
            for index, step in enumerate(plan["steps"]):
                snapshot = step.get("snapshot")
                print(f"{index}\t{step['kind']}\t{int(step['authority'])}\t{int(bool(step.get('preview')))}\t"
                      f"{'-' if snapshot is None else snapshot}\t{clean(step['sentence'].replace(KEEP, ' '))}")
        elif args.command == "facts":
            # What Change… can offer, as KEY<TAB>VALUE lines.
            if plan.get("launch_controls"):
                print("launch\t1")
            kinds = {step["kind"] for step in plan["steps"]}
            print(f"nodes\t{len(plan['serving']) if plan['serving'] else 0}")
            print(f"files\t{int(bool(kinds & {'restore', 'download'}))}")
            print(f"archive\t{int(any(step.get('kind') in FILE_STEPS and step.get('archive') for step in plan['steps']))}")
            print(f"source\t{'restore' if 'restore' in kinds else 'download' if 'download' in kinds else '-'}")
            print(f"stopped\t{len(plan.get('stopped') or [])}")
            # The serving image's source, and whether a copy from this machine is possible too.
            image = next((step for step in plan["steps"] if step["kind"] == "image"), None)
            if image is not None:
                facts = image.get("facts") or {}
                print(f"image\t{facts.get('mode')}\t{int(bool(facts.get('copy_possible')))}")
            # Where restored or downloaded files can go (home_nodes).
            if kinds & {"restore", "download"}:
                allowed = home_nodes(len(plan["serving"]), plan["serving"], names.order)
                current = next(step["node"] for step in plan["steps"] if step["kind"] in ("restore", "download"))
                for node_id in allowed:
                    print(f"destination\t{node_id}\t{names(node_id)}{' (now)' if node_id == current else ''}")
        elif args.command == "choices":
            for action, label in choices(plan):
                print(f"{action}\t{label}")
        elif args.command == "command":
            if (plan.get("launch_settings") or plan.get("restart_site")) and (args.accept_memory_warning or
                    (args.step is not None and plan["steps"][args.step]["kind"] == "start")):
                from scripts.serve_recovery import reviewed_start
                row = {"geometry": {"nodes": len(plan["serving"])}}
                placement = placement_args(row, names, plan["serving"], ",".join(plan["serving"]))
                reviewed_start(plan, placement, root=args.repo_root)
            if args.inspect:
                checked_membership(plan, names, args.repo_root)
                row = {"geometry": {"nodes": len(plan["serving"])}}
                placement = placement_args(row, names, plan["serving"], ",".join(plan["serving"]))
                owner = "models" if args.inspect == "files" else "image"
                command = ["./pulsar", owner, "check", plan["spec_id"], *placement]
            elif args.restart is not None:
                from scripts.serve_recovery import require_site
                require_site(plan["stopped"][args.restart], args.repo_root)
                command = plan["stopped"][args.restart].get("restart")
                if not command:
                    raise ValueError("that service cannot be started again from this menu")
                if args.shown:
                    # How the outcome names it, on one line.
                    print(plan["stopped"][args.restart]["restart_shown"])
                    return 0
            elif args.accept_memory_warning:
                if plan.get("engine") == "flare":
                    raise ValueError("Flare does not allow a memory warning override")
                # Start's existing acknowledgement flag, added only here: the
                # operator chose it on the outcome of a Start refused for it.
                start = next((step for step in plan["steps"] if step["kind"] == "start"), None)
                if start is None:
                    raise ValueError("this plan has no Start")
                command = [*start["command"], "--accept-memory-warn"]
                if args.shown:
                    print(f"{start['shown']} --accept-memory-warn")
                    return 0
            else:
                step = plan["steps"][args.step]
                command = step["preview"] if args.preview else step["command"]
                if not command:
                    raise ValueError("that step has no preview command")
            print("\n".join(command))
        elif args.command == "check-step":
            entries = []
            from scripts.release_consumer import list_releases
            try:
                entries = [{"spec_id": item["spec_id"], "model_id": item["model_id"],
                            "geometry": {"nodes": item["nodes"]}} for item in list_releases(args.repo_root)]
            except (OSError, ValueError, KeyError, TypeError):
                entries = []
            preview = load_json(args.preview_file)
            step = plan["steps"][args.step]
            verdict, reason = check_step(plan, args.step, preview, args.preview_rc,
                                         names=names, entries=entries, repo=args.repo_root)
            stamp = "-"
            if verdict == "same" and step["kind"] == "prepare" and step["facts"].get("flare_grants"):
                stamp = step["storage_review"]
            if plan.get("review") and verdict == "same" and step["kind"] in FILE_STEPS + ("prepare",):
                try:
                    document, _ = envelope_result(preview)
                    stamp = storage_review(plan, step, document)
                    if step.get("storage_review", stamp if step["projected"] else None) != stamp:
                        verdict, reason = "differs", "the file plan changed after review. Check model files again"
                except (AttributeError, KeyError, ValueError, TypeError):
                    verdict, reason = "blocked", "the required files or their use changed. Check model files again"
            print(f"{verdict}\t{stamp}\t{clean(reason)}")
        elif args.command == "recovery":
            from scripts.serve_recovery import refresh, unavailable
            try:
                checked_membership(plan, names, args.repo_root)
            except ValueError:
                inspection = unavailable(plan)
            else:
                inspection = refresh(plan, load_json(args.inventory), load_json(args.catalog),
                                     started_ids=args.started_ids, root=args.repo_root)
            if args.require:
                if args.require not in inspection["eligible"]:
                    raise ValueError("the machines, recipe or service state changed. Check Running services again")
            else:
                print(json.dumps(inspection))
        elif args.command == "outcome":
            # Home stops a fixed group and registers only existing files.
            # The public commands can select new containers or download files.
            ran = [plan["steps"][index].get("shown") or " ".join(plan["steps"][index]["command"])
                   for index in args.ran_step
                   if not (plan.get("review") and plan["steps"][index]["kind"] in ("stop", "register"))]
            # Removing this recipe's own leftover containers stops nothing that served.
            others = {item["conf"] for item in plan.get("stopped") or []}
            stopped = any(plan["steps"][index]["kind"] == "stop" and index != args.failed
                          and (plan["steps"][index].get("facts") or {}).get("conf") in others
                          for index in args.ran_step)
            memory = None
            if args.blockers and args.failed is not None and plan["steps"][args.failed]["kind"] == "start":
                from scripts.start_blockers import read
                try:
                    memory = memory_warning(read(args.blockers))
                except (OSError, ValueError):
                    memory = None
            text, found = outcome(plan, done=args.done, failed=args.failed, rc=args.rc, ran=ran,
                                  stopped_ran=stopped, halted=args.halted, memory=memory,
                                  stop_result=args.stop_result, recovery=load_json(args.recovery), width=width)
            if args.choices:
                for action, label in found:
                    print(f"{action}\t{label}")
            else:
                sys.stdout.write(text)
        return 0
    except KeyboardInterrupt:
        return 130
    except (ValueError, OSError, KeyError, TypeError, IndexError) as exc:
        from scripts.terminal_format import error_line
        error_line(exc, tag="serve plan")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
