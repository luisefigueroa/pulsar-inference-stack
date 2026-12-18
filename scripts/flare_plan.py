"""Plan Flare from authoring files or a frozen spec without Docker, SSH or trust changes."""
from __future__ import annotations

import hashlib
import ipaddress
from pathlib import Path
import re

from model_library.catalog import age_seconds, age_text
from model_library.filesystem import require_serving_filesystem
from model_library.integrity import StorageError, verify_tree
from release_spec import flare, serving
from release_spec.flare_requirements import GID, HOST_ARCHITECTURES, PLATFORM, UID
from release_spec.normalize import canonical_json_digest
from release_spec.schema import FLARE_PLAN_KIND
from scripts import flare_prerequisites as prerequisites, flare_preview
from scripts import topology_manifest as topology
from scripts.platform_reference import load_current_platform
from scripts.terminal_format import TerminalWriter, emit_checks, emit_status

SECCOMP_SHA256 = flare.SECCOMP_SHA256
CORE_CACHE = "/pulsar/cache/cores"
GIB = 1024 ** 3


def _check_observation(observation: dict, ring: dict) -> None:
    """Do not discard a blocked topology check just because its saved manifest is valid."""
    rows = observation.get("nodes")
    if (observation.get("kind") != "pulsar-topology-observation"
            or type(observation.get("schema_version")) is not int or observation["schema_version"] != 1
            or observation.get("issues") != [] or observation.get("fabric_failures")):
        serving.invalid("topology", "expected a saved topology or an observation without issues")
    if observation.get("status") == "saved" and rows == []:
        return
    if (observation.get("status") != "ready" or not isinstance(rows, list) or len(rows) != len(ring["nodes"])
            or any(not isinstance(row, dict) or row.get("issues") != [] or row.get("status") != "ready"
                   or type(row.get("rank")) is not int or row["rank"] != node["rank"]
                   or row.get("node_id") != node["node_id"] for row, node in zip(rows, ring["nodes"]))):
        serving.invalid("topology", "the saved check does not confirm all four nodes")


