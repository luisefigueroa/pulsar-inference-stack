#!/usr/bin/env python3
"""Status result for one spec: what was established, and how people read it.

status.sh first runs the complete all-rank observation. When it succeeds, the
result is that observation, verified. Otherwise the service inventory decides:

- services for the spec exist: a result with the inventory's state, not verified;
- none exist and every node was observed: the service_absent error;
- none exist and a node could not be observed: the service_state_unknown error.

Each error exits with its code's status, with or without --json: service_absent
1, service_state_unknown and invalid_stack_output 3.

A running service's API gets one GET /health with a 3-second timeout.
Flare also checks the model list and authentication under the observation lock. Nothing
here changes a node. Errors are printed for people and, when
PULSAR_STATUS_ERROR_FILE is set, written there for the --json envelope. When
PULSAR_SERVICE_RESULT_FILE is set, the result is also written there; the menu's
Connect card reads it (scripts/connect_card.py).
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import re
from pathlib import Path
import sys
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from model_library.node_names import NodeNames
from scripts.document_cli import ERROR_CODES
from scripts.terminal_format import TerminalWriter

HEALTH_TIMEOUT_SECONDS = 3
SPEC_ID = re.compile(r"[0-9a-f]{64}")
STATES = {"running", "stale", "stopped", "partial", "degraded"}
# Inventory service states in human terms; JSON keeps the inventory's values.
STATE_WORDS = {
    "stale": "exited (its containers exist, but none is running)",
    "stopped": "exited (its containers exist, but none is running)",
    "partial": "partial (some ranks are missing)",
    "degraded": "degraded (its ranks are inconsistent)",
}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is not this service's answer, and following it could carry the key elsewhere."""

    def redirect_request(self, *args, **kwargs):
        return None


# The probe goes straight to the service: no environment proxy, no redirects.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


class StatusError(Exception):
    def __init__(self, code: str, message: str, details: list[dict] | None = None):
        super().__init__(message)
        self.code = code
        self.details = details or [{"field": "spec", "message": message}]


def health(api_url: str | None, *, authenticate: bool) -> bool | None:
    """True when GET /health answers 2xx, False when it does not; None without a URL.

    The API key is sent only when authenticate says the service is Stack-owned.
    """
    if not api_url:
        return None
    request = urllib.request.Request(api_url.rstrip("/") + "/health")
    key = (os.environ.get("VLLM_API_KEY") or os.environ.get("API_KEY")) if authenticate else None
    if key:
        request.add_header("Authorization", f"Bearer {key}")
    try:
        with _OPENER.open(request, timeout=HEALTH_TIMEOUT_SECONDS) as response:
            return 200 <= response.status < 300
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        return False


def verified(observation: dict) -> dict:
    """The complete observation, with what status established about it."""
    if "engine" in observation.get("effective_spec", {}).get("recipe", {}):
        if type(observation.get("healthy")) is not bool or observation.get("api_auth") is not True:
            raise StatusError("invalid_stack_output", "Flare status lacks its authenticated API check.")
        return {**observation, "state": "running", "verified": True, "reason": None}
    return {**observation, "state": "running", "verified": True,
            "healthy": health(observation.get("api_url"), authenticate=True), "reason": None}


def check_inventory(inventory: dict) -> dict:
    """An inventory document with the structure status reads, or a Stack defect."""
    services, nodes, worker = inventory.get("services"), inventory.get("nodes"), inventory.get("worker")
    rows_ok = isinstance(services, list) and all(
        isinstance(row, dict) and row.get("state") in STATES and isinstance(row.get("ranks"), list)
        and all(isinstance(rank, dict) for rank in row["ranks"]) for row in services)
    nodes_ok = isinstance(nodes, dict) and nodes and all(
        isinstance(info, dict) and isinstance(info.get("probe_status"), str) for info in nodes.values())
    problems = [
        not rows_ok and "its services",
        not nodes_ok and "its nodes",
        not (isinstance(worker, dict) and isinstance(worker.get("status"), str)) and "its node probe summary",
    ]
    problems = [problem for problem in problems if problem]
    if problems:
        raise StatusError("invalid_stack_output", "the service inventory is malformed (" + ", ".join(problems)
                          + "); this is a Stack defect")
    return inventory


