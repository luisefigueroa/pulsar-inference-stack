"""Recovery evidence for a guided Start. No action here starts or stops a service."""
from __future__ import annotations

from model_library.catalog import start_support
from model_library.catalog_menu import guided_recipe
from model_library.state import checked_id
from scripts.service_status import StatusError, check_inventory
from scripts.service_verification import identify
from scripts.stop_review import members

UNAVAILABLE = (AttributeError, KeyError, TypeError, ValueError, OSError, StatusError)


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


def inspection(plan, document, catalog):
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
        return (conf not in observed and placement and len(set(placement)) == len(placement)
                and set(placement) <= set(order) - occupied and isinstance(geometry, dict)
                and type(geometry.get("nodes")) is int and geometry["nodes"] == len(placement)
                and type(row.get("historical")) is bool and type(row.get("start_supported")) is bool
                and guided_recipe(row))

    if available(plan["spec_id"], plan["serving"]):
        eligible.append("memory")
    if plan["spec_id"] not in observed:
        for index, item in enumerate(plan["stopped"]):
            if item.get("restart") and available(item["conf"], item.get("previous_nodes")):
                eligible.append(f"restart:{index}")
    return {"lines": lines, "eligible": eligible}


def refresh(plan, current, catalog):
    """A missing inventory means unknown. A missing catalog prevents any retry."""
    try:
        entries = []
        if (isinstance(catalog, dict) and catalog.get("kind") == "pulsar-model-catalog"
                and type(catalog.get("schema_version")) is int and catalog["schema_version"] == 1
                and isinstance(catalog.get("entries"), list) and all(isinstance(row, dict) for row in catalog["entries"])):
            entries = catalog["entries"]
        return inspection(plan, current, entries)
    except UNAVAILABLE:
        return unavailable(plan)
