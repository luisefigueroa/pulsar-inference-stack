"""Collect Flare host observations. Only Start validates site contents."""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import tempfile

from model_library.filesystem import NETWORK_FILESYSTEMS
from model_library.planning import storage_reserve
from release_spec import flare, flare_requirements as requirements
from scripts import flare_prerequisites, flare_preview
from scripts import document_cli, flare_node, flare_plan, launch_review, release_consumer, topology_manifest
from scripts.terminal_format import TerminalWriter, emit_status


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _probe(directory, rank, node):
    """Return only the fields required for replay. Do not export host keys or unrelated addresses."""
    if not (directory/f"answered-{rank}").exists():
        return "unreachable", None
    try:
        data = topology_manifest.load_json(directory/f"probe-{rank}")
        if (type(data.get("probe_schema_version")) is not int or data.get("local") is not (rank == 0)
                or any(type(data.get(k)) is not bool for k in ("docker_ok", "docker_nvidia", "qualified"))
                or not isinstance(data.get("reject_reasons"), list) or not isinstance(data.get("rdma"), list)):
            return "invalid_probe", None
        probe = topology_manifest.normalize_probe(data, "probe")
        keys = probe.pop("ssh_host_keys")
        if (probe["node_id"] != node["node_id"] or probe["control"] != node["control"]
                or probe["ssh_host"] != node["ssh_host"]
                or keys and keys != node["ssh_host_keys"]):
            return "identity_mismatch", None
        probe["probe_schema_version"] = 1
        if probe["reject_reasons"]:
            probe["reject_reasons"] = ["Host prerequisites failed"]
        return "identified", probe
    except (ValueError, TypeError, KeyError, AttributeError):
        return "invalid_probe", None


def request(directory, rank, root):
    """The shell can only request the planned rank after confirming its identity."""
    target = json.loads((directory/f"target-{rank}").read_text())
    node = json.loads((directory/"ring.json").read_text())["nodes"][rank]
    _, probe = _probe(directory, rank, node)
    if probe is None:
        return 1
    if target.get("site_metadata") is True:
        try:
            target["site_metadata"] = requirements.site_directory(os.environ.get("PULSAR_FLARE_DIR"))
        except ValueError:
            return 2
    target["view_root"] = root
    print(base64.b64encode(json.dumps(target).encode()).decode("ascii"))
    return 0


def _count(value):
    if value is not None and (type(value) is not int or value < 0):
        raise ValueError("expected a nonnegative count")
    return value


def _flag(value):
    if value is not None and type(value) is not bool:
        raise ValueError("expected an observation or null")
    return value


def _word(value):
    if value is not None and (not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9._+-]{1,128}", value)):
        raise ValueError("unexpected host metadata")
    return value


def _facts(raw, rank):
    if type(raw["rank"]) is not int or raw["rank"] != rank:
        raise ValueError("wrong rank")
    gpu, storage = raw["gpu"], raw["storage"]
    status = raw["image_status"]
    if (status not in ("inspected", "missing", "digest_only", "unknown")
            or (status == "unknown") != (raw["image"] is None)
            or (status in ("missing", "digest_only")) != (raw["image"] == {})):
        raise ValueError("invalid image observation")
    if storage is not None:
        storage = {"filesystem": _word(storage["filesystem"]), "free_bytes": _count(storage["free_bytes"]),
                   "total_bytes": _count(storage["total_bytes"]),
                   "read_only": _flag(storage["read_only"]), "root_exists": _flag(storage["root_exists"])}
        if (storage["free_bytes"] is not None and storage["total_bytes"] is not None
                and storage["free_bytes"] > storage["total_bytes"]):
            raise ValueError("inconsistent filesystem totals")
    limits = raw["host_memlock"]
    if (not isinstance(limits, list) or len(limits) != 2 or any(type(n) is not int or n < -1 for n in limits)
            or not isinstance(raw["rails"], list) or len(raw["rails"]) != 4):
        raise ValueError("incomplete host observation")
    rails = [{"gid_index": _count(r["gid_index"]), "mtu": _count(r["mtu"]),
              **{k: _flag(r[k]) for k in ("active", "cx7", "matches_endpoint", "uverbs_present")}}
             for r in raw["rails"]]
    for rail in rails:
        if (rail["gid_index"] is None and rail["matches_endpoint"] is not None
                or rail["gid_index"] is not None and rail["gid_index"] >= 16):
            raise ValueError("invalid RoCE address selection")
    facts = {
        "kernel": _word(raw["kernel"]), "host_memlock": limits, "rails": rails, "storage": storage,
        "image_status": status,
        "gpu": {"driver_version": _word(gpu["driver_version"]), "compute_capability": _word(gpu["compute_capability"]),
                "count": _count(gpu["count"]), "compute_processes": _count(gpu["compute_processes"])},
        **{key: _count(raw[key]) for key in ("mem_total_bytes", "mem_available_bytes", "io_uring_disabled",
                                             "running_containers", "managed_containers")},
        **{key: _flag(raw[key]) for key in ("api_port_in_use", "rendezvous_port_in_use", "route_to_rank_zero")},
    }
    for part, total in (("managed_containers", "running_containers"), ("mem_available_bytes", "mem_total_bytes")):
        if facts[part] is not None and facts[total] is not None and facts[part] > facts[total]:
            raise ValueError("inconsistent host totals")
    return facts


