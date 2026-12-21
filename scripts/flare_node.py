"""Read-only host observations for Flare. The controller sends this file on stdin."""
import base64
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import resource
import stat
import subprocess
import tomllib
import sys
from contextlib import contextmanager

# The transport prepends the same dependency-free module on every node.
if __name__ == "__main__":
    import __main__ as requirements
else:
    from release_spec import flare_requirements as requirements


def output(*argv):
    """Preserve the difference between a failed command and an empty list."""
    try:
        return subprocess.check_output(argv, text=True, timeout=12, stdin=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL).strip()
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return None


def read(path):
    try:
        return Path(path).read_text().strip()
    except (OSError, UnicodeError):
        return None


def number(value):
    return int(value) if value and value.isascii() and value.isdecimal() else None


def memory():
    rows = re.findall(r"^(MemTotal|MemAvailable):\s+(\d+) kB$", read("/proc/meminfo") or "", re.M)
    return {name: int(value) * 1024 for name, value in rows}


def storage(view_root):
    """Sample the filesystem at the configured prepared-copy root, without creating it."""
    root = Path(view_root or os.environ.get("PULSAR_HOT_ROOT") or Path.home()/".cache/pulsar-inference-stack/views")
    if not root.is_absolute():
        return None
    try:
        target = path = root.resolve()
        while True:
            try:
                path.stat()
                break
            except FileNotFoundError:
                if path == path.parent:
                    return None
                path = path.parent
        if not path.is_dir():
            return None
        space = os.statvfs(path)
    except (OSError, RuntimeError):
        return None
    kind = output("findmnt", "-n", "-o", "FSTYPE", "-T", str(path))
    return {"root_exists": path == target, "filesystem": kind, "total_bytes": space.f_blocks * space.f_frsize,
            "free_bytes": space.f_bavail * space.f_frsize, "read_only": bool(space.f_flag & os.ST_RDONLY)}


def tcp_port_state(port):
    """Distinguish TIME_WAIT only when both TCP tables are complete."""
    complete = True
    closing = False
    for name in ("tcp", "tcp6"):
        lines = (read("/proc/net/" + name) or "").splitlines()
        if not lines or "local_address" not in lines[0]:
            complete = False
        for row in lines[1:]:
            fields = row.split()
            if len(fields) < 4 or not re.fullmatch(r"[0-9A-Fa-f]+:[0-9A-Fa-f]{4}", fields[1]):
                complete = False
            elif int(fields[1].split(":")[1], 16) == port:
                if fields[3] != "06":  # Linux TCP_TIME_WAIT
                    return "busy"
                closing = True
    if closing:
        return "closing" if complete else "busy"
    return "free" if complete else "unknown"


def tcp_in_use(port):
    """A passive observation. A closing connection still occupies its port."""
    state = tcp_port_state(port)
    return None if state == "unknown" else state != "free"


def route(request):
    raw = output("ip", "-j", "-4", "route", "get", request["head"])
    try:
        rows = json.loads(raw) if raw else None
    except ValueError:
        return None
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return None
    result = rows[0]
    if result.get("type") in ("blackhole", "unreachable", "prohibit"):
        return False
    if not result.get("dev") or not result.get("prefsrc"):
        return None
    return (result["dev"] == request["control_interface"] and result["prefsrc"] == request["control_ip"]
            and result.get("dst") == request["head"])


def rail(endpoint, sysfs=Path("/sys/class"), devices=Path("/dev/infiniband")):
    # Flare v0.7.4, helios/src/execution/roce_fabric.rs. It chooses the first
    # IPv4 RoCEv2 GID in this order, even if another index has the desired IP.
    if any(endpoint[key] in (".", "..") or not re.fullmatch(r"[A-Za-z0-9_.:@+-]+", endpoint[key])
           for key in ("hca", "netdev")):
        raise ValueError("invalid network interface")
    adapter = sysfs/"infiniband"/endpoint["hca"]
    port = adapter/"ports/1"
    index = match = None
    for candidate in (3, *range(3), *range(4, 16)):
        if (read(port/f"gid_attrs/types/{candidate}") or "").lower() != "roce v2":
            continue
        value = read(port/f"gids/{candidate}") or ""
        if len(value.replace(":", "")) != 32:
            continue
        try:
            address = ipaddress.IPv6Address(value).ipv4_mapped
        except ValueError:
            continue
        if address is not None:
            index = candidate
            name = read(port/f"gid_attrs/ndevs/{index}")
            match = name == endpoint["netdev"] and str(address) == endpoint["ip"] if name else None
            break
    state = read(port/"state")
    vendor, device = (read(adapter/"device"/key) for key in ("vendor", "device"))
    try:
        verbs = [p.name for p in (adapter/"device/infiniband_verbs").iterdir()
                 if re.fullmatch(r"uverbs[0-9]+", p.name)]
        present = any((devices/name).is_char_device() for name in verbs)
    except OSError:
        present = None
    return {"active": "ACTIVE" in state.split() if state else None, "gid_index": index, "matches_endpoint": match,
            "cx7": (vendor, device) == ("0x15b3", "0x1021") if vendor and device else None,
            "uverbs_present": present, "mtu": number(read(sysfs/"net"/endpoint["netdev"]/"mtu"))}


