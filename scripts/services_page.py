#!/usr/bin/env python3
"""Running services…: what runs, how to reach it, and what the page offers.

    python3 -m scripts.services_page services|names --inventory FILE < CATALOG_JSON
    python3 -m scripts.services_page screen --inventory FILE [--conf SPEC] [--status FILE --status-rc N
            --status-at EPOCH] [--width N] < CATALOG_JSON
    python3 -m scripts.services_page choices --inventory FILE [--conf SPEC] [--status FILE] < CATALOG_JSON
    python3 -m scripts.services_page command --inventory FILE --conf SPEC --action ACTION [--shown] < CATALOG_JSON
    python3 -m scripts.services_page question --inventory FILE (--conf SPEC | --all) < CATALOG_JSON
    python3 -m scripts.services_page outcome --action stop|stop-all --rc N [--name NAME] --shown TEXT

Every fact comes from one service inventory (`./pulsar inventory --json`),
taken on entering the page and reused while it is under a minute old, and from
the last **Check it now** of a service (`./pulsar status`), each with its
source and age. The inventory holds each service's model, state, nodes, port
and served model name. The API address is read from it as `./pulsar status`
falls back to it (rank 0's observed port on its node), and whether a key is
required from the launch plan the containers name, as the Connect card reads
it. Health is not in it, so it reads "not checked here" until Check it now,
and nothing is guessed.
A node the inventory did not observe makes what runs there unknown, never
absent. Nothing here contacts a node; the menu (scripts/services-menu.sh)
runs every command.

`services` prints `CONF<TAB>KIND` lines (KIND `catalog` or `outside`), in the
order the page lists them: services with a running container first. Home uses
an observed launch key in place of KIND. `choices`
prints `ACTION<TAB>LABEL` lines; `command` prints a command one argument per
line, or how the outcome names it with --shown; `question` prints a Stop
question.
"""
from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
import shlex
import sys
import textwrap
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from model_library.catalog import age_seconds, age_text  # noqa: E402
from model_library.catalog_menu import OUTSIDE_CATALOG, SERVICE_STATES, start_unsupported, stop_question  # noqa: E402
from model_library.node_names import NodeNames  # noqa: E402
from model_library.render import short_size  # noqa: E402
from scripts.cluster_status import ACTIVE_STATES, KEEP, service_name  # noqa: E402
from scripts.inventory_menu import (SPEC_ID, failed_probe_summary, gpu_process_parts, launch_summary,  # noqa: E402
                                    project, project_others, read_only_line, service_selection, stop_all_question,
                                    unobserved_hosts)
from scripts.spec_selector import human_reference  # noqa: E402
from scripts.terminal_format import MAX_WIDTH, MIN_WIDTH, TerminalWriter, terminal_width  # noqa: E402

LABEL_WIDTH = 10
# Containers Pulsar did not start: the first is named, the rest counted, so the
# card and its choices fit 80x24.
READ_ONLY_ROWS = 1

# The words this page prints about a service. Each has a row under Catalog
# labels in docs/OPERATIONS.md (Services: …); tests/test_help.py checks it.
STATUS_WORDS = {
    "seen": "by the service inventory",
    "not-checked": "not checked here; choose Check it now",
    "not-in-inventory": "not in the service inventory; choose Check it now",
    "served-name": "the model name requests use",
    "no-key": "none: the API accepts requests without a key",
    "key": "required: requests send the key the service was started with",
    "key-not-recorded": "not recorded: add the key header if the service was started with one",
    "launch-record": "from its launch record",
    "loopback": "only from",
    "answered": "answered /health",
    "did-not-answer": "did not answer /health",
    "no-address": "running, with no API address to ask",
    "not-found": "Check it now found no service",
    "could-not-tell": "Check it now could not tell",
    "not-observed": "did not answer the service inventory",
    "none-running": "No Pulsar service is running",
    "none-seen": "No Pulsar service was seen",
    "gpu": "processes Pulsar did not start",
    "read-only": "read-only",
    "outside": "Started outside this catalog, for example by an experiment",
    "not-offered": "not offered",
    "cannot-see": "Pulsar cannot see everything the service runs",
}
# A no-break space keeps a phrase together when a line wraps; it prints as a space.


def _plain(text: str) -> str:
    return text.replace(KEEP, " ")


