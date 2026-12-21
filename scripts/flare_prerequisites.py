"""Compare saved node observations with a freshly compiled Flare plan. No live probes."""
from __future__ import annotations

import re

from release_spec import flare_requirements as requirements
from model_library.catalog import age_seconds
from model_library.filesystem import NETWORK_FILESYSTEMS
from model_library.integrity import StorageError
from release_spec import flare, serving
from release_spec.flare_requirements import ARCH, HOST_ARCHITECTURES, OS, UID, USER
from release_spec.schema import IMAGE_DIGEST_RE
from scripts import topology_manifest as topology
from scripts.flare_node import trusted_entry as _trusted_entry


def image_matches(plan, image):
    """Compare one saved Docker image. Its config ID can differ from the manifest digest."""
    if isinstance(image, list) and len(image) == 1:
        image = image[0]
    if not isinstance(image, dict):
        serving.invalid("image_inspection", "expected exactly one Docker image")
    config = image.get("Config")
    descriptor = image.get("Descriptor")
    return (image.get("Os") == OS and image.get("Architecture") == ARCH
            and isinstance(image.get("Id"), str) and IMAGE_DIGEST_RE.fullmatch(image["Id"]) is not None
            and isinstance(image.get("RepoDigests"), list) and plan["image"] in image["RepoDigests"]
            and (descriptor is None or isinstance(descriptor, dict)
                 and descriptor.get("digest") == plan["image"].split("@")[1])
            and isinstance(config, dict) and config.get("Entrypoint") == [plan["ranks"][0]["argv"][0]]
            and config.get("User") in ("flare", USER)
            and config.get("StopSignal", "SIGTERM") == plan["runtime"]["stop_signal"]
            and config.get("Healthcheck") in (None, {})
            and config.get("Volumes") in (None, {}))


def template(plan_id, rank):
    """Only the plan binding is prefilled. Never copy a desired value into an observation."""
    service = ["gpu_idle", "service_absent", "ephemeral_tcp_bind"]
    if rank["rank"] == 0:
        service.extend(["api_port_free", "rendezvous_port_free", "api_key_file_readable", "api_key_nonempty"])
    else:
        service.append("route_to_rank_zero")
    return {
        "kind": flare.NODE_REPORT_KIND, "schema_version": flare.NODE_REPORT_SCHEMA_VERSION,
        "plan_id": plan_id, "node_id": rank["placement"]["node_id"], "rank": rank["rank"], "observed_at": None,
        "probe": None, "image": None, "doctor": None, "mem_available_bytes": None,
        "snapshot": dict.fromkeys(("manifest_id", "model_commit", "file_count", "total_bytes", "verification",
                                   "filesystem", "local", "readable", "envelope_sha256", "signatures_verified")),
        "runtime": dict.fromkeys(("uid", "gid", "memlock_soft", "memlock_hard", "core_cache_writable",
                                  "config_sha256", "cuda_driver_access", "rdma_access", "seccomp_sha256", "io_uring_setup",
                                  "io_uring_register", "io_uring_enter", "disk_read")),
        "trust": dict.fromkeys(("trusted_entry", "store_readable", "terms_accepted")),
        "service": dict.fromkeys(service),
    }


def index_reports(templates, reports):
    indexed = {}
    for report in reports:
        if not templates:
            serving.invalid("node_report", "supply a saved topology before adding node reports")
        if not isinstance(report, dict):
            serving.invalid("node_report", "expected a node report")
        index = serving.integer(report.get("rank"), "node_report.rank")
        if index >= len(templates) or index in indexed:
            serving.invalid("node_report.rank", "expected at most one report per planned rank")
        expected = templates[index]
        serving.closed(report, set(expected), "node_report")
        for key in ("kind", "schema_version", "plan_id", "node_id"):
            if type(report[key]) is not type(expected[key]) or report[key] != expected[key]:
                serving.invalid("node_report." + key, "report does not match the current plan and rank")
        for key in ("runtime", "trust", "snapshot", "service"):
            serving.closed(report[key], set(expected[key]), "node_report." + key)
        try:
            if report["observed_at"] is not None and age_seconds(report["observed_at"]) is None:
                serving.invalid("node_report.observed_at", "a saved observation cannot be in the future")
        except (StorageError, OverflowError) as exc:
            raise serving.SpecValidationError("node_report.observed_at", "expected a timestamp with timezone") from exc
        indexed[index] = report
    return indexed


