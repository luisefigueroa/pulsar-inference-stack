"""Recovery evidence for a guided Start. No action here starts or stops a service."""
from __future__ import annotations

from pathlib import Path

from model_library.catalog import start_support
from model_library.catalog_menu import guided_recipe
from model_library.state import checked_id
from scripts.service_status import StatusError, check_inventory
from scripts.service_verification import identify
from scripts.stop_review import members

ROOT = Path(__file__).resolve().parents[1]
UNAVAILABLE = (AttributeError, KeyError, TypeError, ValueError, OSError, StatusError)


def restart_blocker(row, root, inventory, *, target=None):
    """Inventory can disprove a match. Executable plans also need the saved launch."""
    if not row.get("serving_requirements", {}).get("mutable_controls"):
        return None
    from scripts.inventory_menu import observed_api_port
    from scripts.launch_review import site_entry
    from release_spec.normalize import canonical_json_digest
    changed = "Restart would change the recorded port or served name. Review a fresh Serve instead."
    try:
        if root is None:
            # Inventory-only readers have no record store. The plan builder
            # always supplies the installation root before offering execution.
            for service in inventory["services"]:
                if service.get("conf") == row["spec_id"]:
                    port = observed_api_port(service)
                    if port and service.get("api_port") and port != service["api_port"]:
                        return changed
            return None
        launch, _ = identify(root, row["spec_id"], inventory)
        entry = site_entry(launch["selected_spec"], root)
        if not launch["matches_selected_spec"]:
            return "Restart cannot replay a modified recipe. Review a fresh Serve instead."
        if any(launch[key] != entry[key] for key in ("port", "served_name")):
            return changed
        if target is not None:
            target["restart_site"] = canonical_json_digest(entry)
    except UNAVAILABLE:
        return "Restart cannot verify the recorded port and served name. Review a fresh Serve instead."
    return None


def same_site(item, root):
    """Check the reviewed site again even after Stop retires the launch record."""
    if "restart_site" not in item:
        return True
    from release_spec.normalize import canonical_json_digest
    from scripts.launch_review import site_entry
    from scripts.release_consumer import load_release
    try:
        selected = load_release(root, item.get("conf") or item["spec_id"])
        return canonical_json_digest(site_entry(selected, root)) == item["restart_site"]
    except UNAVAILABLE:
        return False


def require_site(item, root):
    if not same_site(item, root):
        raise ValueError("The site settings changed. Review the launch again.")


def reviewed_start(plan, placement, *, root=ROOT):
    """Only the reviewed recipe and placement can be used for Start's final checks."""
    require_site(plan, root)
    spec = checked_id(plan["spec_id"])
    if selection := plan.get("launch_settings"):
        path = plan["settings_file"]
        if not Path(path).is_absolute() or any(c in path for c in "\n\r\t"):
            raise ValueError("Invalid reviewed settings file.")
        placement = [*placement, "--settings-file", path, "--settings-id", checked_id(selection["settings_id"])]
    if plan["steps"][-1]["command"] != ["./pulsar", "start", spec, *placement]:
        raise ValueError("The reviewed Start has changed. Review the plan again.")

    return [spec, *placement]


