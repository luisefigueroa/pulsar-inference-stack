"""Check the launch selected on a menu against its recorded effective spec."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from model_library.node_names import NodeNames, topology_path
from model_library.state import Store, checked_id
from release_spec import serving
from scripts.container_runtime import PLAN_LABEL, PREFIX, SELECTED_SPEC_LABEL, SPEC_LABEL, service_identifier
from scripts.flare_runtime import is_flare_plan
from scripts.inventory_menu import rank_order
from scripts.service_state import locate
from scripts.service_status import StatusError, check_inventory, check_observation
from scripts.stop_review import members
from scripts.terminal_format import TerminalWriter
from scripts.topology_manifest import extract_topology


class Unverified(ValueError):
    """A reason safe to show without exposing the private record or command output."""


def target(inventory, conf, topology_id, order, store):
    """Identify one complete launch by placement, labels and actual container IDs."""
    check_inventory(inventory)
    if (type(inventory.get("schema_version")) is not int or inventory["schema_version"] != 1
            or inventory["worker"]["status"] not in ("ok", "unset")):
        raise Unverified("The inventory is incomplete or has an unsupported format.")
    machines = {item["key"]: item["node_id"] for item in members(inventory, topology_id, order)}
    services = [item for item in inventory["services"] if item.get("conf") == conf]
    if len(services) != 1 or services[0]["state"] != "running":
        raise Unverified("The inventory does not show one running service for this recipe.")
    service = services[0]
    ranks = sorted(service["ranks"], key=rank_order)
    placement = [machines[item["node"]] for item in ranks]
    if (not ranks or len(set(placement)) != len(ranks) or service.get("complete") is not True
            or service.get("observability") != "complete" or service.get("ownership") != "managed"):
        raise Unverified("The inventory cannot identify every running container.")
    # Inventory groups by spec. Only the ordered placement identifies the service record.
    service_id = service_identifier(checked_id(conf), topology_id, placement)
    try:
        plan = locate(store, service_id=service_id)
    except (ValueError, KeyError, OSError, TypeError) as exc:
        raise Unverified("No valid launch record matches this service. Check the detailed inventory.") from exc
    index = store.get("services", service_id)
    if (not index or type(index.get("schema_version")) is not int or index["schema_version"] != 1
            or index.get("selected_spec_id") != conf or index.get("plan_id") != plan["plan_id"]
            or index.get("service_id") != service_id):
        raise Unverified("The active service record conflicts with the launch plan.")
    roles = ["single"] if len(ranks) == 1 else [str(i) for i in range(len(ranks))]
    if (plan["service_id"] != service_id or plan["topology_id"] != topology_id
            or [row["node_id"] for row in plan["ranks"]] != placement
            or conf != plan["selected_spec_id"] or conf != service.get("selected_spec_id")
            or plan["spec_id"] != service.get("spec_id")
            or type(service.get("expected_nodes")) is not int or service["expected_nodes"] != len(ranks)
            or service.get("expected_ranks") != roles or service.get("observed_ranks") != roles
            or plan["matches_selected_spec"] is not service.get("matches_selected_spec")):
        raise Unverified("The selected recipe, placement or effective spec differs from the launch record.")
    ids = []
    for rank, node, role in zip(ranks, placement, roles):
        expected = {PLAN_LABEL: plan["plan_id"], SELECTED_SPEC_LABEL: conf, SPEC_LABEL: plan["spec_id"],
                    PREFIX + "managed": "true", PREFIX + "rank": role, PREFIX + "conf": conf,
                    PREFIX + "node-id": node, PREFIX + "topology": topology_id}
        if is_flare_plan(plan):
            expected.update({PREFIX + "engine": "flare", PREFIX + "world-size": "4"})
        labels = rank.get("labels") or {}
        cid = checked_id(rank["container_id"])
        containers = inventory["nodes"][rank["node"]]["containers"]
        if (cid in ids or rank.get("rank") != role or rank.get("running") is not True
                or rank.get("ownership") != "managed"
                or inventory["nodes"][rank["node"]].get("confirmed") is not True
                or rank.get("container_name") != plan["container_name"]
                or any(labels.get(key) != value for key, value in expected.items())
                or sum(item.get("id") == cid and item.get("managed") is True and item.get("service") is True
                       for item in containers) != 1):
            raise Unverified("The running containers do not match the recorded launch.")
        ids.append(cid)
    return plan, ids


def confirm(plan, result, containers=None):
    """Require the observation of the recorded recipe on every rank and snapshot."""
    check_observation(result, plan["selected_spec_id"])
    if is_flare_plan(plan):
        from scripts import flare_api
        if not containers or not flare_api.confirm(plan, result, containers):
            raise Unverified("The Flare observation differs from the selected launch, endpoint or containers.")
    spec = plan["spec"]
    multi = spec["schema_version"] == 3
    if (result.get("service_id") != plan["service_id"] or result["spec_id"] != plan["spec_id"]
            or result.get("effective_spec") != spec or result.get("served_name") != plan["served_name"]
            or result.get("matches_selected_spec") is not plan["matches_selected_spec"]
            or type(result["schema_version"]) is not int or result["schema_version"] != (3 if multi else 2)
            or sorted(row["rank"] for row in result["ranks"]) != list(range(len(plan["ranks"])))):
        raise Unverified("The observation does not match the recorded recipe and machines.")
    snapshots = serving.required_snapshots(spec)
    # A boot witness covers the container ID and start time. A single
    # container cannot establish the observation of two different ranks.
    witnesses = {checked_id(rank["boot_witness"]) for rank in result["ranks"]}
    if len(witnesses) != len(result["ranks"]):
        raise Unverified("The observation repeated a container instead of verifying every machine.")
    for rank in result["ranks"]:
        if (rank.get("spec_id") != plan["spec_id"] or rank.get("files_verified") is not True
                or rank.get("image_digest") != spec["recipe"]["image_digest"]):
            raise Unverified("The image, recipe or model files could not be verified on every machine.")
        files = rank["snapshots"] if multi else {"target": rank}
        if set(files) != set(snapshots) or any(
                files[key].get("snapshot_manifest_id") != snapshot["snapshot_manifest"]["manifest_id"]
                or files[key].get("files_verified") is not True for key, snapshot in snapshots.items()):
            raise Unverified("The observation does not verify every required set of model files.")


def identify(root, conf, document):
    store = Store(os.environ.get("PULSAR_MODEL_LIBRARY_DIR") or root / ".model-library")
    topology = extract_topology(json.loads(topology_path(root).read_text()))
    return target(document, conf, topology["topology_id"], NodeNames.saved(root).order, store)


def started(root, conf, plan_id, document, containers):
    """Match a successful Start to the active service before opening a follow-up."""
    plan, ids = identify(root, conf, document)
    if plan["plan_id"] != checked_id(plan_id) or ids != containers:
        raise Unverified("The running service differs from this Start. Open Running services to check it.")


def same_launch(current, expected):
    # Service IDs survive a replacement. Compare both the plan and the containers.
    if current != expected:
        raise Unverified("The service changed. Refresh service information before you verify it again.")


def confirm_observation(plan, observation, containers=None):
    if (observation.get("ok") is not True or type(observation.get("schema_version")) is not int
            or observation["schema_version"] != 1):
        raise Unverified("Verification returned no usable observation.")
    confirm(plan, observation["result"], containers)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("select", "confirm", "report", "started"))
    parser.add_argument("--repo-root", required=True, type=Path)
    parser.add_argument("--conf", required=True)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--plan")
    parser.add_argument("--containers")
    parser.add_argument("--record", type=Path)
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--service-id-file", type=Path)
    args = parser.parse_args()
    out = TerminalWriter()
    try:
        document = json.loads(args.input.read_text())
        if args.action == "started":
            started(args.repo_root, args.conf, args.plan, document, args.containers.split(","))
            return 0
        if args.action == "select":
            launch = identify(args.repo_root, args.conf, document)
            if args.reference:
                same_launch(launch, tuple(json.loads(args.reference.read_text())))
            args.record.write_text(json.dumps(launch))
            if args.service_id_file:
                args.service_id_file.write_text(launch[0]["service_id"])
            return 0
        plan, containers = json.loads(args.record.read_text())
        if args.action == "confirm":
            confirm_observation(plan, document, containers)
            return 0
        same_launch(identify(args.repo_root, args.conf, document), (plan, containers))
    except KeyboardInterrupt:
        return 130
    except Unverified as exc:
        out.emit(str(exc), "✗ ", "  ", prefix_role="fail")
        return 1
    except (ValueError, KeyError, TypeError, AttributeError, OSError, StatusError):
        out.emit("Verification incomplete. Check the saved cluster, launch record and detailed inventory.",
                 "✗ ", "  ", prefix_role="fail")
        return 1
    out.emit("Verified the recipe, containers and model files on every serving machine.", "✓ ", "  ")
    if not plan["matches_selected_spec"]:
        out.emit("Modified recipe")
        out.field("Selected spec", plan["selected_spec_id"])
    out.field("Effective spec", plan["spec_id"])
    out.emit("This checks file metadata. Use Full file audit to hash every model file.")
    out.emit_command(f"./pulsar observe --service-id {plan['service_id']} --json", "Same as: ", "  ")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
