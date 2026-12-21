"""Preflight a validated Flare launch plan on the same ring as the host checks."""
from __future__ import annotations

import hashlib
import math
from pathlib import Path
import sys

from release_spec import flare, serving, flare_requirements as requirements
from scripts import container_runtime, flare_live, flare_plan, flare_preview, flare_prerequisites, flare_runtime
from scripts.platform_reference import load_current_platform


# Run inside the pinned image as the same UID and GID as the service.
# Find checks access including ACLs. No path or file content becomes shell
# code or output. This script is one argument on the line-based transport.
CHECK_READ_ACCESS = (
    r'bad=$(/usr/bin/find "$1" \( ! -readable -o \( -type d ! -executable \) '
    r'-o ! \( -type f -o -type d \) \) -printf x -quit) || exit 71; '
    r'[ -z "$bad" ] || exit 71; shift; exec "$@"'
)


def targets(plan, ring):
    saved, devices = flare_preview.checked_ring(ring)
    placements = flare_plan._placement(saved, devices)
    platform = load_current_platform()
    if (plan["topology_id"] != saved["topology_id"] or platform["platform_id"] != flare.GEOMETRY["platform_id"]
            or platform["gpu_name"] != "NVIDIA GB10" or platform["accelerators_per_node"] != 1
            or not set(requirements.HOST_ARCHITECTURES).intersection(platform["architectures"])):
        raise ValueError("Flare requires the original GB10 platform and saved ring")
    spec = plan["spec"]
    recipe = spec["recipe"]
    rows = []
    for index, (row, node, placement) in enumerate(zip(plan["ranks"], saved["nodes"], placements, strict=True)):
        if (row["node_id"] != node["node_id"] or row["control_ip"] != placement["control_ip"]
                or row["control_if"] != placement["control_interface"]
                or row["ssh_host"] != node["ssh_host"] or row["hostname"] != node["hostname"]
                or sorted(row["hcas"].split(",")) != placement["devices"]):
            raise ValueError(f"rank {index} differs from the saved ring order or interfaces")
        template = flare_runtime.template(plan, index)
        site = {"core": recipe["engine"]["core"], "publisher_name": recipe["package"]["publisher_name"],
                "snapshot": str(flare_runtime.snapshot_source(plan, index)),
                "config_sha256": hashlib.sha256(template["rank_config_toml"].encode()).hexdigest(),
                "seccomp_sha256": flare.SECCOMP_SHA256, "directory": plan["flare_dir"]}
        rows.append({**template, "placement": placement, "site": site})
    return {"image": flare_runtime.image_reference(spec), "ranks": rows,
            "snapshot_bytes_per_node": recipe["model"]["snapshot_manifest"]["total_bytes"],
            "runtime": {"api_port": plan["port"], "rendezvous_port": plan["master_port"], "stop_signal": "SIGTERM"}}