def before_stop(plan, placement, document, rc, *, root=ROOT):
    """Validate the dry run. Return the remaining check before Stop, if any."""
    spec = reviewed_start(plan, placement, root=root)[0]
    refused = "Start could not confirm the serving requirements. Review the plan again."
    if (not isinstance(document, dict) or type(document.get("schema_version")) is not int
            or document["schema_version"] != 1 or ("result" in document and "error" in document)):
        raise ValueError(refused)
    selection = plan.get("launch_settings")
    effective = selection["effective_spec_id"] if selection else spec
    if selection:
        reported = document.get("result" if rc == 0 else "error")
        if (not isinstance(reported, dict) or reported.get("launch_settings") != selection
                or reported.get("settings_id") != selection["settings_id"]):
            raise ValueError(refused)
    if rc == 0 and document.get("ok") is True:
        from scripts.container_runtime import service_identifier
        from scripts.start_checks import complete_dry_run

        launch = document.get("result")
        service = service_identifier(spec, plan["membership"]["id"], plan["serving"])
        if (isinstance(launch, dict) and launch.get("selected_spec_id") == spec
                and launch.get("spec_id") == effective and launch.get("matches_selected_spec") is (spec == effective)
                and launch.get("service_id") == service
                and complete_dry_run(launch, expected_nodes=len(plan["serving"]))):
            return "ready"
        raise ValueError(refused)

    # Only these conflicts can be cleared by stopping the reviewed services.
    error = document.get("error")
    if (rc != 1 or document.get("ok") is not False or not isinstance(error, dict)
            or error.get("code") != "prerequisite_failed" or not isinstance(error.get("details"), list)
            or not error["details"]):
        raise ValueError(refused)
    conflicts = {"service_exists", "port_in_use", "memory_insufficient", "memory_warning"}
    for item in error["details"]:
        if (not isinstance(item, dict) or item.get("field") != "blocker" or item.get("stage") != "check"
                or not isinstance(item.get("blocker"), str) or item["blocker"] not in conflicts):
            raise ValueError(refused)
        if selection and item["blocker"] == "port_in_use":
            raise ValueError("A port is busy. Review the launch before stopping any service.")
        if (item["blocker"] == "port_in_use" and not plan.get("restart")
                and item not in plan.get("port_conflicts", [])):
            raise ValueError("A port conflict changed. Review the plan again before stopping a service.")
    # An existing container stops the dry run before its model file check.
    if any(item["blocker"] == "service_exists" for item in error["details"]):
        if not any(step["kind"] == "stop" and step["facts"]["conf"] == spec for step in plan["steps"]):
            raise ValueError("A service outside the planned stop already uses this recipe.")
        if not plan.get("restart"):
            # A normal dry run stops at service_exists. Missing port
            # evidence is not a report that a previous conflict cleared.
            checks = error.get("checks")
            if not isinstance(checks, list) or not all(isinstance(check, dict) for check in checks):
                raise ValueError(refused)
            ports = [check.get("outcome") for check in checks if check.get("id") == "port"]
            busy = sum(item["blocker"] == "port_in_use" for item in error["details"])
            if ports != (["fail"] * busy if busy else ["pass"]):
                raise ValueError("Start could not confirm the ports. Review the plan again before stopping a service.")
        return "weights"
    return "ready"


def previous_launches(root, plan, inventory):
    """Preserve the roles of verified, reproducible launches before Stop retires their records."""
    for item in plan["stopped"]:
        if not item.get("restart"):
            continue
        try:
            launch, _ = identify(root, item["conf"], inventory)
            placement = [rank["node_id"] for rank in launch["ranks"]]
            if (launch["matches_selected_spec"] is True and launch["spec_id"] == item["conf"]
                    and start_support(launch["spec"])[0]):
                item["previous_nodes"] = placement
        except UNAVAILABLE:
            # The stop still has its own ownership checks. No proof means no restart offer.
            continue


def targets(plan):
    yield plan["spec_id"], "Requested", plan["model_id"]
    for item in plan["stopped"]:
        if item["conf"] != plan["spec_id"]:
            yield item["conf"], "Previous", item["name"]


def reference_width(plan):
    """Keep the same distinct spec prefixes in the inventory and the recovery choices."""
    from model_library.file_inventory import id_width
    return id_width(conf for conf, _, _ in targets(plan))


def unavailable(plan):
    width = reference_width(plan)
    return {"lines": [f"{role} · {model} [{conf[:width]}] · current state unknown"
                      for conf, role, model in targets(plan)], "eligible": []}


def started_containers(receipt, count):
    """Read the complete launch receipt in role order. A missing receipt cannot identify any logs."""
    if not receipt:
        return {}
    try:
        ids = [checked_id(item) for item in Path(receipt).read_text(encoding="utf-8").splitlines()]
    except (OSError, ValueError):
        return {}
    if len(ids) != count or len(set(ids)) != count:
        return {}
    roles = ["single"] if count == 1 else [str(i) for i in range(count)]
    return dict(zip(roles, ids))


def log_evidence(plan, ranks, machines):
    """Match observed containers to the requested recipe and ordered machines."""
    from scripts.container_runtime import PLAN_LABEL, PREFIX, SELECTED_SPEC_LABEL, SPEC_LABEL

    serving = plan.get("serving") or []
    roles = ["single"] if len(serving) == 1 else [str(i) for i in range(len(serving))]
    expected = dict(zip(roles, serving))
    nodes = {item["key"]: item["node_id"] for item in machines}
    launches, containers = set(), {}
    for rank in ranks:
        role = rank.get("rank")
        node = nodes.get(rank.get("node"))
        if not node or expected.pop(role, None) != node:
            return None
        labels = rank.get("labels") or {}
        required = {PREFIX + "conf": plan["spec_id"], PREFIX + "node-id": node,
                    PREFIX + "rank": role, PREFIX + "managed": "true",
                    PREFIX + "topology": plan["membership"]["id"],
                    SPEC_LABEL: plan.get("launch_settings", {}).get("effective_spec_id", plan["spec_id"]),
                    SELECTED_SPEC_LABEL: plan["spec_id"]}
        if not isinstance(labels, dict) or any(labels.get(k) != value for k, value in required.items()):
            return None
        launches.add(labels.get(PLAN_LABEL))
        containers[role] = checked_id(rank["container_id"])
    if len(launches) != 1 or len(set(containers.values())) != len(containers):
        return None
    return {"plan_id": launches.pop(), "containers": containers}


