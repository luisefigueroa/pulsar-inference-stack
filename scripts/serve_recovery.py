"""Recovery evidence for a guided Start. No action here starts or stops a service."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time

from model_library.catalog import start_support
from model_library.catalog_menu import guided_recipe
from model_library.state import Store, checked_id
from scripts.service_status import StatusError, check_inventory
from scripts.service_verification import identify
from scripts.stop_review import members

ROOT = Path(__file__).resolve().parents[1]
UNAVAILABLE = (AttributeError, KeyError, TypeError, ValueError, OSError, StatusError)


def restart_blocker(row, root, inventory, *, target=None):
    """Inventory can disprove a match. Executable plans also need the saved launch."""
    if not row.get("serving_requirements", {}).get("mutable_controls"):
        if row.get("serving_requirements", {}).get("engine") == "flare" and root is not None:
            return "Refresh the catalog to verify Flare settings before Restart."
        return None
    from scripts.inventory_menu import observed_api_port
    from scripts.launch_review import site_digest, site_entry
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
        launch, ids = identify(root, row["spec_id"], inventory)
        if row["serving_requirements"].get("engine") == "flare":
            if any(item.get("id") not in ids and item.get("running") is True
                   for node in inventory["nodes"].values() for item in node["containers"]):
                return "Another container is running on the Flare ring. Check Running services."
            replay = flare_replay(root, launch, ids)
            if target is not None:
                target.update(replay)
            return None
        entry = site_entry(launch["selected_spec"], root)
        if not launch["matches_selected_spec"]:
            return "Restart cannot replay a modified recipe. Review a fresh Serve instead."
        if any(launch[key] != entry[key] for key in ("port", "served_name")):
            return changed
        if target is not None:
            target["restart_site"] = site_digest(launch["selected_spec"], entry)
    except UNAVAILABLE:
        if row.get("serving_requirements", {}).get("engine") == "flare":
            return "Restart cannot verify the recorded Flare launch. Check the service and catalog."
        return "Restart cannot verify the recorded port and served name. Review a fresh Serve instead."
    return None


def _store(root):
    return Store(os.environ.get("PULSAR_MODEL_LIBRARY_DIR") or root / ".model-library")


def flare_replay(root, launch, ids):
    """Recover typed edits from an immutable plan. Never replay saved command text."""
    from release_spec import launch_settings, flare_requirements
    from scripts import container_runtime, launch_review, release_consumer

    container_runtime.validate_plan(launch)
    if (not container_runtime.is_flare_plan(launch) or launch["lifecycle_action"] != "start"
            or launch["flare_dir"] != flare_requirements.site_directory(os.environ.get("PULSAR_FLARE_DIR"))):
        raise ValueError("The recorded Flare deployment changed.")
    selected = release_consumer.load_release(root, launch["selected_spec_id"])
    entry = launch_review.site_entry(selected, root)
    doc = {"kind": launch_settings.KIND, "schema_version": launch_settings.SCHEMA_VERSION,
           "selected_spec_id": selected["spec_id"],
           "settings": {**launch_settings.defaults(launch["spec"]), "api_port": launch["port"]}}
    order = [row["node_id"] for row in launch["ranks"]]
    effective, bound, review = launch_review.review_profile(
        selected, doc, entry, launch["topology_id"], order, launch["master_port"])
    if (any(current[k] != recorded[k] for current, recorded in
            ((selected, launch["selected_spec"]), (effective, launch["spec"]))
            for k in ("spec_id", "recipe", "source"))
            or any(bound[k] != launch[k] for k in ("served_name", "port"))):
        raise ValueError("The selected or effective Flare recipe changed.")
    container_runtime.check_launch_policy(selected, effective)
    return {"engine": "flare", "restart_site": launch_review.site_digest(selected, entry), "launch_settings": review,
            "flare_replay": {"plan_id": launch["plan_id"], "service_id": launch["service_id"],
                             "containers": ids, "settings": doc}}


def _restart_command(item):
    return ["./pulsar", "start", checked_id(item["conf"]), "--settings-file", item["settings_file"],
            "--settings-id", checked_id(item["launch_settings"]["settings_id"])]


def materialize_restarts(plan, output):
    """Keep typed settings in the menu's private, temporary plan directory through recovery."""
    if plan["blocked"]:
        return
    for item in plan["stopped"]:
        if not item.get("flare_replay") or not item.get("restart"):
            continue
        with tempfile.NamedTemporaryFile(mode="w", dir=Path(output).absolute().parent,
                                         prefix="restart-", suffix=".json", delete=False) as settings:
            json.dump(item["flare_replay"]["settings"], settings)
            item["settings_file"] = settings.name
        item["restart"] = _restart_command(item)
        item["restart_shown"] = f"Restart [{item['conf'][:12]}] with the reviewed Flare settings"
        if plan.get("restart"):
            plan.update(settings_file=item["settings_file"], pending_checks=["GPU availability", "memory", "ports"])
            plan["steps"][-1].update(command=item["restart"], shown=item["restart_shown"])


def _verified_replay(item, root):
    from scripts import launch_review
    replay = item["flare_replay"]
    launch = _store(root).get("service-plans", checked_id(replay["plan_id"]))
    expected = flare_replay(root, launch, replay["containers"])
    if (any(item[key] != value for key, value in expected.items())
            or launch["selected_spec_id"] != (item.get("conf") or item["spec_id"])
            or launch_review.load_settings(item["settings_file"]) != replay["settings"]
            or ("conf" in item and item["restart"] != _restart_command(item))):
        raise ValueError("The Flare restart settings changed.")
    return launch


