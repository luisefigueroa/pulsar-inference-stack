#!/usr/bin/env python3
"""Local-only cluster setup status for the interactive pulsar menu.

Reads topology, archive configuration and catalog filenames on disk. Does not
contact nodes, Docker, GPUs or Hugging Face.
"""
from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
import sys
from typing import Any, Mapping

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from model_library.configuration import effective
from model_library.integrity import StorageError
from scripts.terminal_format import TerminalWriter, error_line
from scripts.topology_manifest import (
    TopologyPlatformError, extract_topology, load_json, topology_has_ssh_trust, validate_manifest,
)

KIND = "pulsar-setup-status"
SCHEMA_VERSION = 1
SPEC_FILENAME = re.compile(r"^[0-9a-f]{64}\.json$")
# Guided setup reuses saved membership when only SSH identities remain.
ACTIONS = {
    "set-up-topology": "Set up this cluster…",
    "enroll-ssh-trust": "Complete SSH setup…",
}
FORGET_LABEL = "Forget invalid cluster configuration…"


def topology_file(repo: Path) -> Path:
    override = os.environ.get("CLUSTER_TOPOLOGY_FILE")
    if override:
        return Path(override)
    return Path(repo) / ".cluster-topology.json"


def catalog_spec_count(repo: Path) -> int:
    releases = Path(repo) / "releases"
    if not releases.is_dir():
        return 0
    return sum(1 for path in releases.iterdir() if path.is_file() and SPEC_FILENAME.fullmatch(path.name))


def local_membership(nodes: list[dict]) -> bool:
    """A verified cluster needs no remote connection only when its sole endpoint is local."""
    return len(nodes) == 1 and nodes[0].get("ssh_host") == "local"


def _topology_view(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"status": "missing", "nodes": None, "trust": "not-enrolled"}
    try:
        # Validate saved membership even when there is no remote machine.
        topology = extract_topology(load_json(path))
        validate_manifest(topology, require_verified=True)
        nodes = topology["nodes"]
        if topology_has_ssh_trust(topology):
            trust = "enrolled"
        elif local_membership(nodes):
            # Local operations need no SSH. Guided setup and topology check
            # still require explicit enrollment to report success.
            trust = "not-required"
        else:
            trust = "not-enrolled"
        return {"status": "confirmed", "nodes": len(nodes), "trust": trust}
    except TopologyPlatformError:
        # A broken platform reference is not a reason to forget membership.
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {"status": "invalid", "nodes": None, "trust": "not-enrolled"}


# archives.status is "configured", "disabled", "not-configured" or
# "unreadable". "unreadable" means the setting could not be read or is not a
# valid location; archives.error then says why, and archives.source says
# where the setting comes from: "process" (the environment, which takes
# precedence) or "dotenv". An unknown setting is never reported as not
# configured.
def _archive_status(repo: Path, environ: Mapping[str, str] | None) -> dict[str, str]:
    env = os.environ if environ is None else environ
    try:
        state = effective(repo, env)
    except (StorageError, OSError) as exc:
        return {"status": "unreadable", "error": " ".join(str(exc).split()),
                "source": "process" if "PULSAR_COLD_ROOT" in env else "dotenv"}
    return {"status": state["status"]}


def build(repo: str | Path, environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    repo = Path(repo)
    env = os.environ if environ is None else environ
    topology = _topology_view(topology_file(repo))
    archives = _archive_status(repo, env)
    specs = catalog_spec_count(repo)
    if topology["status"] != "confirmed":
        action = "set-up-topology"
    elif topology["trust"] == "not-enrolled":
        action = "enroll-ssh-trust"
    else:
        action = None
    document: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "kind": KIND,
        # Optional archive configuration does not block cluster operations.
        "complete": action is None,
        "topology": {"status": topology["status"], "nodes": topology["nodes"]},
        "ssh_trust": {"status": topology["trust"]},
        "archives": archives,
        "catalog": {"spec_count": specs},
    }
    if action is not None:
        document["next_action"] = action
        document["next_label"] = FORGET_LABEL if topology["status"] == "invalid" else ACTIONS[action]
    return document


def render_text(
    document: dict[str, Any],
    *,
    writer: TerminalWriter | None = None,
    width: int | None = None,
    home: bool = False,
) -> None:
    out = writer or TerminalWriter(width=width)
    topology = document["topology"]["status"]
    if topology == "confirmed":
        nodes = document["topology"]["nodes"]
        unit = "machine" if home else "node"
        topology_text = f"{nodes} {unit}{'' if nodes == 1 else 's'}"
    elif topology == "invalid":
        topology_text = "invalid"
    else:
        topology_text = "not confirmed"
    trust = {
        "enrolled": "enrolled",
        "not-required": "not required",
        "not-enrolled": "not enrolled",
    }[document["ssh_trust"]["status"]]
    archives = {
        "configured": "configured",
        "disabled": "disabled",
        "not-configured": "not configured (optional)",
        "unreadable": f"setting could not be read — {document['archives'].get('error')}",
    }[document["archives"]["status"]]
    specs = document["catalog"]["spec_count"]
    catalog = (
        "empty (no specs published yet)"
        if specs == 0
        else ("1 spec" if specs == 1 else f"{specs} specs")
    )
    if document["complete"]:
        out.emit("Cluster", role="heading")
        out.field("Topology", topology_text, indent=2)
        if document["ssh_trust"]["status"] != "not-required":
            out.field("SSH trust", trust, indent=2)
        out.field("Archives", archives, indent=2)
        if document["archives"]["status"] == "not-configured":
            out.emit("Archive actions need a location; **Cluster…** → **Settings…** sets one when needed.",
                     markup=True)
        elif document["archives"]["status"] == "unreadable":
            where = ("the environment that started Pulsar" if document["archives"].get("source") == "process"
                     else "this checkout's .env file")
            out.emit(f"Fix PULSAR_COLD_ROOT in {where}, then check it in **Cluster…** → **Settings…**.",
                     markup=True)
        out.blank()
        out.emit("Catalog", role="heading")
        out.emit(catalog, initial_indent="  ", subsequent_indent="  ")
        return
    out.emit("Setup", role="heading")
    if home:
        out.field("Cluster", topology_text, indent=2)
        out.field("SSH", "setup incomplete" if topology == "confirmed" else "after membership", indent=2)
    else:
        out.field("Topology", topology_text, indent=2)
        out.field("SSH trust", trust, indent=2)
    out.field("Archives", archives, indent=2)
    out.field("Catalog", catalog, indent=2)
    out.blank()
    if topology == "confirmed":
        if home:
            out.emit("Membership is saved. Review and record the SSH identities to finish setup.")
        else:
            out.emit("Cluster membership is confirmed; SSH trust is not enrolled.")
    elif topology == "invalid":
        out.emit("Saved cluster membership is invalid, and setup cannot replace it. Starting over keeps a "
                 "private backup copy, and model files, archives and records stay.")
    else:
        out.emit("Cluster membership is not configured.")
    # A label that opens more ends with an ellipsis, which also ends the sentence.
    label = document["next_label"]
    out.emit(f"Next: **{label}**{'' if label.endswith('…') else '.'}", markup=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=_ROOT)
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--width", type=int)
    args = parser.parse_args(argv)
    try:
        document = build(args.repo_root)
    except TopologyPlatformError as exc:
        error_line(exc, tag="setup status")
        return 1
    if args.format == "json":
        json.dump(document, sys.stdout, sort_keys=True)
        sys.stdout.write("\n")
        return 0
    render_text(document, width=args.width)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
