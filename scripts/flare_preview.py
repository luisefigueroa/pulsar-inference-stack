"""Offline rank templates and API response checks for the Flare preview."""
from __future__ import annotations

import ipaddress
import json
import math

from release_spec import flare, serving
from release_spec.flare_requirements import API_PORT, FILES, GID, PLATFORM, RENDEZVOUS_PORT, UID, site_files
from scripts import topology_manifest as topology
from scripts.terminal_format import TerminalWriter

CONFIG = "/run/pulsar/" + FILES["rank_config"]
TRUST = "/run/pulsar/" + FILES["publisher_trust"]
API_KEY = "/run/pulsar/" + FILES["api_key"]


def checked_ring(document: dict) -> tuple[dict, list[list[str]]]:
    """Use only the saved rank order and devices on its two adjacent cables."""
    if not isinstance(document, dict):
        serving.invalid("topology", "expected a saved topology document")
    try:
        ring = topology.extract_topology(document)
        topology.validate_manifest(ring, require_verified=True, require_ssh_trust=True)
        nodes = ring["nodes"]
        if ring["validation"]["class"] != topology.RING_CLASS or len(nodes) != flare.GEOMETRY["nodes"]:
            serving.invalid("topology", "requires a saved four-node RoCE ring")
        if any(type(node["rank"]) is not int for node in nodes):
            serving.invalid("topology.nodes", "expected integer ranks")
        devices = [set() for _ in nodes]
        for link in ring["links"]:
            a, b = link["ranks"]
            rails = link["rails"]
            if (type(a) is not int or type(b) is not int or len(rails) != 2
                    or rails != topology.rails_between(nodes[a], nodes[b])):
                serving.invalid("topology.links", "each ring cable requires two matching RoCE rails")
            for rail in rails:
                if ipaddress.ip_network(rail["network"]).version != 4:
                    serving.invalid("topology.links", "Flare requires IPv4 on the RoCE devices")
                devices[a].add(rail["a"]["hca"])
                devices[b].add(rail["b"]["hca"])
        if any(len(names) != 4 or not all(isinstance(name, str) for name in names) for names in devices):
            serving.invalid("topology.links", "each rank requires four distinct RoCE devices")
        for node in nodes:
            if not isinstance(node["control"]["ip"], str):
                serving.invalid("topology.nodes", "expected IPv4 control addresses")
            ipaddress.IPv4Address(node["control"]["ip"])
        return ring, [sorted(names) for names in devices]
    except (AttributeError, KeyError, TypeError, IndexError, ipaddress.AddressValueError) as exc:
        raise serving.SpecValidationError("topology", "malformed four-node IPv4 ring") from exc


def rank_template(preview: dict, index: int, address: str, devices: list[str] | None,
                  *, api_port: int = API_PORT) -> dict:
    flare.validate_api_port(api_port)
    recipe = preview["recipe"]
    engine = recipe["engine"]
    core = engine["core"]
    model = recipe["model"]
    manifest_id = model["snapshot_manifest"]["manifest_id"]
    # Each target represents one complete prepared snapshot on this rank.
    root = "/pulsar/snapshots/" + manifest_id
    cache = flare.cache_setting(engine)
    argv = [
        "/usr/local/bin/flare", "--config", CONFIG, "run", root + "/model.safetensors",
        "--prestaged", "--rank", str(index), "--rendezvous", f"{address}:{RENDEZVOUS_PORT}",
        "--tensor-parallel", str(recipe["geometry"]["tp"]), "--deployment", core["deployment_id"],
        "--gpus", "0", "--roce-" + engine["transport"], "--roce-" + engine["relay"], "--verify-weights",
        "--publisher-keys", root + "/" + preview["publisher_profile"], "--trust-store", TRUST,
        "--max-concurrency", str(engine["max_concurrency"]),
        "--mtp-draft-tokens", str(engine["mtp_draft_tokens"]),
        "--kv-cache-limit", str(cache.get("tokens", cache["mode"])), "--embedding-table-storage", "disk",
        "--embedding-table-cache-size", str(engine["embedding_table_cache_bytes"]),
        "--embedding-table-resident-scales",
    ]
    if engine["version"] == "0.7.7":
        # Keep scheduler history out of the read-only home directory.
        argv.append("--no-scheduler-cost-cache")
    if engine["mtp_draft_tokens"]:
        argv.append("--mtp-adaptive-verification")
        if engine["adaptive_verification_alpha"] is not None:
            argv.extend(["--mtp-adaptive-verification-alpha", engine["adaptive_verification_alpha"]])
    mounts = {"local_snapshot": root, "rank_config": CONFIG, "site_trust_store": TRUST}
    if "api_key" in site_files(index):
        mounts["site_api_key"] = API_KEY
        argv.extend(["--host", address, "--port", str(api_port), "--served-model-name", core["model_id"],
                     "--api-key-file", API_KEY, "--no-advertise"])
    # TOML accepts this JSON array of validated ASCII interface names.
    config = None if devices is None else "[roce]\ndevices = " + json.dumps(devices) + "\n"
    return {"rank": index, "role": "api" if index == 0 else "peer", "argv": argv,
            "read_only_mount_targets": mounts, "rank_config_toml": config}


