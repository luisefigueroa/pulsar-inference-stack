"""The Flare selector for image.stage uses a rebuilt plan, never a serving spec."""
from __future__ import annotations

import re

from release_spec import serving
from scripts import document_cli, flare_live


def _targets(report):
    """Require complete identity and local Docker evidence before any transfer."""
    checks = {(row["rank"], row["id"]): row["outcome"] for row in report["checks"]}
    if checks[None, "image"] == "fail":
        raise RuntimeError("The saved image inspection differs from the Flare plan.")
    missing = []
    for node in report["nodes"]:
        rank = node["rank"]
        if node["status"] != "observed" or checks[rank, "probe"] != "pass":
            raise RuntimeError(f"Cannot verify Flare host at rank {rank}. Run pulsar flare check.")
        state = node["facts"]["image_status"]
        if rank and state in ("missing", "digest_only"):
            missing.append(rank)
        elif state != "inspected" or checks[rank, "image"] != "pass":
            raise RuntimeError(f"Cannot verify the pinned Flare image on rank {rank}.")
    return missing


def stage(argv, execute):
    parser = document_cli.DocumentParser(prog="pulsar image stage", allow_abbrev=False,
        usage="%(prog)s --flare-plan ID --export-tag REPO:TAG [inputs] (--plan | --yes) [--json]",
        description="Copy the verified controller image to missing Flare peers. Never pull or launch.")
    parser.add_argument("--flare-plan", required=True, metavar="ID", action=document_cli.PlanOption,
                        help="Complete plan ID from pulsar flare check.")
    parser.add_argument("--export-tag", required=True, metavar="REPO:TAG", action=document_cli.PlanOption,
                        help="Local tag for this exact repository and digest.")
    document_cli.flare_inputs(parser, planning=True, live=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true", help="Preview the transfer without copying.")
    mode.add_argument("--yes", action="store_true", help="Copy missing references and verify all four ranks.")
    if "--help" in argv or "-h" in argv:
        parser.print_help()
        raise SystemExit(0)
    args = parser.parse_args(argv)
    if not re.fullmatch("[0-9a-f]{64}", args.flare_plan):
        parser.error("--flare-plan requires a complete 64-character plan ID")
    inputs, files = document_cli.load_flare_plan_inputs(args)
    draft = inputs[0]
    repository = serving.source_location(draft.get("source") if isinstance(draft, dict) else None)["image_repository"]
    if not re.fullmatch(re.escape(repository) + r":[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", args.export_tag):
        parser.error("--export-tag must be a full tag in the pinned repository")
    before = flare_live.observe(inputs, files, execute, expected_plan=args.flare_plan)
    missing = _targets(before)
    image = before["image"]
    source = before["node_reports"][0]["image"]["Id"]
    execute("scripts/flare-stage.sh", ["--yes" if args.yes else "--plan", before["topology_id"],
                                      image, args.export_tag, source, *missing])
    final = before
    if args.yes and missing:
        final = flare_live.observe(inputs, files, execute, expected_plan=args.flare_plan)
        remaining = _targets(final)
        if remaining:
            raise RuntimeError(f"Flare image readback failed on ranks {remaining}. No registry pull was attempted.")
    states = {"inspected": "ok", "missing": "missing", "digest_only": "other-name"}
    return {"kind": "pulsar-image-check", "schema_version": 1, "operation": "stage-image",
            "mode": "stream-from-controller", "preview": args.plan, "plan_id": args.flare_plan,
            "recipe_id": before["recipe_id"], "model": before["model_id"], "image": image,
            "export_reference": args.export_tag, "source_image_id": source, "nodes": len(final["nodes"]),
            "launch_supported": False, "target_ranks": missing, "state": "missing-on-rank" if args.plan and missing else "ok",
            "ranks": [{"rank": n["rank"], "topology_index": n["rank"],
                       "state": states[n["facts"]["image_status"]],
                       "ok": n["facts"]["image_status"] == "inspected"} for n in final["nodes"]]}
