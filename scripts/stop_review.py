"""Private TUI stop scope. Both the question and the locked stop use this projection."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys

from model_library.catalog_menu import STOP_KEEPS
from model_library.file_inventory import id_width
from model_library.state import Store, checked_id
from scripts.container_runtime import PLAN_LABEL, PREFIX, SELECTED_SPEC_LABEL, SPEC_LABEL
from scripts.inventory_menu import SPEC_ID, failed_probe_summary, launch_label, rank_order
from scripts.service_state import recorded_bindings, recorded_ownership
from scripts.service_status import StatusError, check_inventory


class Refusal(ValueError):
    """The observation cannot authorize a stop."""


def require(condition, reason):
    if not condition:
        raise Refusal(reason)


def display(value):
    return " ".join("".join(c for c in str(value) if c.isprintable()).split())


def members(inventory, topology_id, node_ids):
    """Require a response from every saved machine, including idle machines."""
    require(topology_id and inventory.get("topology_id") == topology_id, "the saved cluster changed")
    found = {}
    for name, node in inventory["nodes"].items():
        if not node.get("confirmed") and not node.get("node_id"):
            continue  # The unused worker slot on a single machine.
        index = node.get("topology_index")
        require(node.get("confirmed") is True and type(index) is int and 0 <= index < len(node_ids)
                and node_ids[index] == node.get("node_id") and index not in found,
                "the inventory and saved machine order differ")
        host = display(node.get("hostname") or name)
        require(node.get("probe_status") == "ok" and isinstance(node.get("containers"), list),
                f"could not check containers on {host}. Check cluster health and refresh the service list")
        found[index] = dict(index=index, node_id=node_ids[index], key=name, host=host)
    require(node_ids and len(set(node_ids)) == len(node_ids) == len(found),
            "the inventory does not cover the saved cluster")
    return [found[i] for i in range(len(node_ids))]


def partial_placement(service, ranks, inventory, machines, record):
    """Prove absence on the missing roles only after every saved machine answered."""
    expected = service.get("expected_ranks")
    observed = [row["rank"] for row in ranks]
    size = service.get("expected_nodes")
    require(service.get("complete") is False and service.get("state") in ("partial", "degraded")
            and service.get("observability") == "partial" and type(size) is int
            and 0 < len(ranks) < size <= len(machines) and expected == [str(i) for i in range(size)]
            and observed == service.get("observed_ranks") and len(set(observed)) == len(observed)
            and set(observed) < set(expected), "the remaining service roles are ambiguous")
    # Inventory uses the recorded placement when available, otherwise saved order.
    order = [m["node_id"] for m in sorted(machines.values(), key=lambda m: m["index"])]
    placement = record["node_ids"] if record else order[:size]
    require(len(placement) == len(set(placement)) == size and set(placement) <= set(order),
            "the service placement is unknown")
    keys = {m["node_id"]: m["key"] for m in machines.values()}
    remote = {str(i): keys[node] for i, node in enumerate(placement) if keys[node] != "head"}
    probes = service.get("required_remote_probes")
    require(isinstance(probes, list) and len(probes) == len(remote)
            and all(probe.get("status") == "ok" for probe in probes)
            and {probe["rank"]: probe["node"] for probe in probes} == remote
            and all(row["node"] == row.get("expected_node") == keys[placement[int(row["rank"])]]
                    for row in ranks), "could not verify the remaining containers and missing roles")
    # A container omitted from the service summary is not evidence of absence.
    # A spec outside the catalog has no profile name. Its saved launch
    # or the unanimously observed names must still match the machine rows.
    name = service.get("container_name")
    if name is None:
        name = record["container_name"] if record else ranks[0]["container_name"]
    found = [(node, row["id"]) for node in machines for row in inventory["nodes"][node]["containers"]
             if row.get("name") == name]
    require(name and all(row["container_name"] == name for row in ranks)
            and sorted(found) == sorted((row["node"], row["container_id"]) for row in ranks),
            "the remaining service containers do not match the machine inventory")
    return placement


def stop_candidate(service):
    """Stop all must account for every claim of Pulsar management, including disputed ones."""
    return service.get("ownership") in ("managed", "mismatch") or any(
        (r.get("labels") or {}).get(PREFIX + "managed") == "true" for r in service["ranks"])


def confirmed_owner(service):
    return service.get("ownership") == "managed" and service.get("safe_to_stop") is True


def separate_launches(service):
    """Inventory groups independent one-machine launches by recipe.
    Never split a distributed service or two claims on one machine."""
    ranks = service.get("ranks") or []
    if (len(ranks) < 2 or not confirmed_owner(service) or type(service.get("expected_nodes")) is not int
            or service["expected_nodes"] != 1 or service.get("expected_ranks") != ["single"]
            or service.get("observability") != "degraded" or service.get("state") != "degraded"):
        return False
    conf = service.get("conf")
    if not isinstance(conf, str) or not SPEC_ID.fullmatch(conf) or service.get("selected_spec_id") != conf:
        return False
    nodes, plans, containers, effective_ids = set(), set(), set(), set()
    for rank in ranks:
        labels = rank.get("labels") or {}
        node, plan = rank.get("node"), labels.get(PLAN_LABEL)
        cid, effective = rank.get("container_id"), labels.get(SPEC_LABEL)
        if (not confirmed_owner(rank) or rank.get("rank") != "single" or labels.get(PREFIX + "world-size") != "1"
                or labels.get(PREFIX + "rank") != "single" or not isinstance(node, str) or node in nodes
                or labels.get(SELECTED_SPEC_LABEL) != conf or labels.get(PREFIX + "conf") != conf
                or any(not isinstance(value, str) or not SPEC_ID.fullmatch(value) for value in (cid, effective, plan))
                or plan in plans or cid in containers
                or type(rank.get("running")) is not bool or rank.get("stale") is not (not rank["running"])):
            return False
        nodes.add(node)
        plans.add(plan)
        containers.add(cid)
        effective_ids.add(effective)
    # The classifier reports null only when the individual labels disagree
    # or are missing. Missing labels were ruled out above.
    effective = next(iter(effective_ids)) if len(effective_ids) == 1 else None
    return ("spec_id" in service and service["spec_id"] == effective
            and "matches_selected_spec" in service
            and service["matches_selected_spec"] is (None if effective is None else effective == conf))


def service_scope(service, inventory, machines, records, action, *, instance=None):
    conf = checked_id(service["conf"])
    ranks = sorted(service["ranks"], key=rank_order)
    if not confirmed_owner(service):
        # An exited trial can have a valid recorded placement that the
        # ordinary inventory cannot prove. Never substitute a direct stop.
        plans = {(r.get("labels") or {}).get(PLAN_LABEL) for r in ranks}
        if any(row.get("guarded") and row["selected_spec_id"] == conf == service.get("selected_spec_id")
               and row["spec_id"] == service.get("spec_id") and row["topology_id"] == inventory["topology_id"]
               and plans == {row["plan_id"]} for row in records):
            raise Refusal(f"check the recorded guarded trial for [{conf[:12]}]. After its controller exits, "
                          "./pulsar stop SPEC removes the remaining containers without asking")
        raise Refusal(f"could not prove ownership of service [{conf[:12]}]. Check Detailed inventory")
    # An independent launch has one complete role. Only its grouping
    # under the same recipe caused the duplicate role in the inventory.
    if instance is not None:
        require(action in ("stop", "stop-all") and separate_launches(service) and instance in ranks,
                "cannot select an independent launch on that machine")
        ranks = [instance]
    elif len(ranks) > 1 and all(rank.get("rank") == "single" for rank in ranks):
        if action in ("stop", "stop-all"):
            raise Refusal("cannot distinguish these launches. Check the machines and launch IDs in Detailed inventory")
        raise Refusal("this recipe has several launches. Review them separately in Running services")
    # Mixed running and exited containers are degraded even when every
    # role is present. Missing roles still need proof of absence.
    degraded = instance is None and service.get("state") == "degraded"
    if degraded:
        require(all(type(r.get("running")) is bool and r.get("stale") is (not r["running"]) for r in ranks)
                and {r["running"] for r in ranks} == {True, False},
                "the degraded service has inconsistent container states")
    partial = service.get("state") == "partial" or (degraded and service.get("observability") == "partial")
    if not partial and instance is None:
        roles = ["single"] if len(ranks) == 1 else [str(i) for i in range(len(ranks))]
        require(ranks and service.get("complete") is True
                and service.get("observability") == ("degraded" if degraded else "complete")
                and [row.get("rank") for row in ranks] == roles == service.get("expected_ranks"),
                f"service [{conf[:12]}] has missing or ambiguous roles")
    containers = []
    for rank in ranks:
        machine = machines.get(rank.get("node"))
        labels = rank.get("labels") or {}
        require(machine and rank.get("safe_to_stop") is True and rank.get("ownership") == "managed"
                and labels.get(PREFIX + "managed") == "true" and labels.get(PREFIX + "conf") == conf
                and labels.get(PREFIX + "rank") == rank["rank"]
                and labels.get(PREFIX + "node-id") == machine["node_id"]
                and labels.get(PREFIX + "topology") == inventory["topology_id"],
                f"cannot verify the placement of service [{conf[:12]}]")
        cid = checked_id(rank.get("container_id"))
        rows = inventory["nodes"][machine["key"]]["containers"]
        require(sum(row.get("id") == cid and row.get("managed") is True for row in rows) == 1,
                f"container identity is ambiguous on {machine['host']}")
        containers.append(dict(role=rank["rank"], position=machine["index"], id=cid,
                               name=rank["container_name"], status=rank["status"], labels=labels))
    placement = [machines[r["node"]]["node_id"] for r in ranks]
    require(len(set(placement)) == len(placement), "more than one role uses the same machine")
    # Older containers can lack launch labels. A complete container ID on
    # each proven machine still distinguishes a replacement under the spec.
    def uniform(key):
        values = {row["labels"].get(key) for row in containers}
        require(len(values) == 1, f"service [{conf[:12]}] has conflicting launch labels")
        value = values.pop()
        return checked_id(value) if value is not None else None

    selected, effective, plan = uniform(SELECTED_SPEC_LABEL), uniform(SPEC_LABEL), uniform(PLAN_LABEL)
    # Only the observed launch label identifies a record this stop may retire.
    active = [row for row in records if plan and row["plan_id"] == plan]
    expected = service.get("spec_id")
    if instance is not None and expected is None:
        # Independent launches can use distinct overrides. Each must match
        # its own active record, including the placement checks below.
        require(len(active) == 1, "cannot verify each machine's modified recipe against its launch record")
        expected = active[0]["spec_id"]
    require(selected == service.get("selected_spec_id") and effective == expected
            and ((selected is None and effective is None and plan is None)
                 or (selected == conf and effective)), "the selected and effective recipes cannot be verified")
    flare = any(c["name"].startswith("flare-cluster-") or c["labels"].get(PREFIX + "engine") == "flare"
                for c in containers)
    if flare:
        require(active and active[0]["container_name"].startswith("flare-cluster-"),
                "Flare requires its active launch record")
        order = [m["node_id"] for m in sorted(machines.values(), key=lambda m: m["index"])]
        require(len({c["id"] for c in containers}) == len(containers) and all(
            recorded_ownership(c, position=c["position"], topology_id=inventory["topology_id"],
                               node_ids=order, bindings=active) == (True, "") for c in containers),
            "the saved launch record and observed Flare containers differ")
        if action == "restart":
            # Restart replays the recorded settings. Its separate Stop must
            # still see every original role and the recorded port.
            port = ranks[0].get("observed_api_port")
            require(service.get("state") == "running" and service.get("complete") is True
                    and service.get("observability") == "complete" and placement == order
                    and service.get("observed_ranks") == ["0", "1", "2", "3"]
                    and type(service.get("expected_nodes")) is int and service["expected_nodes"] == 4
                    and service.get("matches_selected_spec") is (effective == conf)
                    and all(r.get("running") is True and r.get("stale") is False for r in ranks)
                    and type(port) is int and port == active[0].get("port"),
                    "Restart requires all four running Flare containers and the recorded API port")
    elif action == "restart":
        require(effective == conf, "ordinary Start cannot reproduce this service")
    if partial:
        placement = partial_placement(service, ranks, inventory, machines, active[0] if active else None)
    if active:
        record = active[0]
        require(len(active) == 1 and record["selected_spec_id"] == selected
                and record["spec_id"] == effective and record["node_ids"] == placement
                and record["topology_id"] == inventory["topology_id"]
                and all(c["name"] == record["container_name"] for c in containers),
                "the saved launch record and observed service differ")
    return dict(conf=conf, effective=effective, served=display(service.get("served_name") or "service"),
                record=active[0] if active else None, containers=containers, placement=placement,
                independent=instance is not None)


def scope(inventory, topology_id, node_ids, records, action, specs):
    """Keep role order, ignore inventory order and exclude volatile measurements."""
    require(isinstance(inventory, dict) and type(inventory.get("schema_version")) is int
            and inventory["schema_version"] == 1,
            "cannot read the inventory")
    check_inventory(inventory)
    machines = members(inventory, topology_id, node_ids)
    require(not failed_probe_summary(inventory), "the inventory is incomplete. Check cluster health and refresh services")
    by_name = {m["key"]: m for m in machines}
    global_stop = action == "stop-all"
    wanted = {checked_id(spec) for spec in specs}
    require(len(wanted) == len(specs) and (global_stop == (not wanted)), "no unambiguous service selection")
    targets = {}
    for service in inventory["services"]:
        conf = service.get("conf")
        if global_stop:
            if not stop_candidate(service):
                continue
        elif conf not in wanted:
            continue
        require(conf not in targets, "more than one service has the selected identity")
        if action in ("stop", "stop-all") and separate_launches(service):
            copies = [service_scope(service, inventory, by_name, records, action, instance=rank)
                      for rank in service["ranks"]]
            targets[conf] = sorted(copies, key=lambda copy: copy["containers"][0]["position"])
        else:
            targets[conf] = [service_scope(service, inventory, by_name, records, action)]
    require(targets and (global_stop or targets.keys() == wanted), "a requested service was not observed")
    require(action != "stop" or len(targets) == 1, "select one service")
    services = [target for key in sorted(targets) for target in targets[key]]
    seen = [(r["position"], r["id"]) for s in services for r in s["containers"]]
    require(len(seen) == len(set(seen)), "ambiguous service container")
    if global_stop:
        observed = {(m["index"], row["id"]) for m in machines
                    for row in inventory["nodes"][m["key"]]["containers"] if row.get("managed")}
        require(observed == set(seen), "the service list does not cover all managed containers")
    return dict(action=action, topology_id=topology_id, machines=machines, services=services)


def planned_scope(inventory, original, topology_id, node_ids, records, action, specs):
    """A serving plan cannot inherit approval for a replacement or new conflict."""
    def observe(document):
        result = scope(document, topology_id, node_ids, records, action, specs)
        if action == "stop":
            # Keep every observed launch of the chosen recipe for the machine picker.
            return result
        # Keep the sequence on screen. Switch stops the previous service last.
        by_conf = {service["conf"]: service for service in result["services"]}
        require(specs and set(by_conf) == set(specs), "the plan has no explicit service selection")
        result["services"] = [by_conf[conf] for conf in specs]
        # The plan used the other services to decide which steps and
        # placements were possible. Never silently add one to this stop.
        result["managed"] = sorted((member["index"], checked_id(row["id"]))
                                   for member in result["machines"]
                                   for row in document["nodes"][member["key"]]["containers"]
                                   if row.get("managed"))
        return result

    current = observe(inventory)
    require(current == observe(original), "services or machines changed since the plan was built")
    return current


def check_mounts(review, document):
    """Bind the stop to the containers that blocked this file operation."""
    require(review["action"] == "blocker" and len(review["services"]) == 1, "expected one blocking service")
    plan = document.get("plan", document)
    require(plan.get("eligible") is False, "the file operation is no longer blocked")
    target = review["services"][0]
    observed = {(review["machines"][c["position"]]["node_id"], c["id"]) for c in target["containers"]}
    expected = set()
    for item in plan["blocker_details"]:
        container = item.get("container") or {}
        if container.get("spec_id") != target["conf"]:
            continue
        require(item.get("code") == "container-reference" and not container.get("earlier_cluster"),
                "the file plan cannot identify a current container")
        expected.add((item["node_id"], checked_id(container["id"])))
    require(expected and expected <= observed, "the containers blocking the file operation changed")
    review["mounts"] = sorted(expected)


def fingerprint(review):
    return hashlib.sha256(json.dumps(review, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def machine_name(review, position):
    machine = review["machines"][position]
    host = machine["host"]
    if sum(row["host"] == host for row in review["machines"]) > 1:
        return f"{host} [{display(machine['node_id'])}]"
    return host


def target_machines(review, target):
    if target["independent"]:
        container, = target["containers"]
        return launch_label(machine_name(review, container["position"]), container["status"])
    return ", ".join(machine_name(review, row["position"]) for row in target["containers"])


def preview_width(inventory):
    """Distinguish all observed recipes before filtering to one service or machine."""
    ids = [service.get("conf") for service in inventory["services"]]
    # Independent launches can have no common effective ID in the service row.
    ids.extend(rank["labels"].get(SPEC_LABEL) for service in inventory["services"]
               for rank in service["ranks"] if isinstance(rank.get("labels"), dict))
    return id_width(value for value in ids if isinstance(value, str) and SPEC_ID.fullmatch(value))


def question(review, width=None):
    if width is None:
        width = id_width(value for target in review["services"]
                         for value in (target["conf"], target["effective"]) if value)
    names = []
    for target in review["services"]:
        where = target_machines(review, target)
        name = f"{target['served']} [{target['conf'][:width]}]"
        if target["effective"] and target["effective"] != target["conf"]:
            name += f" (modified recipe [{target['effective'][:width]}])"
        remaining, expected = len(target["containers"]), len(target["placement"])
        if remaining < expected:
            name += f" ({remaining} of {expected} containers left)"
        names.append(f"{name} on {where}")
    scope_text = "all Pulsar services" if review["action"] == "stop-all" else (
        "the selected service" if len(names) == 1 else "the selected services")
    return (f"Stop {scope_text} and remove the containers of " + "; ".join(names)
            + f"? {STOP_KEEPS} Other containers and evidence stay.")


def selections(review):
    """An individual Stop can approve only one machine when a recipe runs independently on several."""
    if review["action"] == "stop" and len(review["services"]) > 1:
        return [dict(review, services=[target], selected_machine=target["placement"][0])
                for target in review["services"]]
    return [review]


def steps(review, approved, *, targets_fd=None):
    """Bind each engine's stop procedure to the reviewed container IDs."""
    matches = [option for option in selections(review) if fingerprint(option) == approved]
    require(len(matches) == 1, "the reviewed services or machines changed")
    review = matches[0]
    if targets_fd is not None:
        # Only the matched option identifies an individual machine. A group
        # with different specs has no single spec ID for the change log.
        specs = {target["conf"] for target in review["services"]}
        nodes = list(dict.fromkeys(node for target in review["services"] for node in target["placement"]))
        receipt = json.dumps([next(iter(specs)) if len(specs) == 1 else None, nodes]).encode()
        try:
            os.write(targets_fd, receipt)
        except OSError:
            print("Warning: Stop could not report its targets to the controller.", file=sys.stderr)
    for target in review["services"]:
        record = target["record"]
        if record and record["container_name"].startswith("flare-cluster-"):
            # Check every target before the first removal. The recorded stop
            # then checks all ranks again, including any reviewed as absent.
            ids = {}
            for rank in target["containers"]:
                print("check", rank["position"], rank["id"], target["conf"], sep="\t")
                ids[rank["role"]] = rank["id"]
            reviewed = ",".join(ids.get(str(i), "") for i in range(len(record["node_ids"])))
            print("stop-flare", len(ids), record["plan_id"], target["conf"], reviewed, sep="\t")
            continue
        for rank in reversed(target["containers"]):
            print("remove", rank["position"], rank["id"], target["conf"], sep="\t")
        if target["record"]:
            print("retire", "-", target["record"]["plan_id"], target["conf"], sep="\t")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-root", required=True)
    parser.add_argument("--topology")
    parser.add_argument("--node", action="append", default=[])
    parser.add_argument("--approved")
    parser.add_argument("--targets-fd", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--discovery", help="the change selected for a membership save")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--reference", help="the inventory used to select the service or build the plan")
    source.add_argument("--blocked-plan", help="the file plan that identified a blocking service")
    parser.add_argument("action", choices=("stop", "stop-all", "restart", "switch", "blocker", "membership"))
    parser.add_argument("spec", nargs="*")
    args = parser.parse_args()
    store = Store(args.state_root)
    try:
        inventory = json.load(sys.stdin)
        # A broken plan for an unrelated service cannot contribute
        # evidence to an individual stop. Group stops check all records.
        if args.action == "stop" and len(args.spec) == 1:
            spec = checked_id(args.spec[0])
            observed = {(rank.get("labels") or {}).get(PLAN_LABEL)
                        for service in inventory["services"] if service.get("conf") == spec
                        for rank in service["ranks"]}
            records = recorded_bindings(store, selected_spec_id=spec, observed_plan_ids=observed)
        else:
            records = recorded_bindings(store)
        inputs = args.topology, args.node, records, args.action, args.spec
        if args.reference:
            with open(args.reference, encoding="utf-8") as stream:
                review = planned_scope(inventory, json.load(stream), *inputs)
        else:
            review = scope(inventory, *inputs)
            if args.blocked_plan:
                with open(args.blocked_plan, encoding="utf-8") as stream:
                    check_mounts(review, json.load(stream))
        if args.action == "membership":
            from scripts import saved_observations as saved
            require(args.reference and args.discovery, "review the cluster change first")
            try:
                saved.reviewed_discovery(saved.ROOT, args.topology, args.discovery)
            except (OSError, ValueError) as exc:
                raise Refusal("the cluster change could not be confirmed. Review it again") from exc
            review["discovery"] = args.discovery
        if args.approved is None:
            width = preview_width(inventory)
            options = selections(review)
            if len(options) == 1:
                print(fingerprint(review))
                print(question(review, width))
            else:
                print("machines", review["services"][0]["conf"][:width], sep="\t")
                for option in options:
                    machine = target_machines(option, option["services"][0])
                    print(fingerprint(option), option["selected_machine"], machine, question(option, width), sep="\t")
        else:
            steps(review, args.approved, targets_fd=args.targets_fd)
        return 0
    except Refusal as exc:
        print(f"Stop refused. {exc}.", file=sys.stderr)
    except (OSError, ValueError, AttributeError, TypeError, KeyError, StatusError):
        print("Stop refused. Check the inventory and saved launch records.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