def inspection(plan, document, catalog, *, root=ROOT):
    """Require complete inventory for absence and an unoccupied placement for a retry."""
    check_inventory(document)
    if (type(document.get("schema_version")) is not int or document["schema_version"] != 1
            or document["worker"]["status"] not in ("ok", "unset")):
        raise ValueError("incomplete inventory")
    saved = plan["membership"]
    order = [node for node, _ in saved["members"]]
    machines = members(document, saved["id"], order)
    nodes = document["nodes"]
    if any(nodes[m["key"]].get("confirmed") is not True for m in machines):
        raise ValueError("unconfirmed machine")
    observed = {}
    logs = None
    managed = set()
    for machine in machines:
        for container in nodes[machine["key"]]["containers"]:
            if type(container.get("managed")) is not bool:
                raise ValueError("uncertain container ownership")
            if container["managed"]:
                key = machine["key"], checked_id(container["id"])
                if key in managed:
                    raise ValueError("duplicate container")
                managed.add(key)
    classified = set()
    for service in document["services"]:
        if service.get("ownership") != "managed":
            if service.get("conf") in {conf for conf, _, _ in targets(plan)}:
                raise ValueError("uncertain service ownership")
            continue
        conf = checked_id(service.get("conf"))
        if conf in observed or not service["ranks"]:
            raise ValueError("uncertain service identity")
        observed[conf] = service["state"]
        if conf == plan["spec_id"]:
            logs = log_evidence(plan, service["ranks"], machines)
        for rank in service["ranks"]:
            key = rank["node"], checked_id(rank["container_id"])
            if key in classified:
                raise ValueError("ambiguous container")
            classified.add(key)
    if managed != classified:
        raise ValueError("inventory does not account for every managed container")
    width = reference_width(plan)
    lines = [f"{role} · {model} [{conf[:width]}] · {observed.get(conf, 'no containers found')}"
             for conf, role, model in targets(plan)]
    occupied = {m["node_id"] for m in machines if any(key == m["key"] for key, _ in managed)}
    eligible = []

    def available(conf, placement):
        rows = [row for row in catalog if row.get("spec_id") == conf]
        if len(rows) != 1:
            return False
        row = rows[0]
        geometry = row.get("geometry")
        if row.get("serving_requirements", {}).get("placement", {}).get("saved_order_required") and placement != order:
            return False
        return (conf not in observed and placement and len(set(placement)) == len(placement)
                and set(placement) <= set(order) - occupied and isinstance(geometry, dict)
                and type(geometry.get("nodes")) is int and geometry["nodes"] == len(placement)
                and type(row.get("historical")) is bool and type(row.get("start_supported")) is bool
                and guided_recipe(row))

    if plan.get("engine") != "flare" and available(plan["spec_id"], plan["serving"]):
        eligible.append("memory")
    if plan["spec_id"] not in observed:
        for index, item in enumerate(plan["stopped"]):
            if item.get("restart") and same_site(item, root) and available(item["conf"], item.get("previous_nodes")):
                eligible.append(f"restart:{index}")
    return {"lines": lines, "eligible": eligible, "logs": logs}


def refresh(plan, current, catalog, *, started_ids=None, root=ROOT):
    """A missing inventory means unknown. A missing catalog prevents any retry."""
    try:
        entries = []
        if (isinstance(catalog, dict) and catalog.get("kind") == "pulsar-model-catalog"
                and type(catalog.get("schema_version")) is int and catalog["schema_version"] == 1
                and isinstance(catalog.get("entries"), list) and all(isinstance(row, dict) for row in catalog["entries"])):
            entries = catalog["entries"]
        report = inspection(plan, current, entries, root=root)
        logs = report["logs"]
        if logs:
            # One replacement must not hide the other roles of this attempt.
            original = started_containers(started_ids, len(plan["serving"]))
            kept = {role: cid for role, cid in original.items() if logs["containers"].get(role) == cid}
            report["logs"] = {**logs, "containers": kept} if kept else None
        return report
    except UNAVAILABLE:
        return unavailable(plan)
