"""Compile and verify Flare's private rank bindings. No transport or file access."""
from __future__ import annotations

import ipaddress
from pathlib import PurePosixPath
import re

from release_spec import flare, launch_settings
from release_spec.flare_requirements import FILES, GID, UID, USER, site_directory
from release_spec.immutable_io import parse_strict_json
from release_spec.normalize import canonical_json_digest
from scripts import flare_plan, flare_prerequisites, flare_preview

# Docker embeds the compacted profile in SecurityOpt. Hash parsed, canonical JSON
# here. The preflight checks the original file byte for byte against the release.
SECCOMP_JSON_SHA256 = "88fa0723f89a9e1818e6a038ad5ea4452cb34e6c454ffda3b81d310c38a2b3ef"
CACHE_OPTIONS = f"rw,nosuid,nodev,noexec,uid={UID},gid={GID},mode=0700,size=67108864"
NO_NEW_PRIVILEGES = "no-new-privileges=true"


def is_flare_plan(plan):
    """Identify the engine of an already validated launch plan."""
    return plan["schema_version"] in (7, 8)


def bind(plan, facts):
    """Only one Flare geometry and transport are supported by this adapter."""
    recipe = plan["spec"]["recipe"]
    selected = plan["selected_spec"]
    if "memory_estimate" in facts or plan["lifecycle_action"] not in ("start", "dry-run"):
        raise ValueError("Flare requires its own memory checks and a separate stop before restart")
    if (plan["served_name"] != recipe["engine"]["core"]["model_id"]
            or plan["master_port"] != flare_preview.RENDEZVOUS_PORT):
        raise ValueError("Flare requires the pinned model name and rendezvous port")
    flare.validate_api_port(plan["port"])
    changed = (selected != plan["spec"] or plan["port"] != flare_preview.API_PORT
               or "kv_cache_limit" in recipe["engine"])
    if changed:
        # Re-derive the entire document, including the source and package. The
        # effective ID alone does not cover the image repository or review.
        values = launch_settings.defaults(plan["spec"])
        defaults = launch_settings.defaults(selected)
        edits = {k: v for k, v in values.items() if v != defaults[k]}
        expected, _ = launch_settings.resolve_execution(selected, edits)
        if expected != plan["spec"]:
            raise ValueError("Flare settings cannot change the package, source or fixed recipe fields")
        if plan["lifecycle_action"] != "dry-run":
            raise ValueError("Changed Flare plans are for preview only")
        plan["flare_settings"] = {**values, "api_port": plan["port"]}
    root = site_directory(facts.get("flare_dir"))
    if plan["home_node_id"] not in {row["node_id"] for row in plan["ranks"]}:
        raise ValueError("Flare requires a confirmed home on the four-node ring")
    addresses = set()
    for row in plan["ranks"]:
        addr = ipaddress.IPv4Address(row["control_ip"])
        if (addr in addresses or addr.is_loopback or addr.is_unspecified or addr.is_link_local
                or addr.is_multicast or addr.is_reserved):
            raise ValueError("Flare needs four distinct IPv4 control addresses")
        addresses.add(addr)
        hcas = row["hcas"].split(",")
        if (len(hcas) != 4 or len(set(hcas)) != 4
                or any(not re.fullmatch(r"[A-Za-z0-9_.-]+", hca) for hca in hcas)):
            raise ValueError("Flare needs four distinct RoCE adapters on each rank")
        hub = PurePosixPath(row["hub_path"])
        if (any(c in row["hub_path"] for c in ',"') or str(hub) != row["hub_path"] or hub == PurePosixPath(root)
                or hub in PurePosixPath(root).parents or PurePosixPath(root) in hub.parents):
            raise ValueError("Flare needs separate, unambiguous snapshot and site mount paths")
    plan.update(schema_version=8 if changed else 7, flare_dir=root, api_auth=True,
                container_name="flare-cluster-" + plan["selected_spec_id"])


def template(plan, rank):
    recipe = plan["spec"]["recipe"]
    preview = {"recipe": recipe, "publisher_profile": flare.profile_name(recipe["engine"]["core"])}
    return flare_preview.rank_template(preview, rank, plan["ranks"][0]["control_ip"],
                                       sorted(plan["ranks"][rank]["hcas"].split(",")), api_port=plan["port"])


