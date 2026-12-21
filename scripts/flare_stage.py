"""Stage Flare images from a rebuilt draft plan or a verified serving spec."""
from __future__ import annotations

import json
import os
import re
import sys

from model_library.verification_process import Cancelled
from release_spec import serving
from release_spec.normalize import canonical_json_digest
from scripts import document_cli, flare_live, public_cli
from scripts.terminal_format import TerminalWriter


def _targets(report, *, frozen=False, pull=False):
    """Require complete identity and local Docker evidence before any transfer."""
    checks = {(row["rank"], row["id"]): row["outcome"] for row in report["checks"]}
    if checks[None, "image"] == "fail":
        raise RuntimeError("The saved image inspection differs from the Flare plan.")
    if [node["rank"] for node in report["nodes"]] != list(range(4)):
        raise RuntimeError("Flare requires all four nodes in saved order.")
    if frozen and checks.get((None, "cabling")) != "pass":
        raise RuntimeError("Cannot verify the four Flare nodes and their saved ring links.")
    missing = []
    for node in report["nodes"]:
        rank = node["rank"]
        if node["status"] != "observed" or checks[rank, "probe"] != "pass":
            raise RuntimeError(f"Cannot verify Flare host at rank {rank}. Run pulsar flare check.")
        state = node["facts"]["image_status"]
        if frozen and state == "digest_only":
            raise RuntimeError(f"Rank {rank} has the digest under another name. Verify the pinned repository before staging.")
        if (rank or pull) and state in ("missing", "digest_only"):
            missing.append(rank)
        elif state != "inspected" or checks[rank, "image"] != "pass":
            raise RuntimeError(f"Cannot verify the pinned Flare image on rank {rank}.")
    return missing


def _image_id(report, missing):
    """A manifest digest and a Docker image ID can differ. Compare like IDs only."""
    ids = {row["image"]["Id"] for row in report["node_reports"] if row["rank"] not in missing}
    if len(ids) > 1:
        raise RuntimeError("The Flare image IDs differ across the serving nodes.")
    return next(iter(ids), None)


def stage_spec(spec, execute, *, plan_id="", export_tag=""):
    """Bind the transfer separately from the host plan, including exactly which nodes lack the image."""
    repository = spec["source"]["image_repository"]
    if export_tag and not re.fullmatch(re.escape(repository) + r":[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", export_tag):
        raise document_cli.UsageError("--export-tag", "Use a full tag in the pinned Flare repository.")
    before = flare_live.observe_spec(spec, execute)
    missing = _targets(before, frozen=True, pull=not export_tag)
    existing = _image_id(before, missing)
    transfer = {
        "flare_plan_id": before["plan_id"], "image": before["image"],
        "mode": "stream-from-controller" if export_tag else "pull-exact-digest",
        "export_reference": export_tag or before["image"], "source_image_id": existing if export_tag else None,
        "target_ranks": missing,
    }
    reviewed = canonical_json_digest({**transfer, "observed_image_id": existing})
    if plan_id and plan_id != reviewed:
        raise RuntimeError("The Flare image staging plan changed. Review image stage with --plan again.")
    args = ["--yes" if plan_id else "--plan", before["topology_id"], before["image"],
            export_tag or "--pull", existing or "", *missing]
    failure = None
    try:
        execute("scripts/flare-stage.sh", args)
    except public_cli.ActionFailed as exc:
        if not plan_id or not missing or exc.returncode == 130:
            raise
        # A failed transport may already have changed some nodes. Recheck without retrying.
        failure = exc
    remaining = missing
    if plan_id and missing:
        final = flare_live.observe_spec(spec, execute, expected_plan=before["plan_id"])
        remaining = _targets(final, frozen=True, pull=True)
        actual = _image_id(final, remaining)
        if remaining or (existing and actual != existing):
            raise RuntimeError("Flare image readback failed. Check the image on all four nodes before retrying.") from failure
        if failure:
            raise failure
    state = "missing-on-rank" if remaining else "ok"
    if 0 in remaining:
        state = "missing-both" if len(remaining) > 1 else "missing-on-head"
    return {**transfer, "kind": "pulsar-image-check", "schema_version": 1, "operation": "stage-image",
            "model": spec["spec_id"], "selected_spec_id": before["selected_spec_id"],
            "effective_spec_id": before["effective_spec_id"], "recipe_id": before["recipe_id"],
            "topology_id": before["topology_id"], "preview": not plan_id, "plan_id": reviewed,
            "nodes": 4, "state": state,
            "ranks": [{"rank": rank, "topology_index": rank, "state": "missing" if rank in remaining else "ok",
                       "ok": rank not in remaining} for rank in range(4)]}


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


def main(spec_id, path, plan_id, tag, json_output):
    """sync-image.sh has already checked the selection and transfer flags."""
    try:
        spec = flare_live.load_frozen(spec_id, path)
        result = stage_spec(spec, public_cli.execute, plan_id=plan_id, export_tag=tag)
    except Cancelled as exc:
        return exc.exit_code
    except public_cli.ActionFailed as exc:
        return exc.returncode or 1
    except (ValueError, RuntimeError, OSError, KeyError, TypeError) as exc:
        TerminalWriter(stream=sys.stderr).emit(f"error: {exc}")
        if isinstance(exc, document_cli.UsageError):
            return int(os.environ.get("PULSAR_USAGE_EXIT", 2))
        return 1
    if json_output == "1":
        print(json.dumps(result))
        return 0
    out = TerminalWriter()
    out.emit("Review Flare image staging" if result["preview"] else "Flare image verified on all four nodes",
             role="heading")
    out.field("Image", result["image"])
    if result["preview"]:
        out.field("Source", f"Controller tag {tag}" if tag else "Registry pull by exact digest")
        out.field("Ranks", ", ".join(map(str, result["target_ranks"])) or "No transfer needed")
        out.field("Plan ID", result["plan_id"])
        if result["target_ranks"]:
            source = "--export-tag " + tag if tag else "--pull"
            out.emit(f"To apply, omit `--plan`. Include `{source}` and `--yes --plan-id ID`. Use the plan ID above.",
                     markup=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
