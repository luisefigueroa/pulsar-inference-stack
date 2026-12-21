"""Validate a staging preview and bind menu approval to the same image transfer."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

MODES = {"pull-exact-digest": "Pull the exact digest from its registry",
         "stream-from-controller": "Copy the serving image from this node; no registry fallback"}


def checked_ranks(plan: dict, count: int, nodes) -> list[dict]:
    ranks = plan.get("ranks")
    if (not isinstance(ranks, list) or type(plan.get("nodes")) is not int
            or plan["nodes"] != count or len(ranks) != count or count < 1
            or any(not isinstance(rank, dict) or type(rank.get("rank")) is not int or rank["rank"] != index
                   or type(rank.get("topology_index")) is not int or rank["topology_index"] not in nodes
                   or rank["topology_index"] < 0 or rank.get("state") not in ("ok", "missing", "other-name")
                   for index, rank in enumerate(ranks))):
        raise ValueError("image preview does not establish every selected rank")
    if len({rank["topology_index"] for rank in ranks}) != count:
        raise ValueError("image preview repeats a selected node")
    if "state" in plan and (plan["state"] == "ok") != all(rank["state"] == "ok" for rank in ranks):
        raise ValueError("image status conflicts with the selected machines")
    return ranks


def pinned_image(row: dict, repo: Path) -> str:
    """The catalog projects the digest. The selected release also pins the repository."""
    from model_library.state import checked_id
    from release_spec.serving import load_spec
    digest = (row.get("image") or {}).get("digest")
    if isinstance(digest, str) and re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", digest):
        return digest
    spec_id = checked_id(row["spec_id"])
    spec = load_spec(repo / "releases" / (spec_id + ".json"))
    if spec["spec_id"] != spec_id or spec["recipe"]["image_digest"] != digest:
        raise ValueError("the selected spec or its pinned image changed")
    return spec["source"]["image_repository"] + "@" + digest


def preview_result(response: dict) -> dict:
    if (not isinstance(response, dict) or type(response.get("schema_version")) is not int
            or response["schema_version"] != 1 or response.get("ok") is not True or "error" in response
            or not isinstance(response.get("result"), dict)):
        raise ValueError("image preview did not return a successful result")
    return response["result"]


def checked_preview(row: dict, response: dict, nodes, mode: str, repo: Path) -> dict:
    plan = preview_result(response)
    if (plan.get("kind") != "pulsar-image-check" or plan.get("operation") != "stage-image"
            or plan.get("model") != row["spec_id"] or not plan.get("image")
            or plan["image"] != pinned_image(row, repo)):
        raise ValueError("image preview does not name the selected catalog spec and serving image")
    if mode not in MODES or plan.get("mode") != mode:
        raise ValueError("image preview changed the staging source")
    checked_ranks(plan, row["geometry"]["nodes"], nodes)
    return plan


def fingerprint(plan: dict, spec: str, image: str, mode: str, topology: str, nodes: list[str],
                serving: list[str]) -> str:
    """Compare the preview with the final inspection that selects nodes for actual transfers."""
    if (not topology or not all(serving) or len(set(serving)) != len(serving) or mode not in MODES
            or plan.get("kind") != "pulsar-image-check" or plan.get("model") != spec or plan.get("image") != image
            or not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", image)):
        raise ValueError("image, source or cluster identity is unavailable")
    ranks = checked_ranks(plan, len(serving), range(len(nodes)))
    placement = [(r["topology_index"], nodes[r["topology_index"]], r["state"]) for r in ranks]
    if [node for _, node, _ in placement] != serving:
        raise ValueError("image preview changed the selected serving machines or their order")
    data = [spec, image, mode, topology, placement]
    return hashlib.sha256(json.dumps(data, separators=(",", ":")).encode()).hexdigest()


def question(plan: dict, mode: str, labels: list[str]) -> str:
    targets = ", ".join(labels[r["topology_index"]] for r in plan["ranks"] if r["state"] != "ok")
    action = "Pull from the registry" if mode == "pull-exact-digest" else "Copy from this machine"
    return f"{action} to {targets}? Image {plan['image']}. No service starts or is replaced."


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("spec")
    parser.add_argument("mode", choices=MODES)
    parser.add_argument("topology")
    parser.add_argument("--node", action="append", required=True)
    parser.add_argument("--serving", action="append", required=True)
    parser.add_argument("--apply", metavar="IMAGE")
    parser.add_argument("--label", action="append")
    parser.add_argument("--complete", action="store_true", help="require the image on every reviewed machine")
    args = parser.parse_args()
    try:
        document = json.load(sys.stdin)
        if args.apply:
            plan, image = document, args.apply
        else:
            # The catalog already checked the preview against its selected recipe.
            plan = preview_result(document)
            image = plan["image"]
            if plan["mode"] != args.mode:
                raise ValueError("image source changed")
        stamp = fingerprint(plan, args.spec, image, args.mode, args.topology, args.node, args.serving)
        if args.complete and plan.get("state") != "ok":
            raise ValueError("the selected machines do not all have the pinned image")
        if args.apply:
            print(stamp)
        else:
            from model_library.node_names import NodeNames
            if not args.label or len(args.label) != len(args.node):
                raise ValueError("missing machine names")
            names = NodeNames(dict(zip(args.node, args.label)))
            print(stamp)
            print(question(plan, args.mode, [names(node) for node in args.node]))
    except (AttributeError, KeyError, TypeError, ValueError):
        print("Could not confirm the image, source or ordered machines. Review the plan again.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