def _report(directory, plan, node, report, *, observations=None):
    index = report["rank"]
    status, report["probe"] = _probe(directory, index, node)
    row = {"rank": index, "status": status, "facts": None}
    if status != "identified":
        return row
    stamp = directory/f"time-{index}"
    if not stamp.is_file():
        return {**row, "status": "host_unavailable"}
    try:
        raw = json.loads((directory/f"host-{index}").read_text())
        facts = _facts(raw, index)
        storage = facts["storage"]
        if storage is not None:
            reserve, limit = (directory/"storage-policy").read_text().splitlines()
            total = storage["total_bytes"]
            storage["reserve_bytes"] = storage_reserve(total, reserve) if total is not None else None
            storage["budget_bytes"] = int(limit) if limit else None
        image = raw["image"]
        if image not in (None, {}):
            image = flare_node.image_summary(image, plan["image"])
            if image is None:
                raise ValueError("invalid image observation")
        report.update(observed_at=stamp.read_text().strip(), image=image,
                      mem_available_bytes=facts["mem_available_bytes"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {**row, "status": "invalid_host"}
    service = report["service"]
    count = facts["gpu"]["compute_processes"]
    if count is not None and (count > 0 or facts["gpu"]["count"] == 1):
        service["gpu_idle"] = count == 0
    # Only a complete Docker observation can establish absence. GPU activity is checked separately.
    if facts["managed_containers"]:
        service["service_absent"] = False
    elif facts["managed_containers"] == 0 and facts["running_containers"] is not None:
        service["service_absent"] = True
    if index:
        service["route_to_rank_zero"] = facts["route_to_rank_zero"]
    else:
        for name in ("api", "rendezvous"):
            used = facts[name + "_port_in_use"]
            if used is not None:
                service[name + "_port_free"] = not used
    if observations is not None:
        observations[index] = raw.get("site_metadata")
    return {**row, "status": "observed", "facts": facts}


def fabric(directory, ring):
    """Count only complete bidirectional replies for the exact saved cables."""
    pairs = {tuple(link["ranks"]): len(link["rails"]) for link in ring["links"]}
    expected = sum(pairs.values())
    missing = {"expected": expected, "bidirectional": None, "pairs": []}
    if not (directory/"fabric-checked").exists():
        return missing
    counts = {}
    try:
        for row in (directory/"links").read_text().splitlines():
            if not row.startswith("pair\t"):
                continue
            a, b, replies, total = map(int, row.split("\t")[1:])
            if (a, b) in counts or pairs.get((a, b)) != total or not 0 <= replies <= total:
                return missing
            counts[a, b] = replies
    except (ValueError, OSError):
        return missing
    if counts.keys() != pairs.keys():
        return missing
    return {"expected": expected, "bidirectional": sum(counts.values()),
            "pairs": [{"ranks": list(pair), "expected": pairs[pair], "bidirectional": count}
                      for pair, count in sorted(counts.items())]}


def host_checks(plan, nodes, links):
    checks = []

    def record(rank, name, condition):
        outcome = "not_run" if condition is None else "pass" if condition else "fail"
        checks.append({"id": name, "rank": rank, "outcome": outcome})

    record(None, "fabric", None if links["bidirectional"] is None else links["bidirectional"] == links["expected"])
    for node in nodes:
        rank, facts = node["rank"], node["facts"]
        status = node["status"]
        identified = None if status in ("unreachable", "invalid_probe") else status != "identity_mismatch"
        record(rank, "identity", identified)
        gpu = facts and facts["gpu"]
        gpu_ok = None
        if gpu:
            if gpu["count"] not in (None, 1) or gpu["compute_capability"] not in (None, "12.1"):
                gpu_ok = False
            elif gpu["count"] == 1 and gpu["compute_capability"] == "12.1":
                gpu_ok = True
        record(rank, "gpu_architecture", gpu_ok)
        disabled = facts and facts["io_uring_disabled"]
        record(rank, "host_io_uring", None if disabled not in (0, 2) else disabled == 0)
        storage = facts and facts["storage"]
        fits = None
        if storage:
            fs, space, needed = storage["filesystem"], storage["free_bytes"], plan["snapshot_bytes_per_node"]
            reserve, budget = storage.get("reserve_bytes"), storage.get("budget_bytes")
            # The explicit copy limit depends on existing file usage. Never walk the model tree here.
            if (fs in NETWORK_FILESYSTEMS or storage["read_only"] or budget is not None and budget < needed
                    or space is not None and space - (reserve or 0) < needed):
                fits = False
            elif (fs and fs not in ("unknown", "none") and space is not None and storage["read_only"] is False
                  and reserve is not None and budget is None):
                fits = True
        record(rank, "space_for_new_copy", fits)
        details = [rail[k] for rail in (facts or {}).get("rails", [])
                   for k in ("active", "matches_endpoint", "cx7", "uverbs_present")]
        record(rank, "roce", False if False in details else True if details and all(details) else None)
    return checks


def collect(argv, execute):
    parser = document_cli.DocumentParser(prog="pulsar flare check", allow_abbrev=False,
        usage="%(prog)s --spec ID [--spec-file FILE] [--settings-file FILE] [--check-site] [--json]\n"
              "       %(prog)s --draft FILE --manifest FILE --publisher FILE --inspection FILE [options] [--json]",
        description="Inspect four confirmed hosts. No downloads, launches or changes to trust. Keep JSON private.")
    document_cli.flare_inputs(parser, planning=True, live=True, allow_spec=True)
    parser.add_argument("--check-site", action="store_true",
                        help="Check site permissions, file metadata and user mapping without reading site files.")
    args = parser.parse_args(argv)
    authoring = (args.draft, args.manifest, args.publisher, args.inspection)
    if args.spec is not None:
        if any(item is not None for item in (*authoring, args.image_inspection, args.seccomp_profile)):
            parser.error("choose --spec or the draft inputs separately")
        if not re.fullmatch("[0-9a-f]{64}", args.spec):
            parser.error("--spec requires a complete 64-character spec ID")
        if args.spec_file == "":
            parser.error("--spec-file requires a file path")
        if args.settings_file == "":
            parser.error("--settings-file requires a file path")
        spec = load_frozen(args.spec, args.spec_file)
        settings = launch_review.load_settings(args.settings_file) if args.settings_file is not None else None
        return observe_spec(spec, execute, check_site=args.check_site, settings=settings)
    if args.spec_file is not None:
        parser.error("--spec-file requires --spec ID")
    if args.settings_file is not None:
        parser.error("--settings-file requires --spec ID")
    if not all(authoring):
        parser.error("supply --spec ID or all of --draft, --manifest, --publisher and --inspection")
    return observe(*document_cli.load_flare_plan_inputs(args), execute, check_site=args.check_site)


ROOT = Path(__file__).resolve().parents[1]


def load_frozen(spec_id, spec_file=None):
    spec = (release_consumer.load_release(ROOT, spec_id) if spec_file is None else
            release_consumer.load_spec_file_for_id(spec_file, spec_id))
    if spec["schema_version"] != 2 or "engine" not in spec["recipe"]:
        raise ValueError("Expected a frozen Flare spec.")
    return spec


def write_targets(directory, ring, plan, *, check_site=False, reviewed_site=None):
    # Keep identity and ping targets bound to the same saved membership.
    (directory/"ring.json").write_text(json.dumps(ring))
    for row in plan["ranks"]:
        placement = row["placement"]
        target = {"rank": row["rank"], "image": plan["image"], "head": plan["ranks"][0]["placement"]["control_ip"],
                  **({"site_metadata": reviewed_site or True} if check_site else {}),
                  **({"site": row["site"]} if "site" in row else {}),
                  "api_port": plan["runtime"]["api_port"],
                  "rendezvous_port": plan["runtime"]["rendezvous_port"],
                  **{k: placement[k] for k in ("control_ip", "control_interface", "rails")}}
        (directory/f"target-{row['rank']}").write_text(json.dumps(target))


def observe(inputs, files, execute, *, expected_plan=None, check_site=False):
    return _observe(lambda ring: (flare_plan.compile_plan(*inputs, ring), None),
                    files, execute, expected_plan, check_site)


def observe_spec(spec, execute, *, expected_plan=None, check_site=False, settings=None):
    """Use the same site overlay and placement rules as Start."""
    entry = launch_review.site_entry(spec, ROOT)

    def compile_plan(saved):
        effective, bound, review = spec, entry, None
        if settings is not None:
            ring, _ = flare_preview.checked_ring(saved)
            effective, bound, review = launch_review.review_profile(
                spec, settings, entry, ring["topology_id"], [node["node_id"] for node in ring["nodes"]],
                master_port=requirements.RENDEZVOUS_PORT, api_auth=True)
        profile = release_consumer.spec_shell_values(effective, bound, effective["source"]["image_repository"])
        targets = flare_plan.compile_frozen(effective, saved, api_port=int(profile["PORT"]),
                                            selected_spec_id=spec["spec_id"])
        return targets, review

    return _observe(compile_plan, {}, execute, expected_plan, check_site)


def _observe(compile_plan, files, execute, expected_plan, check_site):
    """Rebuild the plan from the confirmed ring before contacting any node."""
    saved = execute("scripts/topology.sh", ["show", "--json"], json_result=True)
    if saved.get("status") != "saved" or not saved.get("topology"):
        raise RuntimeError("Flare needs confirmed membership. Check ./pulsar topology show.")
    try:
        targets, review = compile_plan(saved)
        plan = flare_plan.assess_plan(targets, saved, **files)
    except ValueError as exc:
        if getattr(exc, "field", "").startswith("topology") or isinstance(exc, topology_manifest.TopologyError):
            raise RuntimeError("Flare needs a verified four-node ring with enrolled SSH trust.") from exc
        raise
    if expected_plan is not None and plan["plan_id"] != expected_plan:
        raise RuntimeError("The Flare plan changed. Run pulsar flare check again.")
    ring = saved["topology"]
    started = now()
    with tempfile.TemporaryDirectory(prefix="pulsar-flare-check-") as scratch:
        directory = Path(scratch)
        # Keep the location used for the digest even if a child reloads the site environment.
        reviewed_site = requirements.site_directory(os.environ.get("PULSAR_FLARE_DIR")) if review else None
        write_targets(directory, ring, plan, check_site=check_site, reviewed_site=reviewed_site)
        observations = {} if check_site else None
        # This adapter leaves observations in scratch. Only the controller emits a report.
        execute("scripts/flare-check.sh", [directory, plan["topology_id"]], report=lambda _: False)
        reports = plan["preflight"]["node_report_templates"]
        nodes = [_report(directory, plan, node, report, observations=observations)
                 for node, report in zip(ring["nodes"], reports, strict=True)]
        links = fabric(directory, ring)
    assessed = flare_plan.assess_plan(targets, saved, reports=reports, **files)
    extra = {}
    if review is not None:
        extra.update(launch_settings=review, settings_id=review["settings_id"])
    if targets["kind"] == flare.SPEC_CHECK_KIND:
        extra.update(kind=flare.SPEC_CHECK_KIND, schema_version=flare.SPEC_CHECK_SCHEMA_VERSION,
                     selected_spec_id=plan["selected_spec_id"], effective_spec_id=plan["effective_spec_id"],
                     ordered_node_ids=[row["node_id"] for row in reports],
                     rank_configs=[{key: row[key] for key in ("rank", "rank_config_toml", "rank_config_sha256")}
                                   for row in targets["ranks"]],
                     seccomp_sha256=targets["runtime"]["seccomp_sha256"])
    hosts = host_checks(plan, nodes, links)
    if check_site:
        rows = [row for node in nodes for row in flare_prerequisites.site_rows(
            node["rank"], observations.get(node["rank"]), (node["facts"] or {}).get("storage"))]
        # Attach applicability by ID without changing the existing replayable checks.
        extra["site_checks"] = {
            "schema_version": requirements.SITE_SCHEMA_VERSION, "checks": rows,
            "host_blocks": {row["id"]: list(flare_prerequisites.operations(row["id"])) for row in hosts},
        }
    return {"schema_version": flare.CHECK_SCHEMA_VERSION, "kind": flare.CHECK_KIND, **extra,
            "started_at": started, "finished_at": now(),
            "launch_supported": False, "plan_id": plan["plan_id"], "topology_id": plan["topology_id"],
            "recipe_id": plan["recipe_id"], "image": plan["image"], "snapshot_manifest_id": plan["snapshot_manifest_id"],
            "engine_version": plan["engine_version"], "model_commit": plan["model_commit"], "model_id": plan["model_id"],
            "snapshot_bytes_per_node": plan["snapshot_bytes_per_node"], "ports": {
                key: plan["runtime"][key] for key in ("api_port", "rendezvous_port")},
            "memory_subtotals": [row["memory"]["subtotal_bytes"] for row in plan["ranks"]],
            "fabric": links, "nodes": nodes, "node_reports": reports, "host_checks": hosts,
            "offline_checks_passed": assessed["preflight"]["offline_checks_passed"],
            "checks": assessed["preflight"]["checks"]}


def render(result):
    writer = TerminalWriter()
    site = result.get("site_checks", {}).get("checks", [])
    checks = result["checks"] + result["host_checks"] + site
    failures = [row for row in checks if row["outcome"] == "fail"]
    missing = [row for row in checks if row["outcome"] == "not_run"]
    if result["kind"] == flare.SPEC_CHECK_KIND:
        writer.emit("Flare host check", role="heading")
        writer.field("Spec", result["selected_spec_id"][:12])
        if "launch_settings" in result:
            for line in launch_review.lines(result["launch_settings"], brief=True):
                writer.emit(line)
        writer.field("Inspection", "The spec contains memory subtotals only. Detailed inspection was not run.")
        writer.field("API", "Inference requires a private key on rank 0.")
        if not site:
            writer.field("Site", "Not checked. Add --check-site to inspect file metadata.")
    else:
        writer.emit("Flare host check · Launch disabled", role="heading")
    writer.field("Package", result["model_id"])
    writer.field("Storage", f'{result["snapshot_bytes_per_node"] / flare_plan.GIB:.2f} GiB for each copy')
    links = result["fabric"]
    count = links["bidirectional"]
    writer.field("Ring", "Not checked" if count is None else f'{count} of {links["expected"]} links answered both ways')
    global_failures = [c["message"] for c in result["checks"] if c["rank"] is None and c["outcome"] == "fail"]
    for label in global_failures:
        writer.field("Failed", label)
    images = {"inspected": "Pinned image matches", "unknown": "Image unknown", "missing": "Pinned image missing",
              "digest_only": "Digest listed under another name. Pinned image missing"}
    for node in result["nodes"]:
        rank = node["rank"]
        facts = node["facts"]
        issues = [row["id"] for row in failures if row["rank"] == rank and "blocks" not in row]
        if facts is None:
            writer.field(f"Rank {rank}", node["status"].replace("_", " "))
            continue
        memory = facts["mem_available_bytes"]
        size = f"{memory / flare_plan.GIB:.2f} GiB available" if memory is not None else "Memory unknown"
        writer.field(f"Rank {rank}", size + f'. Subtotal {result["memory_subtotals"][rank] / flare_plan.GIB:.2f} GiB.')
        state = facts["image_status"]
        image = "Image differs from plan" if state == "inspected" and "image" in issues else images[state]
        storage = facts["storage"] or {}
        space, reserve = storage.get("free_bytes"), storage.get("reserve_bytes")
        disk = "Disk space unknown"
        if space is not None and reserve is not None:
            disk = f"{(space - reserve) / flare_plan.GIB:.2f} GiB after reserve"
            if storage["budget_bytes"] is not None:
                disk += ". Check the copy allowance with pulsar model budget"
        writer.field("Files", image + ". " + disk + ".", indent=2)
        processes = facts["gpu"]["compute_processes"]
        activity = "GPU activity unknown" if processes is None else f"GPU compute processes {processes}"
        writer.field("Activity", activity, indent=2)
        if rank == 0:
            for key in ("api", "rendezvous"):
                used = facts[key + "_port_in_use"]
                port = result["ports"][key + "_port"]
                label = "unknown" if used is None else "in use" if used else "no use observed"
                writer.field("TCP", f"{port} {label}", indent=2)
        if issues:
            writer.field("Failed", ", ".join(name.replace("_", " ") for name in issues), indent=2)
        for row in site:
            if row["rank"] != rank or row["reason"] in ("ok", "prerequisite_failed"):
                continue
            label = requirements.FILES.get(row["id"], row["id"].replace("_", " "))
            operations = " and ".join(op.removeprefix("model.").capitalize() for op in row["blocks"])
            writer.field(label, f'{operations}. {row["message"]}', indent=2)
    if site:
        writer.field("Site", "Metadata only. Start checks the files again.")
    emit_status("fail" if failures else "warn", "Blocked" if failures else "Incomplete",
                f"{len(failures)} failed, {len(missing)} unchecked. Container access and dynamic memory remain unknown.", writer)
    writer.emit("Use `--json` for private node reports.", markup=True)
    return 1 if failures else 3


if __name__ == "__main__":
    raise SystemExit(request(Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3]))