def check_observation(observation: dict, spec_id: str) -> dict:
    """A complete observation of the requested spec, or a Stack defect."""
    ranks, api_url = observation.get("ranks"), observation.get("api_url")
    problems = [
        observation.get("kind") != "pulsar-serving-observation" and "its kind",
        observation.get("schema_version") not in (2, 3) and "its schema version",
        observation.get("selected_spec_id") != spec_id and "the spec it names",
        not SPEC_ID.fullmatch(str(observation.get("spec_id"))) and "its effective spec ID",
        not (isinstance(api_url, str) and re.fullmatch(r"https?://[^/\s]+/?", api_url)) and "its API URL",
        not (isinstance(ranks, list) and ranks and all(
            isinstance(rank, dict) and type(rank.get("rank")) is int and rank.get("running") is True
            and rank.get("owned") is True for rank in ranks)) and "its ranks",
    ]
    problems = [problem for problem in problems if problem]
    if problems:
        raise StatusError("invalid_stack_output", "the complete observation is malformed (" + ", ".join(problems)
                          + "); this is a Stack defect")
    return observation


def inventory_api_url(service: dict, nodes: dict) -> str | None:
    """Rank 0's API from the port its container runs with, or None when that is not observed.

    The service's api_port is today's configuration, which may differ from a
    running service's port; probing it could reach another listener.
    """
    ranks = sorted(service.get("ranks") or [], key=lambda rank: str(rank.get("rank") or "0"))
    port = ranks[0].get("observed_api_port") if ranks else None
    node = nodes.get((ranks[0].get("node") if ranks else None) or "") or {}
    host = "127.0.0.1" if node.get("local") else node.get("control_ip")
    if host and ":" in host and not host.startswith("["):
        host = f"[{host}]"  # an IPv6 literal
    return f"http://{host}:{port}" if port and host else None


def unobserved_nodes(nodes: dict) -> list[dict]:
    return [{"field": "node", "node": info.get("hostname") or name, "node_id": info.get("node_id"),
             "message": info.get("probe_reason") or f"probe {info.get('probe_status')}"}
            for name, info in sorted(nodes.items())
            if info.get("confirmed") and info.get("probe_status") not in ("ok", "unset")]


def unnamed_node(reason: str) -> dict:
    """A details entry for a node the inventory could not name."""
    return {"field": "node", "node": None, "node_id": None, "message": reason}


def from_inventory(spec_id: str, inventory: dict | None, observe_error: str) -> dict:
    """The result when the complete observation was unavailable."""
    shown = spec_id[:12]
    if inventory is None:
        reason = "the service inventory could not run"
        raise StatusError("service_state_unknown",
                          f"Service state for spec {shown} is unknown: {reason}. Run ./pulsar inventory for details",
                          [unnamed_node(reason)])
    nodes = inventory.get("nodes") or {}
    services = [row for row in inventory.get("services") or [] if row.get("conf") == spec_id]
    if not services:
        missing = unobserved_nodes(nodes)
        worker = inventory.get("worker") or {}
        if missing or worker.get("status") not in ("ok", "unset"):
            reason = "; ".join(f"{item['node']}: {item['message']}" for item in missing) \
                or worker.get("reason") or "a node could not be observed"
            raise StatusError("service_state_unknown",
                              f"Service state for spec {shown} is unknown: {reason}. Run ./pulsar topology check",
                              missing or [unnamed_node(reason)])
        raise StatusError("service_absent",
                          f"No service for spec {shown} exists on any node. Start it with ./pulsar start {shown}")
    service = services[0]
    state = service.get("state")
    flare = any(str(rank.get("container_name") or "").startswith("flare-cluster-")
                or (rank.get("labels") or {}).get("io.pulsar.gb10.engine") == "flare"
                for item in services for rank in item.get("ranks") or [])
    # Inventory alone cannot prove the Flare endpoint. Do not send it any site credential.
    api_url = inventory_api_url(service, nodes) if state == "running" and not flare else None
    reason = observe_error or "the complete observation was unavailable"
    if len(services) > 1:
        reason += f"; {len(services)} services match this spec"
    return {"schema_version": 1, "kind": "pulsar-service-status", "selected_spec_id": spec_id,
            "configuration_verified": False, "state": state, "verified": False,
            # Only a Stack-owned container receives the API key; a name match alone is not ownership.
            "healthy": health(api_url, authenticate=service.get("ownership") == "managed"),
            "reason": reason, "api_url": api_url, "services": services,
            "message": "Service inventory only; complete current-spec observation is unavailable."}


def joined(names) -> str:
    unique = list(dict.fromkeys(name for name in names if name))
    return ", ".join(unique) or "its nodes"