def _probe_matches(raw, node, placement, platform):
    if (not isinstance(raw, dict) or type(raw.get("probe_schema_version")) is not int
            or raw.get("node_id") != node["node_id"] or raw.get("control") != node["control"]
            or raw.get("arch") not in platform["architectures"] or raw.get("arch") not in HOST_ARCHITECTURES
            or raw.get("gpu") != platform["gpu_name"]
            or raw.get("reject_reasons") != [] or not isinstance(raw.get("rdma"), list)
            or not all(raw.get(k) is True for k in ("qualified", "docker_ok", "docker_nvidia"))):
        return False
    try:
        probe = topology.normalize_probe(raw, "node_report.probe")
        if probe["ssh_host_keys"] and probe["ssh_host_keys"] != node["ssh_host_keys"]:
            return False
        for rail in placement["rails"]:
            candidates = [adapter for adapter in probe["rdma"] if adapter["hca"] == rail["hca"]]
            if (len(candidates) != 1 or candidates[0]["netdev"] != rail["netdev"]
                    or f"{rail['ip']}/{rail['prefix']}" not in candidates[0]["cidrs"]):
                return False
        return True
    except (ValueError, TypeError, AttributeError, KeyError):
        return False


def doctor_message(report, default="Flare diagnostics for GPU 0 and the four RoCE links"):
    """Explain a warning without echoing private diagnostic text or identifiers."""
    checks = report.get("checks") if isinstance(report, dict) else None
    if isinstance(checks, list) and any(isinstance(c, dict) and c.get("status") == "warn" for c in checks):
        return "Flare doctor reported a warning. Check the GPU and network before Start."
    return default


def _doctor_matches(report, placement, platform):
    """Both versions can return ok with warnings and unverified checks."""
    if (not isinstance(report, dict) or report.get("platform") != OS or report.get("ok") is not True
            or report.get("all_verified") is not True or report.get("interconnect") != "single_gpu"
            or report.get("pcie_tp_checks_required") is not False):
        return False
    gpus, checks = report.get("gpus"), report.get("checks")
    if (not isinstance(gpus, list) or len(gpus) != 1 or not isinstance(gpus[0], dict)
            or gpus[0].get("name") != platform["gpu_name"] or type(gpus[0].get("index")) is not int
            or gpus[0]["index"] != 0 or not isinstance(gpus[0].get("uuid"), str) or not gpus[0]["uuid"].strip()
            or not isinstance(checks, list)
            or any(not isinstance(c, dict) or c.get("status") not in ("pass", "not_applicable") for c in checks)):
        return False
    cx7 = [c for c in checks if c.get("id") == "spark.cx7"]
    if len(cx7) != 1 or cx7[0]["status"] != "pass" or not isinstance(cx7[0].get("actual"), str):
        return False
    # The Spark diagnostic in doctor/spark.rs prints "hca (netdev, ip/prefix, MTU n)".
    actual = re.sub(r", MTU [0-9]+\)", ")", cx7[0]["actual"])
    expected = [f"{r['hca']} ({r['netdev']}, {r['ip']}/{r['prefix']})" for r in placement["rails"]]
    return sorted(re.split(r"(?<=\)), ", actual)) == sorted(expected)


def _compare(actual, expected):
    """Preserve explicit mismatches even when a different field was not observed."""
    missing = False
    for name, value in expected.items():
        if actual[name] is None:
            missing = True
        elif type(actual[name]) is not type(value) or actual[name] != value:
            return False
    return None if missing else True