def gpu():
    info = output("nvidia-smi", "--query-gpu=driver_version,compute_cap", "--format=csv,noheader,nounits")
    fields = re.fullmatch(r"([0-9.]+),\s*([0-9.]+)", info or "")
    pids = output("nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader,nounits")
    count = None
    if pids is not None and all(number(pid.strip()) is not None for pid in pids.splitlines()):
        count = len(pids.splitlines())
    return {"count": len(info.splitlines()) if info is not None else None,
            "driver_version": fields[1] if fields else None, "compute_capability": fields[2] if fields else None,
            "compute_processes": count}


def image_summary(data, reference):
    """Keep the fields the planner checks. Never return arbitrary image metadata or commands."""
    if not isinstance(data, dict) or not isinstance(data.get("Config"), dict):
        return None
    def digest(value):
        return value if isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value) else None

    config = data["Config"]
    summary = {"Os": requirements.OS if data.get("Os") == requirements.OS else None,
               "Architecture": requirements.ARCH if data.get("Architecture") == requirements.ARCH else None,
               "Id": digest(data.get("Id"))}
    refs = data.get("RepoDigests")
    summary["RepoDigests"] = [reference] if isinstance(refs, list) and reference in refs else []
    if data.get("Descriptor") is not None:
        descriptor = data["Descriptor"]
        value = descriptor.get("digest") if isinstance(descriptor, dict) else None
        summary["Descriptor"] = {"digest": digest(value)}
    user = config.get("User")
    entry = config.get("Entrypoint")
    fields = {"User": user if user in ("flare", requirements.USER) else None,
              "Entrypoint": entry if entry == ["/usr/local/bin/flare"] else []}
    if "StopSignal" in config:
        fields["StopSignal"] = "SIGTERM" if config["StopSignal"] == "SIGTERM" else None
    for key in ("Volumes", "Healthcheck"):
        if config.get(key) not in (None, {}):
            fields[key] = {"present": True}
    summary["Config"] = fields
    return summary


def image(reference):
    # Inspect by exact local name. An inspect failure alone cannot establish absence.
    raw = output("docker", "image", "inspect", "--format", "{{json .}}", reference)
    if raw is not None:
        try:
            summary = image_summary(json.loads(raw), reference)
            return summary, "inspected" if summary is not None else "unknown"
        except ValueError:
            return None, "unknown"
    rows = output("docker", "image", "ls", "--all", "--digests", "--no-trunc", "--format",
                  "{{.ID}}|{{.Repository}}@{{.Digest}}")
    if rows is None:
        return None, "unknown"
    digest = reference.split("@")[1]
    seen = False
    for row in rows.splitlines():
        ident, _, name = row.partition("|")
        if (not re.fullmatch(r"sha256:[0-9a-f]{64}", ident) or name == reference
                or not re.fullmatch(r"[^@\s]+@(?:<none>|sha256:[0-9a-f]{64})", name)):
            return None, "unknown"
        if ident == digest or name.endswith("@" + digest):
            seen = True
    return {}, "digest_only" if seen else "missing"


