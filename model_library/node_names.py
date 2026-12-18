"""Human names for topology node IDs.

Human output names machines by hostname; JSON and saved records keep the stable
node_id. Only the saved topology file is read: no node, SSH or Docker probes.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]


def topology_path(repo: str | Path = ROOT) -> Path:
    override = os.environ.get("CLUSTER_TOPOLOGY_FILE")
    return Path(override) if override else Path(repo) / ".cluster-topology.json"


def saved_hostnames(path: str | Path) -> dict[str, str]:
    """Map node_id to hostname from a saved topology; an unreadable file maps nothing."""
    return NodeNames.from_path(path).hostnames or {}


def saved_order(path: str | Path) -> list[str]:
    """Node IDs in saved topology order, which is ordinary start's rank order; unreadable maps nothing."""
    return NodeNames.from_path(path).order


def saved_shape(path: str | Path) -> str | None:
    """The saved topology's validation.class, such as roce-ring; None when unreadable."""
    return NodeNames.from_path(path).shape


def machine_label(node_id: str, hostname: str, hosts: dict[str, str]) -> str:
    """Distinguish a repeated name even if the current action lists just one machine."""
    if node_id and any(key != node_id and value == hostname for key, value in hosts.items()):
        return f"{hostname} [{node_id}]"
    return hostname


class NodeNames:
    """Name nodes for people. Without a mapping, node IDs are shown unchanged.

    A node_id missing from a loaded topology stays visible with that fact, so
    an unknown machine is never presented as a known one.
    """

    def __init__(self, hostnames: dict[str, str] | None = None, order: list[str] | None = None,
                 shape: str | None = None, *, aliases: dict[str, tuple[str, ...]] | None = None):
        self.hostnames = hostnames
        # Node IDs in saved topology order, when known.
        self.order = order or []
        # The saved topology's validation.class, when known.
        self.shape = shape
        self.aliases = aliases or {}
        # Preserve the source for engines that require verified links and trust.
        self.topology = None

    @classmethod
    def from_path(cls, path: str | Path) -> "NodeNames":
        """Read the order, names and other selectors from the same saved record."""
        from scripts.topology_manifest import extract_topology
        try:
            document = json.loads(Path(path).read_text(encoding="utf-8"))
            topology = extract_topology(document)
            nodes = [node for node in topology.get("nodes") or [] if isinstance(node, dict) and node.get("node_id")]
            order = [str(node["node_id"]) for node in nodes]
            hosts = {str(node["node_id"]): str(node["hostname"]) for node in nodes if node.get("hostname")}
            aliases = {}
            for node in nodes:
                endpoints = node.get("ssh_host"), (node.get("control") or {}).get("ip")
                aliases[str(node["node_id"])] = tuple(str(value) for value in endpoints if value)
            shape = (topology.get("validation") or {}).get("class")
            names = cls(hosts, order, str(shape) if shape else None, aliases=aliases)
            names.topology = document
            return names
        except (OSError, UnicodeError, ValueError, TypeError, KeyError, AttributeError):
            return cls({})

    @classmethod
    def saved(cls, repo: str | Path = ROOT) -> "NodeNames":
        return cls.from_path(topology_path(repo))

    @property
    def ring(self) -> bool:
        """Whether the saved cluster is a ring, whose nodes are cabled only to their neighbours."""
        return self.shape == "roce-ring"

    def serving_hostnames(self, count: int) -> list[str] | None:
        """Ordinary start's ranks 0..count-1: the first ``count`` saved nodes, named.

        None when the saved topology is unknown or has fewer nodes; start then
        refuses, and callers say "count nodes" instead of guessing machines.
        """
        if count < 1 or len(self.order) < count:
            return None
        return [self(node_id) for node_id in self.order[:count]]

    def selector(self, node_id: str) -> str:
        """Name the selected machine in a command without changing its identity.

        The public resolver treats head, local and this-node as the controller
        before matching names. Positions, repeated names and comma-separated
        placements can also make a hostname ambiguous.
        """
        hosts = self.hostnames or {}
        name = hosts.get(node_id)
        if (not name or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name)
                or name in {"local", "this-node", "head", "worker"}
                or re.fullmatch(r"(?:rank-)?[0-9]+", name)
                or any(name in (key, value) for key, value in hosts.items() if key != node_id)
                or any(name in (key, *values) for key, values in self.aliases.items() if key != node_id)):
            return node_id
        return name

    def __call__(self, node_id: object) -> str:
        text = str(node_id)
        if self.hostnames is None:
            return text
        host = self.hostnames.get(text)
        return machine_label(text, host, self.hostnames) if host else f"{text} (not in saved topology)"

    def prefixed(self, message: str) -> str:
        """Replace a leading "node_id: " in a saved blocker message with the hostname."""
        node_id, separator, rest = message.partition(": ")
        if separator and self.hostnames and node_id in self.hostnames:
            return f"{self(node_id)}: {rest}"
        return message