def _all_true(row, *keys):
    return _compare(row, dict.fromkeys(keys, True))


def checks(plan, rank, node, platform, report):
    """Yield a stable check ID, expected condition and result. None means no observation."""
    if report is None:
        yield "report", "Supply a saved node report.", None
        return
    placement = rank["placement"]
    yield "observed", "Observation time with a time zone", True if report["observed_at"] else None
    yield "probe", "Node identity, GB10, Docker and the four planned links", (
        None if report["probe"] is None else _probe_matches(report["probe"], node, placement, platform))
    yield "image", "Local ARM64 image with the pinned digest and Flare entrypoint", (
        None if report["image"] is None else image_matches(plan, report["image"]))
    yield "doctor", doctor_message(report["doctor"]), (
        None if report["doctor"] is None else _doctor_matches(report["doctor"], placement, platform))
    saved = report["snapshot"]
    yield "snapshot", "Full SHA-256 verification against the selected snapshot", _compare(saved, {
        "manifest_id": plan["snapshot_manifest_id"], "model_commit": plan["model_commit"],
        "file_count": plan["snapshot_file_count"], "total_bytes": plan["snapshot_bytes_per_node"],
        "verification": "sha256",
    })
    fs = saved["filesystem"]
    local = _all_true(saved, "local", "readable")
    if fs is not None and (not isinstance(fs, str) or not re.fullmatch("[a-z0-9_.-]+", fs)
                           or fs in NETWORK_FILESYSTEMS or fs in ("unknown", "none")):
        local = False
    yield "storage", f"Local snapshot readable by user {UID}", None if fs is None and local else local
    yield "signature", "Verified core signatures and matching envelope", _compare(saved, {
        "envelope_sha256": plan["envelope_sha256"], "signatures_verified": True,
    })
    access = report["runtime"]
    yield "runtime", f"User and group {UID} with unlimited locked memory", _compare(access, {
        "uid": plan["runtime"]["uid"], "gid": plan["runtime"]["gid"], "memlock_soft": -1, "memlock_hard": -1,
    })
    yield "driver", "CUDA driver access inside the container", _all_true(access, "cuda_driver_access")
    yield "mounts", "Writable core cache and RDMA device access", (
        _all_true(access, "core_cache_writable", "rdma_access"))
    yield "config", "Readable rank configuration with the planned SHA-256 digest", (
        _compare(access, {"config_sha256": rank["rank_config_sha256"]}))
    yield "seccomp", "Selected system call filter inside the container", (
        _compare(access, {"seccomp_sha256": plan["runtime"]["seccomp_sha256"]}))
    yield "io-uring", "Successful io_uring setup, registration and queue operation", (
        _all_true(access, "io_uring_setup", "io_uring_register", "io_uring_enter"))
    yield "disk", "Successful data read from the serving disk", _all_true(access, "disk_read")
    trust = report["trust"]
    entry = trust["trusted_entry"]
    yield "publisher", "Existing trusted entry for this publisher and key", (
        None if entry is None else _trusted_entry(plan, entry))
    yield "acceptance", "Readable trust store and prior acceptance of the terms", (
        _all_true(trust, "store_readable", "terms_accepted"))
    available = report["mem_available_bytes"]
    subtotal = rank["memory"]["subtotal_bytes"]
    yield "memory", f"Available memory above {subtotal} bytes before dynamic allocations", (
        None if available is None else serving.integer(available, "node_report.mem_available_bytes") > subtotal)
    service = report["service"]
    yield "service", "Idle GPU with no running Pulsar-managed container", (
        _all_true(service, "service_absent", "gpu_idle"))
    yield "tcp-bind", "Permission to bind a temporary TCP port on all IPv4 interfaces", (
        _all_true(service, "ephemeral_tcp_bind"))
    if rank["rank"] == 0:
        yield "ports", "Free API and rendezvous ports", (
            _all_true(service, "api_port_free", "rendezvous_port_free"))
        yield "authentication", "Readable API key file with a nonempty key", (
            _all_true(service, "api_key_file_readable", "api_key_nonempty"))
    else:
        yield "route", "Route to rank zero", _all_true(service, "route_to_rank_zero")


