"""The recorded service's connection instructions and independent API health check."""
from __future__ import annotations

import argparse
import ipaddress
import json
from pathlib import Path

from scripts import connect_card, service_status
from scripts.container_runtime import is_flare_plan
from scripts.inventory_menu import rank_order
from scripts.service_verification import Unverified, identify
from scripts.terminal_format import TerminalWriter


def connection(root, conf, document):
    """Use the observed API port only when the launch plan confirms the same endpoint."""
    plan, containers = identify(root, conf, document)
    service = next(item for item in document["services"] if item.get("conf") == conf)
    rank = min(service["ranks"], key=rank_order)
    node = document["nodes"][rank["node"]]
    port = rank.get("observed_api_port")
    if type(port) is not int or not 1 <= port <= 65535 or port != plan["port"]:
        raise Unverified("The running API port is missing or differs from the recorded port.")
    address = ipaddress.ip_address(plan["ranks"][0]["control_ip"])
    if (node.get("local") is not (node["topology_index"] == 0)
            or node.get("control_ip") != str(plan["ranks"][0]["control_ip"])
            or address.is_multicast or address.is_unspecified or (not node["local"] and address.is_loopback)):
        raise Unverified("The API machine address is unavailable or conflicts with the recorded address.")
    flare = is_flare_plan(plan)
    if flare:
        # Flare binds the control address even when rank zero is local.
        from scripts.flare_api import endpoint
        url = endpoint(plan)
    else:
        url = service_status.inventory_api_url(service, document["nodes"])
    if (not url or type(plan.get("api_auth")) is not bool or not plan["served_name"].isprintable()
            or not plan["served_name"].strip()):
        raise Unverified("The launch record does not establish the endpoint, model name and API key requirement.")
    return {"api_url": url, "api_auth": plan["api_auth"], "served_name": plan["served_name"],
            **({"engine": "flare"} if flare else {}),
            "plan_id": plan["plan_id"], "container_ids": containers}


def current(root, conf, selected, inventory):
    live = connection(root, conf, inventory)
    if live != selected:
        raise Unverified("The service changed. Refresh service information before you continue.")
    return live


def check_health(root, conf, selected, inventory):
    endpoint = current(root, conf, selected, inventory)
    # Flare requires its own key for completions. Its health route is public.
    authenticate = endpoint["api_auth"] and endpoint.get("engine") != "flare"
    healthy = service_status.health(endpoint["api_url"], authenticate=authenticate)
    return {"endpoint": endpoint, "healthy": healthy}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--inventory", type=Path, required=True)
    parser.add_argument("--conf", required=True)
    parser.add_argument("action", choices=("request", "health", "report"))
    parser.add_argument("--selected", type=Path)
    parser.add_argument("--result", type=Path)
    parser.add_argument("--status", type=Path)
    args = parser.parse_args()
    out = TerminalWriter()
    try:
        inventory = json.loads(args.inventory.read_text())
        if args.action != "report":
            selected = connection(args.repo_root, args.conf, json.loads(args.selected.read_text()))
            if args.action == "request":
                return connect_card.display(current(args.repo_root, args.conf, selected, inventory))
            result = check_health(args.repo_root, args.conf, selected, inventory)
            args.result.write_text(json.dumps(result))
            return 0
        result = json.loads(args.result.read_text())
        current(args.repo_root, args.conf, result["endpoint"], inventory)
        if type(result.get("healthy")) is not bool:
            raise Unverified("The API check returned no result. Refresh service information.")
        args.status.write_text(json.dumps(result))
        if result["healthy"]:
            out.emit("The service API answered its health check.", "✓ ", "  ")
        else:
            out.emit("The service API did not pass its health check. Choose View logs.", "✗ ", "  ", prefix_role="fail")
        return 0
    except KeyboardInterrupt:
        return 130
    except Unverified as exc:
        out.emit(str(exc), "✗ ", "  ", prefix_role="fail")
    except (ValueError, OSError, KeyError, TypeError, AttributeError, service_status.StatusError):
        out.emit("API information unavailable. Check the launch record and refresh service information.",
                 "✗ ", "  ", prefix_role="fail")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