def recorded_node_ids(service_id) -> list[str]:
    """The node of each rank in a service's recorded launch plan; empty when unreadable."""
    try:
        from model_library.state import Store
        root = os.environ.get("PULSAR_MODEL_LIBRARY_DIR") or os.environ.get("MODEL_LIBRARY_DIR") \
            or ROOT / ".model-library"
        store = Store(root)
        plan = store.get("service-plans", store.get("services", service_id)["plan_id"])
        return [str(rank["node_id"]) for rank in plan["ranks"]]
    except Exception:  # noqa: BLE001 - names are a courtesy; the result stands without them
        return []


def where(result: dict, inventory: dict | None) -> str:
    """The nodes a result covers, by hostname."""
    if result.get("verified"):
        names = NodeNames.saved()
        count = len(result.get("ranks") or [])
        found = joined(names(node) for node in recorded_node_ids(result.get("service_id")))
        return found if found != "its nodes" else f"{count} rank{'' if count == 1 else 's'}"
    nodes = (inventory or {}).get("nodes") or {}
    return joined((nodes.get(rank.get("node") or "") or {}).get("hostname") or rank.get("node")
                  for service in result.get("services") or [] for rank in service.get("ranks") or [])


def human(result: dict, nodes: str, writer: TerminalWriter | None = None) -> None:
    out = writer or TerminalWriter()
    spec = str(result.get("selected_spec_id") or result.get("spec_id") or "")[:12]
    state = result.get("state")
    if state == "running":
        state_words = {True: "running and healthy", False: "running, but its API did not answer /health",
                       None: "running"}[result.get("healthy")]
        if result.get("healthy") is False and "engine" in result.get("effective_spec", {}).get("recipe", {}):
            state_words = "running, but the Flare health, authentication or model check failed"
    else:
        state_words = STATE_WORDS.get(state, str(state))
    verified = "recipe and files verified" if result.get("verified") else f"not verified ({result.get('reason')})"
    out.emit(f"spec {spec}: {state_words} on {nodes}; {verified}", role="heading")
    if result.get("verified") and not result.get("matches_selected_spec", True):
        out.emit(f"Modified recipe. Selected catalog spec: {result.get('selected_spec_id')}")
        out.emit("Selected-recipe measurements are reference only.")
    if result.get("api_url"):
        out.emit(f"API: {result['api_url'].rstrip('/')}/v1")
    if state in ("stale", "stopped"):
        # The complete ID: a prefix resolves only for specs in the current catalog.
        out.emit(f"Remove it with `./pulsar stop {result.get('selected_spec_id') or spec}`", markup=True)


def load(path: str | None, what: str):
    """A JSON document a Stack script wrote; unreadable content is a Stack defect."""
    if not path:
        return None
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        value = None
    if not isinstance(value, dict):
        raise StatusError("invalid_stack_output", f"{what} is not a JSON document; this is a Stack defect")
    return value


def last_error(path: str | None) -> str:
    """The last error line an observation printed, without its prefix."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines() if path else []
    except OSError:
        return ""
    errors = [line.split("error: ", 1)[1].strip() for line in lines if "error: " in line]
    return errors[-1] if errors else ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", required=True)
    parser.add_argument("--observation", help="complete observation JSON (status verified it)")
    parser.add_argument("--inventory", help="service inventory JSON; absent when inventory could not run")
    parser.add_argument("--observe-error", help="stderr of the failed complete observation")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    inventory = None
    try:
        observation = load(args.observation, "the complete observation")
        if observation is not None:
            result = verified(check_observation(observation, args.spec))
        else:
            inventory = load(args.inventory, "the service inventory")
            if inventory is not None:
                check_inventory(inventory)
            result = from_inventory(args.spec, inventory, last_error(args.observe_error))
    except StatusError as exc:
        target = os.environ.get("PULSAR_STATUS_ERROR_FILE")
        if target:
            Path(target).write_text(json.dumps({"code": exc.code, "message": str(exc), "details": exc.details}),
                                    encoding="utf-8")
        TerminalWriter(stream=sys.stderr).emit(f"error: {exc}")
        # Absent (1) and could not tell (3) call for different next steps.
        return ERROR_CODES[exc.code][0]
    target = os.environ.get("PULSAR_SERVICE_RESULT_FILE")
    if target:
        Path(target).write_text(json.dumps(result, sort_keys=True), encoding="utf-8")
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        human(result, where(result, inventory))
    return 0


if __name__ == "__main__":
    sys.exit(main())