def host_failures(plan, ring, directory, target, reserve_gib, *, before_stop=False):
    """Use fresh site observations only. The model library has already located every prepared copy."""
    platform = load_current_platform()
    memory = platform["memory"]
    if not math.isfinite(reserve_gib) or reserve_gib < 0:
        raise ValueError("invalid system memory reserve")
    reserve = max(reserve_gib, memory["min_os_buffer_gib"]) * flare_plan.GIB
    totals = plan["spec"]["recipe"]["package"]["memory_subtotals"]
    nodes, probes, image_ids = [], [], set()
    failures = []
    for row, node in zip(target["ranks"], ring["nodes"], strict=True):
        index = row["rank"]
        report = flare_prerequisites.template(plan["plan_id"], row)
        observed = flare_live._report(directory, target, node, report)
        nodes.append(observed)
        if observed["status"] != "observed":
            failures.append(f"rank {index} observation")
            continue
        probes.append(report["probe"])
        if not flare_prerequisites._probe_matches(report["probe"], node, row["placement"], platform):
            failures.append(f"rank {index} platform or links")
        if not report["image"] or not flare_prerequisites.image_matches(target, report["image"]):
            failures.append(f"rank {index} pinned image")
        else:
            image_ids.add(report["image"]["Id"])
        service = report["service"]
        if before_stop:
            # Full observation proves the reviewed container on each rank.
            # Refuse any other running container before giving up the service.
            facts = observed["facts"]
            if facts["running_containers"] != 1 or facts["managed_containers"] != 1:
                failures.append(f"rank {index} expected only the recorded Flare container")
        for name in ("gpu_idle", "service_absent", "route_to_rank_zero", "api_port_free", "rendezvous_port_free"):
            if before_stop and name != "route_to_rank_zero" and service.get(name) is False:
                # Occupied resources need an unconditional recheck at Start.
                continue
            if name in service and service[name] is not True:
                failures.append(f"rank {index} {name}")
        raw = serving.load_json(directory / f"host-{index}")
        results = flare_prerequisites.site_results(index, raw.get("site_reasons"), full=True)
        verified = raw.get("site")
        if not isinstance(verified, dict):
            verified = {}
        for name, reason in results.items():
            if reason == flare_prerequisites.SKIPPED:
                continue
            if name in requirements.FILES and verified.get(name) is not True and reason == "ok":
                reason = flare_prerequisites.UNKNOWN
            if reason != "ok":
                failures.append(f"rank {index} {name} ({reason}. {flare_prerequisites.MESSAGES[reason]})")
        if verified.get("snapshot_access") is not True:
            failures.append(f"rank {index} snapshot_access (check user {requirements.UID} access to the snapshot "
                            "directory and model.safetensors)")
        available = report["mem_available_bytes"]
        floor = max(totals[index] + reserve, memory["hard_floor_available_gib"] * flare_plan.GIB)
        if available is None or (not before_stop and available <= floor):
            failures.append(f"rank {index} available memory")
    if len(image_ids) > 1:
        failures.append("image IDs differ")
    if len(probes) == 4 and any(len(peers) != 2 for peers in flare_live.topology_manifest.cabled_neighbours(probes)):
        failures.append("unexpected ring links")
    checks = flare_live.host_checks(target, nodes, flare_live.fabric(directory, ring))
    for check in checks:
        if "start" in flare_prerequisites.operations(check["id"]) and check["outcome"] != "pass":
            prefix = "" if check["rank"] is None else f"rank {check['rank']} "
            failures.append(prefix + check["id"])
    return failures


def diagnostic_argv(plan, index, operation):
    """Use fixed diagnostics with no credentials. Check mount access before reading signed metadata."""
    rank = container_runtime.rank_spec(plan, index)
    args = ["run", "--rm", "--network", "none" if operation == "inspect" else "host",
            "--entrypoint", "/usr/bin/timeout", "--no-healthcheck", *flare_runtime.docker_options(plan)]
    if operation == "doctor":
        args += ["--gpus", "all", "--device", "/dev/infiniband", "--ulimit", "memlock=-1:-1"]
    for mount in rank["mounts"]:
        if mount["target"] == flare_preview.API_KEY:
            continue
        if operation == "doctor" and mount["target"] != flare_preview.CONFIG:
            continue
        args += ["--mount", f"type=bind,src={mount['source']},dst={mount['target']},readonly"]
    args += [flare_runtime.image_reference(plan["spec"]), "--kill-after=5", "120"]
    if operation == "inspect":
        args += ["/bin/sh", "-c", CHECK_READ_ACCESS, "check-snapshot", rank["model_path"]]
    args += ["/usr/local/bin/flare", "--config", flare_preview.CONFIG, operation]
    if operation == "doctor":
        return [*args, "--gpus", "0", "--json"]
    core = plan["spec"]["recipe"]["engine"]["core"]
    return [*args, rank["model_path"] + "/model.safetensors", "--graphs", "--frontend", "--json",
            "--tensor-parallel", "4", "--deployment", core["deployment_id"], "--trust-store", flare_preview.TRUST,
            "--publisher-keys", rank["model_path"] + "/" + flare.profile_name(core), "--core-cache", flare_plan.CORE_CACHE]