def same_site(item, root):
    """Check the reviewed site again even after Stop retires the launch record."""
    if "flare_replay" in item:
        try:
            _verified_replay(item, root)
            return True
        except UNAVAILABLE:
            return False
    if item.get("engine") == "flare" and item.get("restart"):
        return False
    if "restart_site" not in item:
        return not ("conf" in item and item.get("launch_settings"))
    from scripts.launch_review import site_digest, site_entry
    from scripts.release_consumer import load_release
    try:
        selected = load_release(root, item.get("conf") or item["spec_id"])
        if "conf" in item and "engine" in selected["recipe"]:
            return False
        return site_digest(selected, site_entry(selected, root)) == item["restart_site"]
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


def verify_restart(plan, observation, root):
    """The running service may occupy its own resources until the separate reviewed Stop."""
    from scripts.service_state import locate
    from scripts.service_verification import confirm_observation
    launch = _verified_replay(plan, root)
    if (not plan.get("restart") or launch != locate(_store(root), service_id=launch["service_id"])
            or launch["topology_id"] != plan["membership"]["id"]
            or [r["node_id"] for r in launch["ranks"]] != plan["serving"]):
        raise ValueError("The recorded Flare service changed. Review Restart again.")
    confirm_observation(launch, observation, plan["flare_replay"]["containers"])
    return launch["plan_id"]


def wait_for_restart_ports(plan, root, writer):
    """After the reviewed Stop, wait only for Flare's rank-zero sockets in TIME_WAIT."""
    from scripts.flare_node import tcp_port_state

    if not plan.get("restart") or not plan.get("flare_replay"):
        raise ValueError("Review the Flare restart again.")
    launch = _verified_replay(plan, root)
    ports = (launch["port"], launch["master_port"])
    # A Flare replay always places rank zero on this machine. Check both ports
    # again on every poll. Start must still perform all its own admission checks.
    timeout = 75
    deadline = time.monotonic() + timeout
    announced = False
    while True:
        closing = []
        for port in ports:
            state = tcp_port_state(port)
            if state == "closing":
                closing.append(str(port))
            elif state == "busy":
                raise ValueError(f"Port {port} is in use.")
            elif state != "free":
                raise ValueError(f"Cannot check port {port}.")
        if not closing:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError(f"Timed out waiting for port {closing[0]}.")
        if not announced:
            target = "port " if len(closing) == 1 else "ports "
            writer.emit(f"Waiting up to {timeout} seconds for Flare connections to close on {target}" +
                        " and ".join(closing) + ".")
            announced = True
        time.sleep(min(1, remaining))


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
    replay = plan.get("flare_replay")
    if replay and (not plan.get("restart") or rc != 1):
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
    remaining = set()
    if replay:
        from release_spec.flare_requirements import RENDEZVOUS_PORT
        remaining = {selection["resolved"]["api_port"], RENDEZVOUS_PORT}
    for item in error["details"]:
        if (not isinstance(item, dict) or item.get("field") != "blocker" or item.get("stage") != "check"
                or not isinstance(item.get("blocker"), str) or item["blocker"] not in conflicts):
            raise ValueError(refused)
        if replay:
            if item["blocker"] == "service_exists":
                continue
            # Start probes exactly these two ports. A fresh full observation
            # must prove the running launch before we defer either check.
            if item["blocker"] != "port_in_use" or item.get("node_id") != plan["serving"][0]:
                raise ValueError(refused)
            port = item.get("port")
            if type(port) is not int or port not in remaining:
                raise ValueError(refused)
            remaining.remove(port)
            continue
        if selection and item["blocker"] == "port_in_use":
            raise ValueError("A port is busy. Review the launch before stopping any service.")
        if (item["blocker"] == "port_in_use" and not plan.get("restart")
                and item not in plan.get("port_conflicts", [])):
            raise ValueError("A port conflict changed. Review the plan again before stopping a service.")
    if replay:
        checks = error.get("checks")
        busy = 2 - len(remaining)
        if (len(error["details"]) != 1 + busy or not isinstance(checks, list)
                or not all(isinstance(check, dict) for check in checks)
                or [c.get("outcome") for c in checks if c.get("id") == "port"] != (["fail"] * busy or ["pass"])):
            raise ValueError(refused)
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
        return "verify-flare" if replay else "weights"
    return "ready"


def previous_launches(root, plan, inventory):
    """Preserve the roles of verified, reproducible launches before Stop retires their records."""
    for item in plan["stopped"]:
        if not item.get("restart"):
            continue
        try:
            launch, _ = identify(root, item["conf"], inventory)
            placement = [rank["node_id"] for rank in launch["ranks"]]
            if item.get("flare_replay"):
                if launch["plan_id"] != item["flare_replay"]["plan_id"]:
                    continue
            elif not launch["matches_selected_spec"] or launch["spec_id"] != item["conf"]:
                continue
            if start_support(launch["spec"])[0]:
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
            if (item.get("restart") and same_site(item, root) and available(item["conf"], item.get("previous_nodes"))
                    and ("flare_replay" not in item or _store(root).get("services", item["flare_replay"]["service_id"]) is None)):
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