def _list(names: list[str]) -> str:
    names = [str(name) for name in names]
    if len(names) < 2:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def clean(value: Any) -> str:
    return " ".join(str(value).split())


def load_json(path: str | None) -> Any:
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------------------
# The services one inventory shows
# ---------------------------------------------------------------------------

class Page:
    """One service inventory joined to the catalog, with the last Check it now of one service."""

    def __init__(self, inventory: dict, entries: list[dict], *, names: NodeNames | None = None,
                 now: float | None = None, status: dict | None = None, topology: dict | None = None,
                 from_home: bool = False, repo_root: Path = ROOT):
        self.inventory = inventory
        # The saved cluster, for whether Start would run a service on the nodes it runs on.
        self.topology = topology
        self.entries = entries
        self.names = names or NodeNames()
        self.now = now if now is not None else time.time()
        self.status = status or {}
        catalog = [{"spec_id": row["spec_id"], "model_id": row["model_id"], "nodes": row["geometry"]["nodes"]}
                   for row in entries]
        self.catalog = catalog
        # project validates the document; a malformed inventory raises ValueError.
        self.services = project(inventory, catalog)
        self.others = project_others(inventory, catalog)
        self.unobserved = unobserved_hosts(inventory)
        self.blind = not self.unobserved and failed_probe_summary(inventory)
        self.from_home = from_home
        self.repo_root = repo_root
        self.incomplete = ""
        self.unconfirmed_stop = False
        self.per_machine = {}
        if from_home and not self.unobserved:
            # A structurally valid inventory can omit a machine entirely. Check the
            # same membership as the stop review before showing an empty list.
            from scripts.container_runtime import SPEC_LABEL
            from scripts.stop_review import (Refusal, confirmed_owner, machine_name, members,
                                             separate_launches, stop_candidate)
            from scripts.topology_manifest import TopologyError, extract_topology
            # A disputed service can be read-only and absent from the selectable list.
            self.unconfirmed_stop = any(stop_candidate(item) and not confirmed_owner(item)
                                        for item in inventory["services"])
            try:
                machines = members(inventory, extract_topology(topology or {}).get("topology_id"), self.names.order)
                for item in inventory["services"]:
                    if separate_launches(item):
                        by_node = {r["node"]: r["labels"][SPEC_LABEL] for r in item["ranks"]}
                        launches = [(machine_name({"machines": machines}, m["index"]), by_node[m["key"]])
                                    for m in machines if m["key"] in by_node]
                        if len(launches) == len(by_node):
                            self.per_machine[item["conf"]] = launches
            except (Refusal, TopologyError) as exc:
                self.incomplete = str(exc)
                self.blind = True

    @property
    def age(self) -> str:
        return age_text(age_seconds(self.inventory.get("generated_at"), _instant(self.now)))

    def order(self) -> list[tuple[str, str]]:
        """(CONF, KIND) of every Pulsar service, those with a running container first."""
        rows = [(conf, "catalog", service) for conf, service in self.services.items()]
        rows += [(conf, "outside", service) for conf, service in self.others.items()]
        return ([(conf, kind) for conf, kind, service in rows if service["state"] in ACTIVE_STATES]
                + [(conf, kind) for conf, kind, service in rows if service["state"] not in ACTIVE_STATES])

    def service(self, conf: str) -> tuple[dict, bool]:
        """The projected service and whether it is outside the catalog."""
        if conf in self.services:
            return self.services[conf], False
        if conf in self.others:
            return self.others[conf], True
        raise ValueError("that service is no longer in the service inventory")

    def raw(self, conf: str) -> dict:
        return next((item for item in self.inventory["services"] if isinstance(item, dict)
                     and item.get("conf") == conf), {})

    def selection(self, conf: str) -> str:
        return service_selection(self.inventory, self.raw(conf))

    def row(self, conf: str) -> dict | None:
        return next((row for row in self.entries if row["spec_id"] == conf), None)

    def name(self, conf: str, width: int) -> list[str]:
        """The service's one name, as home's Serving line has it, in lines of WIDTH:
        a model longer than the line is cut, keeping its end, and the rest wraps
        after it."""
        service, outside = self.service(conf)
        room = max(12, width - 4)
        text = service_name(service, room, outside=outside and bool(self.entries),
                            raw=self.raw(conf) if self.from_home else None)
        lines = textwrap.wrap(text, width, subsequent_indent="  ", break_long_words=False,
                              break_on_hyphens=False)
        return [_plain(line) for line in lines] or [_plain(text)]

    def label(self, conf: str, width: int) -> str:
        """The name as a list choice: one line when it fits WIDTH (the row after
        Gum's cursor), else a card whose lines are given at screen columns,
        joined by the unit separator for the menu to turn into newlines."""
        lines = self.name(conf, width - 2)
        if len(lines) == 1:
            return lines[0]
        return "\x1f".join("  " + line for line in lines)

    # -- what the page can do for one service ---------------------------------

    def restart_blocker(self, conf: str) -> str | None:
        """Why Restart… is not offered, or None: it needs a catalog recipe this
        Stack can reproduce, that Stop can remove, on the nodes Start
        would use again."""
        service, outside = self.service(conf)
        row = self.row(conf)
        if outside or row is None:
            return "it was started outside this catalog"
        if service["stop_reason"]:
            return "Pulsar cannot stop it"
        if service.get("modified") and not (self.from_home and self.repo_root is not None
                                            and row.get("serving_requirements", {}).get("engine") == "flare"):
            return "it was started from a modified recipe"
        if self.from_home and service["catalog_conflict"]:
            return "the selected spec conflicts with the inventory"
        if start_unsupported(row):
            return "this Stack cannot start its recipe"
        from scripts.serve_recovery import restart_blocker
        if reason := restart_blocker(row, self.repo_root if self.from_home else None, self.inventory):
            return reason
        nodes = row["geometry"]["nodes"]
        if nodes == 1:
            if not service.get("node_id"):
                return "the node it runs on was not identified"
            return None
        order = self.names.order
        placement = self.placement(conf)
        if len(placement) != nodes or len(set(placement)) != nodes:
            return "the inventory did not identify a distinct machine for each role"
        from scripts.serve_plan import placement_blocker, ring_pattern
        if reason := placement_blocker(row, self.names, placement, self.inventory, self.topology):
            return reason
        if placement != order[:nodes]:
            # Start runs it again on its own nodes when it accepts them
            # (scripts/start_placement.py) and they are cabled as the recipe
            # needs, as the launch check reads the saved links.
            from scripts.start_placement import cabling_refusal, ordinary_start_refusal
            if self.topology is not None:
                return (ordinary_start_refusal(self.topology, placement, guarded=False)
                        or cabling_refusal(self.topology, placement, loop=ring_pattern(row)))
            serving = [self.names(node) for node in order[:nodes]] if len(order) >= nodes else []
            return (f"it runs on {_list(service['hosts'])}, but Start serves it on "
                    f"{_list(serving) or 'nodes the cluster does not have'}")
        return None

    def placement(self, conf: str) -> list[str]:
        """The node IDs a multi-node service runs on, in role order, or [] when
        a rank's node is not identified."""
        from scripts.serve_plan import is_flare, service_nodes
        return service_nodes(self.inventory, conf, strict=is_flare(self.row(conf) or {}))

    @property
    def partial(self) -> bool:
        return bool(self.unobserved or self.blind)

    def can_stop(self, conf: str) -> bool:
        service, _ = self.service(conf)
        return not self.partial and (not service["stop_reason"] or conf in self.per_machine)

    def choices(self, conf: str | None) -> list[tuple[str, str]]:
        """The page's choices: for one service, or for the list or nothing."""
        from_home = self.from_home
        partial = self.partial
        everything = []
        if not partial and (conf is None or not from_home):
            if stop_all_question(self.inventory, {row["spec_id"]: row for row in self.catalog}):
                everything = [("stop-all", "Stop all services…" if from_home else "Stop every service…")]
        if conf is None:
            # The list's services come first, by their names (label).
            if from_home:
                actions = [("again", "Refresh services"), ("inventory", "Detailed inventory…")]
                listed = self.order()
                if partial or (not listed and self.unconfirmed_stop):
                    actions.append(("doctor", "Run diagnostics"))
                elif not listed:
                    actions.insert(0, ("serve", "Serve a model…"))
                elif not self.unconfirmed_stop and all(
                        key in self.per_machine or not self.service(key)[0]["stop_reason"] for key, _ in listed):
                    actions += everything
                return actions + [("back", "Back")]
            if not self.order():
                return [("serve", "Serve a model…"), ("again", "Look again"), ("back", "Back")]
            return everything + [("back", "Back")]
        service, outside = self.service(conf)
        found = []
        if from_home:
            if not outside and service["state"] == "running" and self.endpoint(conf)[0]:
                found += [("health", "Check health"), ("request", "How to connect")]
        elif not outside:
            found.append(("check", "Check it now"))
            if service["state"] == "running":
                found.append(("connect", "How to connect (a first request to copy)"))
        found.append(("logs", "View logs" if from_home else "Logs"))
        if from_home:
            if not outside and service["ownership"] == "managed" and service["state"] == "running" and not partial:
                found.append(("verify", "Verify running service"))
            if not outside and not service["catalog_conflict"]:
                found.append(("catalog", "Open in catalog…"))
            found.append(("again", "Refresh service information"))
        if not partial:
            if not outside and self.restart_blocker(conf) is None:
                found.append(("restart", "Restart…"))
            if not outside and not service["stop_reason"]:
                found.append(("switch", "Switch to another model…"))
        if self.can_stop(conf):
            found.append(("stop", "Stop service…" if from_home else "Stop…"))
        return found + everything + [("back", "Back")]

    def command(self, conf: str, action: str, *, shown: bool = False) -> list[str]:
        """Show an unambiguous catalog reference and machine selector."""
        service, outside = self.service(conf)
        spec = human_reference(conf, (row["spec_id"] for row in self.entries)) if shown and not outside else conf
        node = service.get("node_id") if not outside else None
        place = ["--node", self.names.selector(node) if shown else node] if node else []
        if action == "check":
            return ["./pulsar", "status", spec, *place]
        if action == "logs":
            return ["./pulsar", "logs", spec]
        if action == "stop":
            return ["./pulsar", "stop", spec, *place]
        if action == "restart":
            # Its one node, when it serves on one; the nodes it runs on, in role
            # order, when they are not the saved order Start uses otherwise.
            placement = self.placement(conf) if not node and service["nodes"] > 1 else []
            if placement and placement != self.names.order[:len(placement)]:
                return ["--restart", conf, "--node", ",".join(placement)]
            return ["--restart", conf, *(["--node", node] if node else [])]
        if action == "switch":
            return ["--switch-from", conf]
        if action == "model":
            return [clean(service["model_id"])]
        raise ValueError(f"no command for {action}")

    def question(self, conf: str | None) -> str | None:
        """Stop's question for one service, or stop --all's naming each service it removes."""
        if self.partial:
            return None
        if conf is None:
            return stop_all_question(self.inventory, {row["spec_id"]: row for row in self.catalog})
        service, outside = self.service(conf)
        if service["stop_reason"]:
            return None
        question = stop_question(clean(service["model_id"]), conf, service["where"])
        return f"{question} {OUTSIDE_CATALOG}" if outside else question

    # -- the screens ----------------------------------------------------------

    def screen(self, conf: str | None, *, width: int | None = None, heading: bool = True) -> str:
        output = io.StringIO()
        out = TerminalWriter(width=width, stream=output)

        def field(label: str, value: str, role: str | None = None) -> None:
            out.field(label, value, label_width=LABEL_WIDTH, label_role=role, markup=True)

        listed = self.order()
        if conf is None and not listed:
            # Only a complete inventory can say that nothing runs.
            if self.unobserved:
                out.emit(f"{STATUS_WORDS['none-seen']} on the nodes that answered. "
                         f"{_list(self.unobserved)} {STATUS_WORDS['not-observed']}, so what runs there is unknown, "
                         "not absent.", role="heading")
            elif self.incomplete:
                out.emit(f"{STATUS_WORDS['none-seen']}. Inventory incomplete because {self.incomplete}. "
                         "What runs on the cluster is unknown.", role="heading")
            elif self.blind:
                out.emit(f"{STATUS_WORDS['none-seen']}, but a node could not be observed, so what runs there is "
                         "unknown, not absent.", role="heading")
            elif self.unconfirmed_stop:
                out.emit("Pulsar could not verify service ownership. Check Detailed inventory.", role="heading")
            else:
                out.emit(f"{STATUS_WORDS['none-running']}.", role="heading")
            field("Seen", f"{STATUS_WORDS['seen']} {self.age}")
        elif conf is None:
            count = len(listed)
            out.emit("1 Pulsar service" if count == 1 else f"{count} Pulsar services", role="heading")
            field("Seen", f"{STATUS_WORDS['seen']} {self.age}")
            self._unknown(field)
            if self.unconfirmed_stop and not self.blind:
                field("Stop all", "Pulsar could not verify every service. Check Detailed inventory.", "warn")
        else:
            self._card(conf, out, field, heading=heading)
            self._unknown(field)
        self._others(field)
        return _plain(output.getvalue())

    def _unknown(self, field) -> None:
        if self.unobserved:
            field("Not seen", f"{_list(self.unobserved)} {STATUS_WORDS['not-observed']}, so what runs there is "
                              "unknown, not absent", "warn")
        elif self.incomplete:
            field("Not seen", f"Inventory incomplete because {self.incomplete}. Refresh services.", "warn")
        elif self.blind:
            field("Not seen", "a node could not be observed, so what runs there is unknown, not absent", "warn")

    def _others(self, field) -> None:
        """GPU work and containers Pulsar did not start: named, read-only, never offered an action."""
        count, hosts = gpu_process_parts(self.inventory)
        if count:
            parts = [f"{count} {STATUS_WORDS['gpu'] if count != 1 else 'process Pulsar did not start'}"]
            parts += [f"{short_size(size)} on {host}" for host, size in hosts]
            field("GPUs", f"also used by {' · '.join(parts)} ({STATUS_WORDS['read-only']})")
        mine = set(self.services) | set(self.others)
        read_only = [item for item in self.inventory["services"] if isinstance(item, dict)
                     and item.get("conf") not in mine]
        named = [read_only_line(item) for item in read_only[:READ_ONLY_ROWS]]
        if len(read_only) > READ_ONLY_ROWS:
            named[-1] += f"; and {len(read_only) - READ_ONLY_ROWS} more, which `./pulsar inventory` lists"
        for index, line in enumerate(named):
            field("Others" if index == 0 else "", line)

    def endpoint(self, conf: str) -> tuple[dict | None, str]:
        """Join saved launch facts to the capture. Rendering never calls the API."""
        from scripts.service_connection import connection
        from scripts.service_status import StatusError
        from scripts.service_verification import Unverified
        if self.unobserved or self.blind:
            return None, "The inventory is incomplete. Refresh service information."
        try:
            return connection(self.repo_root, conf, self.inventory), ""
        except Unverified as exc:
            return None, str(exc)
        except (ValueError, KeyError, TypeError, OSError, AttributeError, StatusError):
            return None, "The service address or launch record is incomplete."

    def _api_health(self, endpoint: dict | None) -> str:
        """Keep the response only for the exact launch and API that answered."""
        result = self.status.get("result")
        at = self.status.get("at")
        if (not endpoint or self.status.get("rc") != 0 or at is None
                or not isinstance(result, dict) or result.get("endpoint") != endpoint
                or type(result.get("healthy")) is not bool):
            return ""
        state = "Healthy" if result["healthy"] else "Did not pass the API health check"
        return f"{state} · checked {age_text(max(0, int(self.now - at)))}"

    def _api(self, conf, field):
        endpoint, reason = self.endpoint(conf)
        if not endpoint:
            field("API", f"Unknown. {reason}")
            field("Health", "Unknown")
            return
        field("Model", f"`{clean(endpoint['served_name'])}` · name for requests")
        field("API", f"`{endpoint['api_url']}/v1`" + self._loopback(endpoint["api_url"], self.raw(conf)))
        field("API key", "Required for this service" if endpoint["api_auth"] else "No key required for this service")
        field("Health", self._api_health(endpoint) or "Not checked. Choose Check health.")

    def recipe_identity(self, conf: str) -> tuple[str, bool]:
        """The same recipe identity on the short screen and the full report."""
        raw = self.raw(conf)
        selected, effective = raw.get("selected_spec_id"), raw.get("spec_id")
        if selected and selected != conf:
            return "The selected spec conflicts with the inventory. Refresh service information.", False
        if conf in self.per_machine and effective is None:
            # The inventory groups these by selected spec, even when each
            # machine has its own effective recipe.
            launches = self.per_machine[conf]
            ids = {conf, *(value for _, value in launches)}
            length = 12
            while len({value[:length] for value in ids}) < len(ids):
                length += 1
            shown = [f"{host} [{value[:length]}]" for host, value in launches]
            return f"Modified recipe · selected [{conf[:length]}] · effective on " + ", ".join(shown), True
        if selected == conf and isinstance(effective, str) and SPEC_ID.fullmatch(effective) and effective != conf:
            length = 12
            while selected[:length] == effective[:length]:
                length += 1
            return f"Modified recipe · selected [{selected[:length]}] · effective [{effective[:length]}]", True
        if self.services[conf]["modified"]:
            return "Modified recipe · exact IDs unavailable. Refresh service information.", True
        if selected == effective == conf:
            return f"Selected and effective spec [{conf[:12]}]", False
        return "Effective spec unknown. The inventory lacks launch identity.", False

    def summary(self, conf: str, width: int) -> str:
        service, outside = self.service(conf)
        state = SERVICE_STATES.get(service["state"], service["state"])
        if self.unobserved or self.blind:
            state += " · incomplete inventory"
        output = io.StringIO()
        out = TerminalWriter(width=width, stream=output)
        out.emit(f"{state} · checked {self.age}")
        out.emit("Outside this catalog" if outside else self.recipe_identity(conf)[0])
        if conf in self.per_machine:
            out.emit(launch_summary(self.inventory, self.raw(conf), can_stop=not self.partial))
        if self.status and (health := self._api_health(self.endpoint(conf)[0])):
            out.emit(health)
        return _plain(output.getvalue())

    def _card(self, conf: str, out: TerminalWriter, field, *, heading: bool) -> None:
        service, outside = self.service(conf)
        if heading:
            for line in self.name(conf, out.width):
                out.emit(line, role="heading")
        field("Seen", f"{STATUS_WORDS['seen']} {self.age}")
        active = service["state"] in ACTIVE_STATES
        raw = self.raw(conf)
        if self.from_home and not outside:
            recipe, modified = self.recipe_identity(conf)
            field("Recipe", recipe)
            if modified:
                field("Results", "Published results describe the selected spec and are for reference only.")
        result, rc, at = self.status.get("result"), self.status.get("rc"), self.status.get("at")
        checked = rc is not None and at is not None
        when = age_text(max(0, int(self.now - at))) if checked else None
        can_stop = self.can_stop(conf)
        if outside:
            field("Model", f"`{clean(raw['served_name'])}`, {STATUS_WORDS['served-name']}"
                  if raw.get("served_name") else "served name not recorded in the service inventory")
            actions = "show its logs and stop it" if can_stop else "show its logs"
            field("", f"{STATUS_WORDS['outside']}. Pulsar can {actions}. "
                      "It has no recipe here to check, restart or switch from.")
        elif not active:
            hint = " **Stop…** removes them. Pulsar keeps the model files." if can_stop else ""
            field("State", f"its containers exist, but none is running.{hint}")
        elif self.from_home:
            self._api(conf, field)
        else:
            from scripts.connect_card import plan_api_auth, recorded_api_auth, served_name
            name = (served_name(result) if isinstance(result, dict) and rc == 0 else None) or raw.get("served_name")
            field("Model", f"`{clean(name)}`, {STATUS_WORDS['served-name']}" if name
                  else STATUS_WORDS["not-in-inventory"])
            url = result.get("api_url") if isinstance(result, dict) and rc == 0 else None
            keys = {True: STATUS_WORDS["key"], False: STATUS_WORDS["no-key"], None: STATUS_WORDS["key-not-recorded"]}
            seen = self._inventory_api(raw) if not checked else None
            if url:
                field("API", f"`{url.rstrip('/')}/v1` · checked {when}" + self._loopback(url, raw))
                auth = result.get("api_auth") if type(result.get("api_auth")) is bool \
                    else recorded_api_auth(result.get("service_id"))
                field("Key", f"{keys[auth]} · checked {when}")
            elif seen:
                # As status itself falls back to the inventory: rank 0's observed port on its node.
                # "seen" names the source, as the Seen row has it with its age; short enough that the
                # row stays one line at 60 columns.
                field("API", f"`{seen}/v1` · seen" + self._loopback(seen, raw))
                auth = plan_api_auth(self._plan_id(raw))
                field("Key", f"{keys[auth]} · {STATUS_WORDS['launch-record']}" if auth is not None
                      else keys[None])
            else:
                field("API", STATUS_WORDS["not-checked"] if not checked else
                      f"not found by Check it now {when}")
                field("Key", STATUS_WORDS["not-checked"] if not checked else
                      f"not known: Check it now found no API {when}")
            field("Health", self._health(result, rc, when) if checked else STATUS_WORDS["not-checked"])
        if not outside:
            blocker = self.restart_blocker(conf)
            if blocker and blocker != "Pulsar cannot stop it":
                field("Restart", f"{STATUS_WORDS['not-offered']}: {blocker}")
        if conf in self.per_machine:
            field("Stop", launch_summary(self.inventory, raw, can_stop=not self.partial))
        elif service["stop_reason"]:
            field("Stop", self.stop_words(conf))
        elif self.partial:
            field("Stop", "not offered while the inventory is incomplete")

    def stop_words(self, conf: str) -> str:
        """Why Stop… is not offered, in the operator's words: a node that does not answer
        is named, since Pulsar then cannot see everything the service runs."""
        service, _ = self.service(conf)
        reason = clean(service["stop_reason"])
        if not reason.startswith("Inventory has not established"):
            return f"{STATUS_WORDS['not-offered']}: {reason}"
        if self.unobserved:
            verb = "does" if len(self.unobserved) == 1 else "do"
            return (f"{STATUS_WORDS['not-offered']} while {_list(self.unobserved)} {verb} not answer, because "
                    f"{STATUS_WORDS['cannot-see']}")
        if self.blind:
            return f"{STATUS_WORDS['not-offered']} while a node cannot be observed, because {STATUS_WORDS['cannot-see']}"
        if service.get("ownership") != "managed":
            return f"{STATUS_WORDS['not-offered']}: the service inventory could not confirm that Pulsar started it"
        details = "; ".join(clean(item) for item in self.raw(conf).get("reasons") or [] if item)
        return (f"{STATUS_WORDS['not-offered']}: the service inventory could not confirm Pulsar can stop all of it"
                + (f" ({details})" if details else ""))

    def _inventory_api(self, raw: dict) -> str | None:
        """The API address the inventory implies, as `./pulsar status` falls back to it
        (scripts/service_status.py inventory_api_url); None when it holds no port."""
        if raw.get("state") != "running":
            return None
        from scripts.service_status import inventory_api_url
        try:
            url = inventory_api_url(raw, self.inventory.get("nodes") or {})
        except (AttributeError, TypeError, ValueError):
            return None
        return url.rstrip("/") if url else None

    @staticmethod
    def _plan_id(raw: dict) -> str | None:
        """The launch plan every rank's container names, or None when they do not name one."""
        from scripts.container_runtime import PLAN_LABEL
        ids = {(rank.get("labels") or {}).get(PLAN_LABEL) for rank in raw.get("ranks") or []
               if isinstance(rank, dict)}
        return ids.pop() if len(ids) == 1 and None not in ids else None

    def _loopback(self, url: str, raw: dict) -> str:
        """The Connect card's note for a loopback address: it works only on the API node."""
        from scripts.connect_card import LOOPBACK
        if not any(f"//{host}" in url for host in LOOPBACK):
            return ""
        ranks = sorted(raw.get("ranks") or [], key=lambda rank: str(rank.get("rank") or "0"))
        node = ((self.inventory.get("nodes") or {}).get(ranks[0].get("node") if ranks else "") or {})
        return f", {STATUS_WORDS['loopback']} {node.get('hostname') or 'the API node'}"

    @staticmethod
    def _health(result: Any, rc: int, when: str) -> str:
        if rc == 1:
            return f"{STATUS_WORDS['not-found']} {when}; it may have stopped"
        if rc == 3:
            return f"{STATUS_WORDS['could-not-tell']} {when}: a node did not answer"
        if rc != 0 or not isinstance(result, dict):
            return f"Check it now did not finish {when}; the reason was shown"
        state = result.get("state")
        if state != "running":
            from scripts.service_status import STATE_WORDS
            return f"{STATE_WORDS.get(state, clean(state))} when checked {when}"
        return {True: f"{STATUS_WORDS['answered']} {when}", False: f"{STATUS_WORDS['did-not-answer']} {when}; "
                "**Logs** shows its output", None: f"{STATUS_WORDS['no-address']} {when}"}[result.get("healthy")]