def _inspection_facts(saved, index):
    """Read only comparable fields from the verified Flare deployment (runtime_core/describe.rs)."""
    def section(parent, name):
        value = parent.get(name)
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError(f"rank {index} invalid Flare {name} report")
        return value

    facts = {}
    frontend = section(saved, "frontend")
    for name in ("prompt_encoder", "tools", "reasoning"):
        value = frontend.get(name) if name == "prompt_encoder" else section(frontend, name).get("kind")
        if value is None or value == "UNKNOWN":
            continue
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"rank {index} invalid Flare {name} report")
        facts[name] = value
    for name in ("max_sequence_tokens", "prefill_chunk_size"):
        value = saved["model"].get(name)
        if value is not None:
            facts[name] = serving.integer(value, f"rank {index} Flare {name}", 1)

    # Range-free sampling parameters are fixed at their declared defaults.
    sampling = section(saved, "sampling_defaults")
    ranges = section(sampling, "ranges")
    for name in ("temperature", "top_k", "top_p", "min_p", "repetition_penalty", "presence_penalty",
                 "frequency_penalty"):
        if ranges.get(name) is not None:
            bounds = section(ranges, name)
            limits = bounds.get("min"), bounds.get("max")
        elif sampling.get(name) is not None:
            limits = sampling[name], sampling[name]
        else:
            continue
        types = (int,) if name == "top_k" else (int, float)
        if (any(type(v) not in types or not -math.inf < v < math.inf for v in limits)
                or limits[0] > limits[1]):
            raise ValueError(f"rank {index} invalid Flare {name} limits")
        facts[name] = limits
        default = sampling.get(name)
        if default is not None:
            if type(default) not in types or not limits[0] <= default <= limits[1]:
                raise ValueError(f"rank {index} invalid Flare {name} default")
            facts[name + " default"] = default
    return facts


def verify_diagnostics(plan, directory, target):
    recipe = plan["spec"]["recipe"]
    platform = load_current_platform()
    gpu_ids = set()
    observed = {}
    for row in target["ranks"]:
        index = row["rank"]
        doctor = serving.load_json(directory / f"doctor-{index}")
        if not flare_prerequisites._doctor_matches(doctor, row["placement"], platform):
            message = flare_prerequisites.doctor_message(doctor, "Flare diagnostics failed")
            raise ValueError(f"rank {index} {message}")
        gpu_ids.add(doctor["gpus"][0]["uuid"].strip().lower())
        saved = serving.load_json(directory / f"inspect-{index}")
        binding, _ = flare.inspection_binding(recipe, saved, recipe["package"]["publisher_name"])
        if binding != recipe["package"]:
            raise ValueError(f"rank {index} signed package differs from the frozen spec")
        for name, value in _inspection_facts(saved, index).items():
            if observed.setdefault(name, value) != value:
                raise ValueError(f"rank {index} Flare {name} conflicts with another rank. Investigate before Start.")
    if len(gpu_ids) != 4:
        raise ValueError("Flare did not identify four distinct GPUs")
    limit = flare.cache_setting(recipe["engine"])
    chunk = observed.get("prefill_chunk_size")
    if limit["mode"] == "shared_tokens" and chunk is not None and limit["tokens"] < chunk:
        raise ValueError("Flare shared cache budget is below the signed prefill chunk size")


def main(action, plan_file, topology, work, *args):
    plan = container_runtime.validate_plan(serving.load_json(plan_file))
    if not container_runtime.is_flare_plan(plan):
        raise ValueError("expected a Flare launch plan")
    ring = serving.load_json(topology)
    directory = Path(work)
    target = targets(plan, ring)
    if action == "targets":
        flare_live.write_targets(directory, ring, target)
    elif action in ("hosts", "before-stop"):
        failures = host_failures(plan, ring, directory, target, float(args[0]), before_stop=action == "before-stop")
        if failures:
            raise ValueError(", ".join(failures))
    elif plan["lifecycle_action"] != "start":
        raise ValueError("a dry run cannot execute Flare diagnostics")
    elif action in ("doctor", "inspect"):
        print(*diagnostic_argv(plan, int(args[0]), action), sep="\n")
    elif action == "verify":
        verify_diagnostics(plan, directory, target)
    else:
        raise ValueError("unknown Flare check")


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (ValueError, KeyError, TypeError, AttributeError, OSError, IndexError) as exc:
        # Raw Docker or inspection data must never appear in an operator error.
        detail = str(exc) if type(exc) is ValueError else "invalid or incomplete observation"
        sys.exit("Flare preflight failed. " + detail)