# Applicability describes the affected operation. A check never authorizes it.
OPERATIONS = {
    "identity": ("model.acquire", "model.prepare", "start"),
    "space_for_new_copy": ("model.prepare",),
    "destination_mount_writable": ("model.prepare",),
    "destination_filesystem": ("model.prepare", "start"),
    "uid_mapping": ("model.prepare", "start"),
    "snapshot_access": ("model.prepare", "start"),
    "storage": ("model.prepare", "start"),
    "snapshot": ("model.prepare", "start"),
}


def operations(name):
    return OPERATIONS.get(name, ("start",))


MESSAGES = {
    "ok": "The observed metadata meets this requirement.",
    "parent_missing": "The parent configuration directory is missing.",
    "directory_missing": "The site directory is missing.",
    "file_missing": "The required file is missing.",
    "access_denied": "Check directory traversal and file read access.",
    "unsafe_permissions": "Check the permissions on this object.",
    "unsafe_path": "Check the path for links or invalid components.",
    "invalid_file_type": "Use a regular file.",
    "file_empty": "The required file is empty.",
    "file_too_large": "The site file exceeds the size limit.",
    "uid_unmapped": f"The host has no mapping for user {requirements.UID}.",
    "uid_remapped": f"The host maps user {requirements.UID} to another identity.",
    "uid_conflict": f"The preparation account must differ from user {requirements.UID}.",
    "read_only": "The destination for a new copy is read-only.",
    "network_filesystem": "Use local storage for serving files.",
    "observation_unavailable": "Could not verify this requirement.",
    "prerequisite_failed": "Check the site directory first.",
    "content_mismatch": "The contents differ from the approved configuration.",
    "invalid_format": "The file format is invalid.",
}
UNKNOWN = "observation_unavailable"
SKIPPED = "prerequisite_failed"


def site_results(rank, raw, *, full=False):
    """Discard malformed observations, including unexpected private text."""
    keys = requirements.site_files(rank)
    shared = {"ok", UNKNOWN, "access_denied", "unsafe_path", "unsafe_permissions"}
    file_codes = shared | {"invalid_file_type", "file_missing", "file_too_large", "file_empty"}
    if full:
        file_codes.update(("invalid_format", "content_mismatch"))
    allowed = {"uid_mapping": {"ok", UNKNOWN, "uid_unmapped", "uid_remapped", "uid_conflict"},
               "site_directory": shared | {"parent_missing", "directory_missing"},
               **dict.fromkeys(keys, file_codes)}
    if not isinstance(raw, dict) or raw.keys() != allowed.keys():
        raw = {}
    results = {}
    for key, valid in allowed.items():
        reason = raw.get(key)
        if key in keys and results["site_directory"] != "ok":
            results[key] = SKIPPED
        else:
            results[key] = reason if isinstance(reason, str) and reason in valid else UNKNOWN
    return results


def site_rows(rank, raw, storage):
    """Storage describes a prospective destination. Prepare still checks the actual copy."""
    checks = site_results(rank, raw)
    storage = storage or {}
    fs = storage.get("filesystem")
    checks["destination_filesystem"] = (
        UNKNOWN if fs in (None, "unknown", "none") else "network_filesystem" if fs in NETWORK_FILESYSTEMS else "ok")
    checks["destination_mount_writable"] = {None: UNKNOWN, True: "read_only", False: "ok"}[storage.get("read_only")]
    for key, reason in checks.items():
        outcome = "not_run" if reason in (UNKNOWN, SKIPPED) else "pass" if reason == "ok" else "fail"
        yield {"id": key, "rank": rank, "outcome": outcome, "reason": reason,
               "blocks": list(operations(key)), "message": MESSAGES[reason],
               **({"depends_on": ["site_directory"]} if reason == SKIPPED else {})}