def _placement(ring: dict, devices: list[list[str]]) -> list[dict]:
    """Keep only the local endpoints used by the checked cables. Never project SSH data."""
    if any(len(peers) != 2 for peers in topology.cabled_neighbours(ring["nodes"])):
        serving.invalid("topology.links", "reported adapters connect nodes outside the saved ring")
    nodes = []
    for node, names in zip(ring["nodes"], devices, strict=True):
        if not isinstance(node["node_id"], str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", node["node_id"]):
            serving.invalid("topology.nodes", "expected a portable node ID")
        address = ipaddress.IPv4Address(node["control"]["ip"])
        if (address.is_unspecified or address.is_loopback or address.is_multicast or address.is_reserved
                or address.is_link_local):
            serving.invalid("topology.nodes", "expected a unicast control address on each node")
        nodes.append({"node_id": node["node_id"], "control_ip": str(address),
                      "control_interface": node["control"]["interface"], "devices": names, "rails": []})
    addresses = {node["control_ip"] for node in nodes}
    networks = []
    for link in ring["links"]:
        for rail in link["rails"]:
            network = ipaddress.IPv4Network(rail["network"])
            if (network.prefixlen in (0, 32) or any(network.overlaps(other) for other in networks)
                    or any(ipaddress.IPv4Address(node["control_ip"]) in network for node in nodes)):
                serving.invalid("topology.links", "expected separate control and RoCE subnets for the ring")
            networks.append(network)
            for idx, side in zip(link["ranks"], ("a", "b"), strict=True):
                endpoint = rail[side]
                address = ipaddress.IPv4Address(endpoint["ip"])
                if (str(address) in addresses or address.is_loopback or address.is_multicast or address.is_reserved
                        or address.is_unspecified or address.is_link_local
                        or network.prefixlen < 31 and address in (network.network_address, network.broadcast_address)):
                    serving.invalid("topology.links", "expected distinct unicast RoCE addresses on dedicated subnets")
                addresses.add(str(address))
                nodes[idx]["rails"].append({**endpoint, "prefix": network.prefixlen})
    for node in nodes:
        if len({rail["netdev"] for rail in node["rails"]} | {node["control_interface"]}) != 5:
            serving.invalid("topology.links", "expected distinct control and RoCE interfaces")
        node["rails"].sort(key=lambda rail: rail["hca"])
    return nodes


def checked_placement(document, ordered_ids, topology_id):
    """Check a frozen selection against the saved ring before any transfer."""
    ring, devices = flare_preview.checked_ring(document)
    if "topology" in document:
        _check_observation(document, ring)
    _placement(ring, devices)
    if ring["topology_id"] != topology_id or [node["node_id"] for node in ring["nodes"]] != ordered_ids:
        raise ValueError("Flare requires all four nodes in the saved ring order.")


def compile_plan(draft, manifest, publisher, inspection, ring=None):
    """Bind runtime settings separately from the portable preview ID and saved observations."""
    return _compile(*flare.package_inputs(draft, manifest, publisher, inspection), ring)


def compile_frozen(spec, ring, *, api_port, selected_spec_id=None):
    """Bind the selected ID, effective recipe and ordered targets, excluding host observations."""
    spec = serving.verify_spec(spec)
    if "engine" not in spec["recipe"]:
        serving.invalid("spec", "expected a frozen Flare spec")
    binding = spec["recipe"]["package"]
    memory = [{"subtotal_bytes": total} for total in binding["memory_subtotals"]]
    plan = _compile(flare.frozen_preview(spec), binding, memory, ring, api_port=api_port)
    return {**plan, "kind": flare.SPEC_CHECK_KIND, "schema_version": flare.SPEC_CHECK_SCHEMA_VERSION,
            "selected_spec_id": selected_spec_id if selected_spec_id is not None else spec["spec_id"],
            "effective_spec_id": spec["spec_id"]}


def _compile(preview, binding, memory, ring, *, api_port=flare_preview.API_PORT):
    recipe = preview["recipe"]
    engine = recipe["engine"]
    core = engine["core"]
    snapshot = recipe["model"]["snapshot_manifest"]
    placement = None
    topology_id = None
    if ring is not None:
        saved, devices = flare_preview.checked_ring(ring)
        if "topology" in ring:
            _check_observation(ring, saved)
        platform = load_current_platform()
        if (type(saved["schema_version"]) is not int or platform["platform_id"] != recipe["geometry"]["platform_id"]
                or platform["gpu_name"] != "NVIDIA GB10" or platform["accelerators_per_node"] != 1
                or not set(HOST_ARCHITECTURES).intersection(platform["architectures"])):
            serving.invalid("topology", "expected the saved DGX Spark platform")
        placement = _placement(saved, devices)
        topology_id = saved["topology_id"]
    ranks = []
    for index, estimate in enumerate(memory):
        node = placement[index] if placement else None
        address = placement[0]["control_ip"] if placement else "<rank-0-control-ip>"
        row = flare_preview.rank_template(preview, index, address, node["devices"] if node else None, api_port=api_port)
        # Even prestaged peers open the core cache. Keep it outside the immutable snapshot.
        row["argv"].extend(["--core-cache", CORE_CACHE])
        row["writable_mount_targets"] = {"core_cache": CORE_CACHE}
        config = row["rank_config_toml"]
        row["rank_config_sha256"] = hashlib.sha256(config.encode()).hexdigest() if config else None
        row["placement"] = node
        row["memory"] = estimate
        ranks.append(row)
    return {
        "schema_version": flare.PLAN_SCHEMA_VERSION, "kind": FLARE_PLAN_KIND,
        "recipe_id": preview["recipe_id"], "topology_id": topology_id,
        "launch_supported": False, "image": preview["source"]["image_repository"] + "@" + recipe["image_digest"],
        "engine_version": engine["version"], "core": core, "envelope_sha256": binding["envelope_sha256"],
        "publisher_name": binding["publisher_name"],
        "proxy_abi": binding["proxy_abi"], "snapshot_manifest_id": snapshot["manifest_id"],
        "model_id": snapshot["model_id"], "model_commit": snapshot["snapshot_revision"],
        "snapshot_bytes_per_node": snapshot["total_bytes"], "snapshot_file_count": snapshot["file_count"],
        "snapshot_bytes_total": snapshot["total_bytes"] * len(ranks),
        "container": recipe["container"], "geometry": recipe["geometry"],
        # Rank zero must accept peers before it can answer HTTP. Every rank opens
        # a dynamic IPv4 listener even when core transfer is disabled (distribution.rs).
        "startup": {"rank_groups": [[0], [1, 2, 3]], "wait_for_api_after_all_ranks": True,
                    "temporary_tcp_bind_per_rank": {"address": "0.0.0.0", "port": 0}},
        "runtime": {"platform": PLATFORM, "uid": UID, "gid": GID,
                    "seccomp_sha256": SECCOMP_SHA256, "pull": "never", "read_only_root": True,
                    "stop_signal": "SIGTERM", "stop_timeout_seconds": 60,
                    "api_port": api_port, "rendezvous_port": flare_preview.RENDEZVOUS_PORT},
        "ranks": ranks,
    }


def _local_snapshot(directory, manifest):
    """Read every byte of one explicitly named snapshot. Never persist its path or a verification stamp."""
    path = Path(directory).absolute()
    if ".." in path.parts:
        serving.invalid("snapshot", "use a directory without parent traversal")
    try:
        require_serving_filesystem(path)
    except StorageError:
        return "Check the snapshot mount. Use node-local storage.", False
    try:
        verify_tree(path, manifest, full=True)
    except StorageError:
        return "Check the snapshot file set, permissions, sizes and SHA-256 digests.", False
    return "One local snapshot passed full SHA-256 verification.", True


def assess(draft, manifest, publisher, inspection, *, ring=None, image=None, seccomp=None, reports=(), snapshot=None):
    """Rebuild the plan on each call. No saved verdict or supplied plan ID is authoritative."""
    plan = compile_plan(draft, manifest, publisher, inspection, ring)
    return assess_plan(plan, ring, image=image, seccomp=seccomp, reports=reports, snapshot=snapshot,
                       manifest=manifest)


def assess_plan(plan, ring, *, image=None, seccomp=None, reports=(), snapshot=None, manifest=None):
    """Check observations against the same targets used for collection."""
    plan_id = canonical_json_digest(plan) if plan["topology_id"] else None
    templates = [prerequisites.template(plan_id, row) for row in plan["ranks"]] if plan_id else []
    indexed = prerequisites.index_reports(templates, reports)
    checks = []

    def record(name, message, result, rank=None):
        outcome = "not_run" if result is None else ("pass" if result else "fail")
        checks.append({"id": name, "rank": rank, "outcome": outcome, "message": message})

    if plan["kind"] == flare.SPEC_CHECK_KIND:
        record("inspection", "Detailed package inspection is unavailable in a frozen spec", None)
    else:
        record("inspection", "Saved inspection matches the package", True)
    record("topology", "Verified four-node ring", True if plan_id else None)
    record("image", "Saved inspection of the pinned ARM64 image",
           None if image is None else prerequisites.image_matches(plan, image))
    record("seccomp", "Exact NVIDIA system call filter",
           None if seccomp is None else hashlib.sha256(seccomp).hexdigest() == plan["runtime"]["seccomp_sha256"])
    limit = plan["container"]["memory_limit_bytes"]
    record("memory-limit", "Container limit above each memory subtotal or no limit",
           not limit or all(limit > row["memory"]["subtotal_bytes"] for row in plan["ranks"]))
    if snapshot is not None:
        record("local-snapshot", *_local_snapshot(snapshot, manifest))
    if plan_id:
        platform = load_current_platform()
        nodes = topology.extract_topology(ring)["nodes"]
        gpu_ids = set()
        probed = {}
        for rank, node in zip(plan["ranks"], nodes, strict=True):
            index = rank["rank"]
            for name, message, result in prerequisites.checks(plan, rank, node, platform, indexed.get(index)):
                if name == "probe" and result:
                    probed[index] = indexed[index]["probe"]
                if name == "doctor" and result:
                    gpu_id = indexed[index]["doctor"]["gpus"][0]["uuid"].strip().lower()
                    if gpu_id in gpu_ids:
                        serving.invalid("node_report.doctor", "the same GPU appears on more than one rank")
                    gpu_ids.add(gpu_id)
                record(name, message, result, index)
        # Earlier checks establish the two expected neighbours. An extra link
        # can only be identified by comparing probes from more than one node.
        if len(probed) == len(nodes):
            neighbours = topology.cabled_neighbours([probed[rank] for rank in range(len(nodes))])
            record("cabling", "Reported network links agree with the saved ring",
                   all(len(peers) == 2 for peers in neighbours))
    else:
        record("reports", "Bind the ring before checking the four nodes.", None)
    return {**plan, "plan_id": plan_id, "preflight": {
        "offline_checks_passed": all(check["outcome"] == "pass" for check in checks),
        "checks": checks, "node_report_templates": templates,
        "observations": [{"rank": i, "observed_at": indexed[i]["observed_at"]} for i in sorted(indexed)],
        "unchecked": ["report_authenticity", "publisher_identity_and_revocation", "current_payload_bytes",
                      "live_node_identity", "live_fabric", "network_exposure", "live_container_access", "dynamic_memory_fit",
                      "live_service_ownership", "live_readiness", "shutdown"],
    }}


def render(result):
    out = TerminalWriter()
    report = result["preflight"]
    out.emit("Flare offline plan", role="heading")
    out.field("Model", result["core"]["model_id"])
    out.field("Plan", result["plan_id"][:12] if result["plan_id"] else "No ring supplied")
    out.field("Snapshot", f'{result["snapshot_bytes_per_node"] / GIB:.2f} GiB on each of four nodes')
    largest = max(row["memory"]["subtotal_bytes"] for row in result["ranks"])
    out.field("Memory", f'Largest subtotal is {largest / GIB:.2f} GiB. Dynamic allocations remain unknown.')
    if result["ranks"][0]["memory"]["excludes_sharded_scales"]:
        out.emit("The subtotals exclude embedding scales split across ranks.", role="warn")
    if result["core"]["publisher_namespace"] == "local-development":
        out.emit("Development key. The publisher identity remains unverified.", role="warn")
    times = {row["rank"]: row["observed_at"] for row in report["observations"]}
    levels = {"pass": "ok", "not_run": "warn", "fail": "fail"}
    for index in (None, 0, 1, 2, 3):
        rows = [item for item in report["checks"] if item["rank"] == index]
        if not rows:
            continue
        title = "Saved inputs" if index is None else f"Rank {index}"
        if index in times:
            title += " · " + age_text(age_seconds(times[index]))
        items = []
        for row in rows:
            if index is not None and row["outcome"] == "pass":
                continue
            message = row["message"]
            if row["outcome"] == "not_run" and row["id"] not in ("report", "reports"):
                message = "Missing evidence for " + (message if message[:2].isupper() else message[0].lower() + message[1:])
            items.append((levels[row["outcome"]], message))
        emit_checks(title, items or [("ok", "All saved checks match.")], out)
    if report["offline_checks_passed"]:
        emit_status("warn", "Offline", "Saved checks match. Launch remains disabled.", out)
    else:
        failed = sum(item["outcome"] == "fail" for item in report["checks"])
        missing = sum(item["outcome"] == "not_run" for item in report["checks"])
        emit_status("fail", "Blocked", f"{failed} failed, {missing} unchecked. Launch remains disabled.", out)
    out.emit("Use `--json` for rank details. Keep site data private.", markup=True)