def docker(reference):
    # A remote Docker context cannot establish facts about this node.
    endpoint = os.environ.get("DOCKER_HOST")
    if not endpoint or os.environ.get("DOCKER_CONTEXT"):
        endpoint = output("docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    if not endpoint or not endpoint.startswith("unix:///"):
        return None, "unknown", None, None
    rows = output("docker", "ps", "--format", '{{.ID}}|{{.Label "io.pulsar.gb10.managed"}}')
    total = managed = None
    if rows is not None and all(re.fullmatch(r"[0-9a-f]+\|.*", row) for row in rows.splitlines()):
        total = len(rows.splitlines())
        managed = sum(row.partition("|")[2].lower() == "true" for row in rows.splitlines())
    inspection, status = image(reference)
    return inspection, status, total, managed


def trusted_entry(plan, entry):
    core = plan["core"]
    identity = "profile" if core["publisher_namespace"] == "local-development" else "huggingface.co"
    if (not isinstance(entry, dict) or set(entry) != {"namespace", "name", "public_key", "identity", "fingerprint"}
            or entry.get("namespace") != core["publisher_namespace"]
            or entry.get("name") != plan["publisher_name"] or entry.get("identity") != identity
            or entry.get("fingerprint") != core["publisher_key_sha256"]
            or not isinstance(entry.get("public_key"), str) or not re.fullmatch("[0-9a-f]{64}", entry["public_key"])):
        return False
    return hashlib.sha256(bytes.fromhex(entry["public_key"])).hexdigest() == entry["fingerprint"]


CONTAINER_UID = requirements.UID


def possible_access(info, bits):
    """Reject definite denials. Named ACLs may grant access up to the group mask."""
    if info.st_uid == CONTAINER_UID:
        return (info.st_mode >> 6) & bits == bits
    return (info.st_mode >> 3) & bits == bits or info.st_mode & bits == bits


def snapshot_access(snapshot):
    """A bind mount starts at the snapshot root. No tensor files are opened."""
    try:
        path = Path(snapshot)
        if not path.is_absolute() or path.resolve(strict=True) != path:
            return False
        fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            info = os.stat("model.safetensors", dir_fd=fd, follow_symlinks=False)
            return (possible_access(os.fstat(fd), requirements.DIRECTORY_RIGHTS) and stat.S_ISREG(info.st_mode)
                    and possible_access(info, requirements.FILE_RIGHTS))
        finally:
            os.close(fd)
    except (OSError, ValueError, RuntimeError):
        return False


class SiteError(ValueError):
    """Only fixed reason codes may cross the observation boundary."""


@contextmanager
def open_site_directory(directory):
    """Walk by descriptor. A replaced ancestor cannot redirect the next lookup."""
    if not directory or requirements.site_directory(directory) != directory:
        raise SiteError("unsafe_path")
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    try:
        parts = Path(directory).parts[1:]
        for i, part in enumerate(parts):
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                raise SiteError("directory_missing" if i == len(parts) - 1 else "parent_missing") from None
            except NotADirectoryError:
                raise SiteError("unsafe_path") from None
            os.close(fd)
            fd = child
        if os.fstat(fd).st_mode & 0o022:
            raise SiteError("unsafe_permissions")
        if not os.access(".", os.X_OK, dir_fd=fd, effective_ids=True):
            raise SiteError("access_denied")
        yield fd
    finally:
        os.close(fd)


def file_policy(info, *, private, mounted):
    if stat.S_ISLNK(info.st_mode):
        raise SiteError("unsafe_path")
    if not stat.S_ISREG(info.st_mode):
        raise SiteError("invalid_file_type")
    if info.st_nlink != 1:
        raise SiteError("unsafe_path")
    if info.st_mode & (0o027 if private else 0o022):
        raise SiteError("unsafe_permissions")
    if mounted and not possible_access(info, requirements.FILE_RIGHTS):
        raise SiteError("access_denied")
    if not info.st_size:
        raise SiteError("file_empty")
    if info.st_size > 65536:
        raise SiteError("file_too_large")


def read_site_file(parent, name, info):
    """Open the observed regular file only. Do not read a replacement or a device."""
    fd = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    try:
        pinned = os.fstat(fd)
        if not os.path.samestat(pinned, info) or pinned.st_ctime_ns != info.st_ctime_ns:
            raise SiteError("observation_unavailable")
        with open(f"/proc/self/fd/{fd}", "rb") as stream:
            data = stream.read(65537)
        current = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if (len(data) != info.st_size or not os.path.samestat(current, info)
                or current.st_ctime_ns != info.st_ctime_ns):
            raise SiteError("observation_unavailable")
        return data
    finally:
        os.close(fd)


def site_file(directory, name, *, private=False, mounted=False):
    with open_site_directory(directory) as parent:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if stat.S_ISLNK(info.st_mode):
            raise OSError("unsafe site file link")
        file_policy(info, private=private, mounted=mounted)
        return read_site_file(parent, name, info)


def api_key(directory, *, mounted=False):
    return parse_api_key(site_file(directory, requirements.FILES["api_key"], private=True, mounted=mounted))


def parse_api_key(data):
    key = data.strip()
    if not re.fullmatch(rb"[\x21-\x7e]{1,4096}", key):
        raise ValueError("invalid API credential")
    return key.decode("ascii")


def publisher_trust(site, data):
    store = tomllib.loads(data.decode("utf-8"))
    entries = store.get("trusted")
    if set(store) - {"trusted", "imported"} or not isinstance(entries, list):
        return False
    matching = [e for e in entries if isinstance(e, dict) and
                e.get("namespace") == site["core"]["publisher_namespace"] and
                e.get("fingerprint") == site["core"]["publisher_key_sha256"]]
    return len(matching) == 1 and trusted_entry(site, matching[0])


def site_reason(error):
    if isinstance(error, SiteError):
        return str(error)
    if isinstance(error, FileNotFoundError):
        return "file_missing"
    if isinstance(error, PermissionError):
        return "access_denied"
    if isinstance(error, (ValueError, RecursionError)):
        return "invalid_format"
    return "observation_unavailable"


def validate_content(site, key, data):
    if key == "publisher_trust":
        return publisher_trust(site, data)
    if key == "api_key":
        return bool(parse_api_key(data))
    expected = site["seccomp_sha256" if key == "seccomp" else "config_sha256"]
    return hashlib.sha256(data).hexdigest() == expected


def site_observations(rank, directory, *, site=None):
    """Check fixed filenames only. A full launch request adds content verification."""
    if type(rank) is not int or rank not in range(4):
        raise ValueError("invalid Flare rank")
    files = requirements.site_files(rank)
    results = dict.fromkeys(files, "prerequisite_failed")
    try:
        with open_site_directory(directory) as parent:
            results["site_directory"] = "ok"
            for key, name in files.items():
                try:
                    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                    file_policy(info, private=key == "api_key", mounted=key != "seccomp")
                    if not os.access(name, os.R_OK, dir_fd=parent, effective_ids=True, follow_symlinks=False):
                        raise SiteError("access_denied")
                    valid = site is None or validate_content(site, key, read_site_file(parent, name, info))
                    results[key] = "ok" if valid else "content_mismatch"
                except (OSError, ValueError, RuntimeError, OverflowError) as error:
                    results[key] = site_reason(error)
    except (OSError, ValueError) as error:
        results["site_directory"] = "unsafe_path" if type(error) is ValueError else site_reason(error)
    return results


def site_checks(request, *, reasons=None):
    """Keep the launch checks separate from the optional metadata report."""
    site = request["site"]
    result = site_observations(request["rank"], site["directory"], site=site)
    if reasons is not None:
        reasons.update(result)
    return {"snapshot_access": snapshot_access(site["snapshot"]),
            **{key: result[key] == "ok" for key in requirements.site_files(request["rank"])}}


def site_facts(request):
    if "site" not in request and "site_metadata" not in request:
        return {}
    mapping = requirements.uid_mapping(read("/proc/self/uid_map"), os.geteuid())
    rank = request["rank"]
    if "site" in request:
        reasons = {"uid_mapping": mapping}
        return {"site": site_checks(request, reasons=reasons), "site_reasons": reasons}
    result = site_observations(rank, request["site_metadata"])
    return {"site_metadata": {**result, "uid_mapping": mapping}}


def collect(request):
    mem = memory()
    inspection, image_status, running, managed = docker(request["image"])
    return {
        **site_facts(request),
        "rank": request["rank"], "image": inspection, "image_status": image_status,
        "running_containers": running, "managed_containers": managed,
        "mem_available_bytes": mem.get("MemAvailable"), "mem_total_bytes": mem.get("MemTotal"),
        "gpu": gpu(), "storage": storage(request["view_root"]),
        "kernel": os.uname().release, "io_uring_disabled": number(read("/proc/sys/kernel/io_uring_disabled")),
        "host_memlock": list(resource.getrlimit(resource.RLIMIT_MEMLOCK)),
        "rails": [rail(item) for item in request["rails"]],
        "route_to_rank_zero": route(request) if request["rank"] else None,
        "api_port_in_use": tcp_in_use(request["api_port"]) if request["rank"] == 0 else None,
        "rendezvous_port_in_use": tcp_in_use(request["rendezvous_port"]) if request["rank"] == 0 else None,
    }


if __name__ == "__main__":
    print(json.dumps(collect(json.loads(base64.b64decode(sys.argv[1], validate=True)))))