def _instant(epoch: float):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(epoch, timezone.utc)


def outcome(action: str, rc: int, name: str, shown: str, *, width: int | None = None) -> str:
    """The line after a Stop or Stop every service, then the command under Same as."""
    output = io.StringIO()
    out = TerminalWriter(width=width, stream=output)
    subject = name if action == "stop" else "every Pulsar service"
    if rc == 0:
        out.emit(f"Stop finished for {subject}. Model files, pins and archives are kept.", "✓ ", "  ")
    elif rc in (130, 143) or rc > 128:
        out.emit(f"Stop was interrupted; whether {subject} still runs is not confirmed. This page looks again "
                 "before it offers anything.", "✗ ", "  ", prefix_role="fail")
    elif rc == 3:
        out.emit(f"Stop could not confirm what it removed for {subject}; the reason is above. This page looks "
                 "again.", "✗ ", "  ", prefix_role="fail")
    else:
        out.emit(f"Stop was refused or failed for {subject}; the reason is above. Nothing else was changed.",
                 "✗ ", "  ", prefix_role="fail")
    out.emit_command(shown, "Same as: ", "  ")
    return output.getvalue()


# ---------------------------------------------------------------------------

def _entries(stream) -> list[dict]:
    try:
        return json.load(stream).get("entries") or []
    except (ValueError, AttributeError):
        return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("services", "names", "screen", "choices", "command", "question"):
        command = sub.add_parser(name)
        command.add_argument("--inventory", required=True)
        command.add_argument("--conf")
        command.add_argument("--status", help="Check it now's result for --conf (PULSAR_SERVICE_RESULT_FILE)")
        command.add_argument("--status-rc", type=int)
        command.add_argument("--status-at", type=float)
        command.add_argument("--now", type=float)
        command.add_argument("--from-home", action="store_true")
    sub.choices["screen"].add_argument("--summary", action="store_true")
    sub.choices["command"].add_argument("--action", required=True)
    sub.choices["command"].add_argument("--shown", action="store_true")
    sub.choices["question"].add_argument("--all", action="store_true")
    result = sub.add_parser("outcome")
    result.add_argument("--action", choices=("stop", "stop-all"), required=True)
    result.add_argument("--rc", type=int, required=True)
    result.add_argument("--name", default="")
    result.add_argument("--shown", required=True)
    for command in sub.choices.values():
        command.add_argument("--repo-root", type=Path, default=ROOT)
        command.add_argument("--width", type=int)
    args = parser.parse_args(argv)
    width = max(MIN_WIDTH, min(MAX_WIDTH, args.width or terminal_width()))
    try:
        if args.command == "outcome":
            sys.stdout.write(outcome(args.action, args.rc, args.name, args.shown, width=width))
            return 0
        inventory = load_json(args.inventory)
        if not isinstance(inventory, dict):
            raise ValueError("the service inventory could not be read")
        status = {}
        if args.command in ("screen", "choices") and args.status_rc is not None:
            status = {"result": load_json(args.status), "rc": args.status_rc, "at": args.status_at}
        from model_library.node_names import topology_path
        topology = load_json(str(topology_path(args.repo_root)))
        page = Page(inventory, _entries(sys.stdin), names=NodeNames.saved(args.repo_root), now=args.now,
                    status=status, topology=topology if isinstance(topology, dict) else None,
                    from_home=args.from_home, repo_root=args.repo_root)
        if args.command == "services":
            for conf, kind in page.order():
                print(f"{conf}\t{page.selection(conf) if args.from_home else kind}")
        elif args.command == "names":
            # Home carries the selection from the exact inventory the operator saw.
            for conf, _ in page.order():
                key = page.selection(conf) + "\t" if args.from_home else ""
                print(f"{conf}\t{key}{page.label(conf, width)}")
        elif args.command == "screen":
            sys.stdout.write(page.summary(args.conf, width) if args.summary and args.conf
                             else page.screen(args.conf, width=width))
        elif args.command == "choices":
            for action, label in page.choices(args.conf):
                print(f"{action}\t{label}")
        elif args.command == "command":
            command = page.command(args.conf, args.action, shown=args.shown)
            print(shlex.join(command) if args.shown else "\n".join(command))
        elif args.command == "question":
            question = page.question(None if args.all else args.conf)
            if question is None:
                return 1
            print(clean(question))
        return 0
    except (ValueError, OSError, KeyError, TypeError) as exc:
        from scripts.terminal_format import error_line
        error_line(exc, tag="running services")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