def snapshot_source(plan, rank):
    model = plan["spec"]["recipe"]["model"]
    hub = PurePosixPath(plan["ranks"][rank]["hub_path"])
    return hub / "snapshots" / model["model_commit"]


def rank_spec(plan, rank, labels):
    row = template(plan, rank)
    site = PurePosixPath(plan["flare_dir"])
    sources = {"local_snapshot": snapshot_source(plan, rank),
               "rank_config": site / FILES["rank_config"], "site_trust_store": site / FILES["publisher_trust"],
               "site_api_key": site / FILES["api_key"]}
    mounts = [{"source": str(sources[name]), "target": dest, "mode": "ro"}
              for name, dest in row["read_only_mount_targets"].items()]
    # The pinned image supplies argv[0]. Do not send credentials as arguments or environment.
    args = [*row["argv"][1:], "--core-cache", flare_plan.CORE_CACHE, "--offline"]
    return {"labels": labels, "mounts": mounts, "model_path": row["read_only_mount_targets"]["local_snapshot"],
            "engine_args": args}


def docker_options(plan):
    return ["--pull", "never", "--user", USER, "--read-only", "--stop-signal", "SIGTERM",
            "--cap-drop", "ALL", "--security-opt", NO_NEW_PRIVILEGES,
            "--stop-timeout", "60", "--security-opt", "seccomp=" + plan["flare_dir"] + "/" + FILES["seccomp"],
            "--tmpfs", flare_plan.CORE_CACHE + ":" + CACHE_OPTIONS]


def image_reference(spec):
    return spec["source"]["image_repository"] + "@" + spec["recipe"]["image_digest"]


def check_container(plan, rank, container, image):
    config = container["Config"]
    host = container.get("HostConfig") or {}
    ref = image_reference(plan["spec"])
    expected = {"image": ref, "runtime": {"stop_signal": "SIGTERM"}, "ranks": [template(plan, rank)]}
    if (container.get("Name") != "/" + plan["container_name"]
            or not re.fullmatch(r"[a-f0-9]{64}", str(container.get("Id")))
            or not flare_prerequisites.image_matches(expected, image) or config.get("Image") != ref
            or config.get("User") != USER or config.get("StopSignal") != "SIGTERM"
            or config.get("StopTimeout") != 60 or host.get("ReadonlyRootfs") is not True
            or host.get("AutoRemove") or host.get("PidMode") or host.get("VolumesFrom")
            or host.get("CapDrop") != ["ALL"]
            or host.get("GroupAdd") or host.get("DeviceCgroupRules") or host.get("Sysctls")
            or host.get("Tmpfs") != {flare_plan.CORE_CACHE: CACHE_OPTIONS}):
        raise ValueError(f"rank {rank}: Flare image, user, stop or filesystem policy differs")
    options = host.get("SecurityOpt")
    # Moby appends label=disable for host IPC. Recognize only that generated
    # suffix on the requested namespace with empty SELinux labels.
    if (isinstance(options, list) and len(options) == 3 and options[-1] == "label=disable"
            and host.get("IpcMode") == plan["spec"]["recipe"]["container"]["ipc_mode"] == "host"
            and container.get("ProcessLabel") == container.get("MountLabel") == ""):
        options = options[:-1]
    if not isinstance(options, list) or len(options) != 2 or NO_NEW_PRIVILEGES not in options:
        raise ValueError(f"rank {rank}: Flare security options differ")
    filters = [item[8:] for item in options if isinstance(item, str) and item.startswith("seccomp=")]
    if (len(filters) != 1 or canonical_json_digest(
            parse_strict_json(filters[0].encode(), label="system call filter")) != SECCOMP_JSON_SHA256):
        raise ValueError(f"rank {rank}: Flare system call filter differs")
    # The --tmpfs option appears under HostConfig.Tmpfs. Some daemons also
    # report it in Mounts. Only a matching tmpfs may use that destination.
    mounts = container.get("Mounts") or []
    cache = [m for m in mounts if m.get("Destination") == flare_plan.CORE_CACHE]
    if len(cache) > 1 or any(m.get("Type") != "tmpfs" or m.get("RW") is not True for m in cache):
        raise ValueError(f"rank {rank}: Flare cache differs")
    binds = [m for m in mounts if m not in cache]
    if any(m.get("Type") != "bind" for m in binds):
        raise ValueError(f"rank {rank}: Flare requires read-only bind mounts")
    return binds