def _api_sample(engine: dict, sample: dict) -> dict:
    """Check captured HTTP bodies only. Never infer ownership or a live service."""
    serving.closed(sample, {"health", "models"}, "responses")
    for name, response in sample.items():
        serving.closed(response, {"status_code", "body"}, "responses." + name)
        status = serving.integer(response["status_code"], f"responses.{name}.status_code", 100)
        if status > 599:
            serving.invalid(f"responses.{name}.status_code", "invalid HTTP status")
    health, models = sample["health"], sample["models"]
    failures = []
    if (health["status_code"] != 200 or not isinstance(health["body"], dict)
            or health["body"].get("status") != "ok"):
        failures.append("health_not_awake")
    body = models["body"]
    cards = body.get("data") if isinstance(body, dict) and body.get("object") == "list" else None
    if (models["status_code"] != 200 or not isinstance(cards, list) or len(cards) != 1
            or not isinstance(cards[0], dict) or cards[0].get("object") != "model"):
        failures.append("invalid_model_list")
        return {"matches": False, "failures": failures, "fixed_temperature": None}
    card = cards[0]
    if card.get("id") != engine["core"]["model_id"] or card.get("root") != engine["core"]["model_id"]:
        failures.append("model_mismatch")
    metadata = card.get("flare")
    if not isinstance(metadata, dict):
        metadata = {}
    maximum = metadata.get("max_concurrency")
    if type(maximum) is not int or maximum != engine["max_concurrency"]:
        failures.append("concurrency_mismatch")
    defaults, ranges = metadata.get("sampling_defaults"), metadata.get("sampling_ranges")
    temperature = defaults.get("temperature") if isinstance(defaults, dict) else None
    fixed = None
    if (type(temperature) not in (int, float) or not 0 < temperature < math.inf
            or not isinstance(ranges, dict) or "temperature" not in ranges):
        failures.append("invalid_sampling_metadata")
    elif ranges["temperature"] is None:
        fixed = temperature
    else:
        bounds = ranges["temperature"]
        if (not isinstance(bounds, dict) or any(type(bounds.get(k)) not in (int, float) for k in ("min", "max"))
                or not 0 < bounds["min"] <= temperature <= bounds["max"] < math.inf):
            failures.append("invalid_sampling_metadata")
        elif bounds["min"] == bounds["max"]:
            fixed = temperature
    return {"matches": not failures, "failures": failures, "fixed_temperature": fixed}


def preview(draft: dict, manifest: dict, publisher: bytes, *, ring=None, inspection=None, responses=None) -> dict:
    document = flare.compile_recipe(draft, manifest, publisher)
    recipe = document["recipe"]
    count = recipe["geometry"]["nodes"]
    topology_id, address, devices = None, "<rank-0-control-ip>", [None] * count
    if ring is not None:
        checked, devices = checked_ring(ring)
        topology_id = checked["topology_id"]
        address = checked["nodes"][0]["control"]["ip"]
    image = None
    if recipe["image_digest"] is not None:
        image = document["source"]["image_repository"] + "@" + recipe["image_digest"]
    return {
        **document, "launch_supported": False, "topology_id": topology_id,
        "image": image,
        "runtime_requirements": {
            "platform": PLATFORM, "uid": UID, "gid": GID,
            "seccomp_syscalls": ["io_uring_setup", "io_uring_enter", "io_uring_register"],
        },
        "ranks": [rank_template(document, rank, address, devices[rank]) for rank in range(count)],
        "inspection": None if inspection is None else flare.check_inspection(recipe, inspection),
        "api_sample": None if responses is None else _api_sample(recipe["engine"], responses),
        "unchecked": ["core_signature", "publisher_trust", "payload_bytes", "rank_local_copies",
                      "image_runtime", "io_uring", "memory_fit", "live_fabric", "service_ownership", "live_readiness"],
    }


def render(document: dict) -> None:
    out = TerminalWriter()
    engine = document["recipe"]["engine"]
    out.emit("Flare offline preview", role="heading")
    out.field("Model", engine["core"]["model_id"])
    out.field("Recipe", document["recipe_id"][:12] if document["recipe_id"] else "No ID until you pin an image")
    out.field("Publisher", engine["core"]["publisher_namespace"] + " (key matches, trust unchecked)")
    if document["inspection"]:
        out.field("Inspection", f"Saved report matches. Proxy interface version {document['inspection']['proxy_abi']}.")
    out.field("Ring", "Saved cabling checked" if document["topology_id"] else "No saved ring supplied")
    for rank in document["ranks"]:
        role = "Hosts the API and connects the nodes" if rank["rank"] == 0 else "Connects to node 0"
        out.field("Node " + str(rank["rank"]), role)
    sample = document["api_sample"]
    if sample is not None:
        messages = {
            "health_not_awake": "Health response does not confirm an awake service.",
            "invalid_model_list": "Expected one model in the response.",
            "model_mismatch": "Model ID or root differs from the core.",
            "concurrency_mismatch": "Concurrency differs from the draft.",
            "invalid_sampling_metadata": "Temperature settings are missing or invalid.",
        }
        reasons = " ".join(messages[reason] for reason in sample["failures"])
        out.field("API sample", "Matches" if sample["matches"] else reasons,
                  label_role=None if sample["matches"] else "fail")
        if sample["fixed_temperature"] is not None:
            out.field("Temperature", f"Fixed at {sample['fixed_temperature']}")
    out.emit("Preview only. Pulsar cannot launch or publish this draft. Signatures and live readiness remain unchecked.")
    out.emit("Use `--json` for commands and mount targets.", markup=True)
