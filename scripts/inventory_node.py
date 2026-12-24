"""Collect one node's read-only inventory. The controller sends this file over SSH."""
from contextlib import ExitStack
import http.client
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys


DOCKER_SOCKET = "/var/run/docker.sock"
DOCKER_TIMEOUT = 5
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
DOCKER_READ_ERRORS = (OSError, http.client.HTTPException, ValueError, KeyError, IndexError,
                      TypeError, AttributeError, RecursionError)
OWNED_LABELS = frozenset("io.pulsar.gb10." + name for name in (
    "managed", "conf", "rank", "world-size", "topology", "node-id", "weight-source",
    "weight-owner", "weight-config", "model-revision", "model-identity-status",
    "launch-contract", "spec-decode", "spec-id", "selected-spec-id", "launch-plan", "engine",
))


def output(*command):
    try:
        return subprocess.check_output(command, stderr=subprocess.DEVNULL, text=True, errors="replace")
    except (OSError, subprocess.CalledProcessError):
        return None


def memory_gib(path):
    values = {}
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return values
    for line in lines:
        parts = line.split()
        if len(parts) >= 2 and parts[0] in ("MemAvailable:", "MemTotal:") and parts[1].isdigit():
            values[parts[0]] = round(int(parts[1]) / 1048576, 2)
    return values


def gpu_processes(smi):
    rows = []
    csv = output(smi, "--query-compute-apps=pid,process_name,used_gpu_memory", "--format=csv,noheader,nounits")
    for line in (csv or "").splitlines():
        parts = [field.strip() for field in line.split(",")]
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        try:
            mib = int(float(parts[2].replace("MiB", "").strip()))
        except (IndexError, ValueError, OverflowError):
            mib = None
        rows.append(dict(pid=int(parts[0]), process_name=parts[1], used_memory_mib=mib, status="ok"))
    return rows


def container_record(data):
    config = data["Config"] or {}
    labels = {k: v for k, v in (config.get("Labels") or {}).items() if k in OWNED_LABELS and v is not None}
    name = data["Name"].lstrip("/")
    image = config.get("Image") or ""
    cmd = config.get("Cmd") or []
    command_text = " ".join(str(arg) for arg in cmd).lower()
    managed = str(labels.get("io.pulsar.gb10.managed", "")).lower() == "true"
    state = data.get("State")
    state = state if isinstance(state, dict) else {}
    running = state.get("Running")
    status = state.get("Status")
    if not isinstance(status, str) or not status:
        status = "unknown"
        if isinstance(running, bool):
            status = "running" if running else "exited"
    summary = dict(id=data["Id"], name=name, image=image, status=status)
    if not (managed or "vllm" in name.lower() or "vllm" in image.lower() or "vllm" in command_text
            or "--served-model-name" in command_text or "--model" in cmd):
        return summary
    if not isinstance(running, bool):
        raise ValueError("invalid Docker running state")
    return dict(summary, cmd=cmd if isinstance(cmd, list) else [], labels=labels, running=running)


def host_pids(docker, container_id):
    result = output(docker, "top", container_id, "-eo", "pid")
    if result is None:
        return None
    lines = result.split()
    if not lines or lines[0] != "PID" or not all(pid.isascii() and pid.isdigit() for pid in lines[1:]):
        return None
    return [int(pid) for pid in lines[1:]]


def use_docker_socket(docker):
    """Leave custom commands and endpoint selection to the operator's Docker CLI."""
    if docker != "docker" or os.environ.get("PULSAR_INVENTORY_DOCKER_CLI") == "1":
        return False
    if any(os.environ.get(key) for key in (
            "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_API_VERSION", "DOCKER_CUSTOM_HEADERS",
            "DOCKER_TLS", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH")):
        return False

    # A PATH wrapper can select a different daemon. Look through the Stack's
    # timing shim, which forwards to the next executable on PATH unchanged.
    path = os.get_exec_path()
    if os.environ.get("_PULSAR_TRACE_DIR"):
        path = [directory for directory in path if not directory.endswith("/scripts/trace-shims/docker")]
    command = shutil.which(docker, path=os.pathsep.join(path))
    if command and os.path.realpath(command) not in ("/usr/bin/docker", "/bin/docker"):
        return False

    # Even without environment overrides, "docker context use" is persistent.
    # Never forward config contents (which can include credentials) to the controller.
    try:
        directory = os.environ.get("DOCKER_CONFIG") or Path.home() / ".docker"
        with (Path(directory) / "config.json").open(encoding="utf-8") as source:
            config = json.load(source)
    except FileNotFoundError:
        return True
    except (OSError, ValueError, RuntimeError):
        return False
    return isinstance(config, dict) and all(
        (key.lower() != "currentcontext" or value in ("", "default"))
        and (key.lower() != "httpheaders" or not value) for key, value in config.items())


class DockerCLI:
    def __init__(self, command):
        self.command = command

    def available(self):
        return output(self.command, "info") is not None

    def container_ids(self):
        raw = output(self.command, "ps", "-aq")
        if raw is None:
            raise ValueError("container list unavailable")
        return raw.split()

    def inspect(self, container_id):
        return json.loads(output(self.command, "inspect", container_id))[0]

    def host_pids(self, container_id):
        return host_pids(self.command, container_id)


class DockerEngine(http.client.HTTPConnection):
    """One read-only session on this node. Only complete HTTP responses are usable."""

    def __init__(self):
        super().__init__("localhost", timeout=DOCKER_TIMEOUT)
        self.prefix = ""

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(DOCKER_SOCKET)

    def get_json(self, path):
        self.request("GET", self.prefix + path)
        with self.getresponse() as response:
            if response.status != 200:
                raise ValueError("Docker request failed")
            data = response.read(MAX_RESPONSE_BYTES + 1)
            if response.length or len(data) > MAX_RESPONSE_BYTES:
                raise ValueError("incomplete or oversized Docker response")
            return json.loads(data)

    def negotiate(self):
        def version(value):
            if not re.fullmatch(r"[0-9]+\.[0-9]+", value):
                raise ValueError("invalid Docker API version")
            return tuple(map(int, value.split(".")))

        data = self.get_json("/version")
        low, high = version(data["MinAPIVersion"]), version(data["ApiVersion"])
        if low > high:
            raise ValueError("invalid Docker API range")
        selected = min(high, (1, 51))
        if selected < max(low, (1, 40)):
            return False
        self.prefix = f"/v{selected[0]}.{selected[1]}"
        return True

    def available(self):
        return isinstance(self.get_json("/info"), dict)

    def container_ids(self):
        rows = self.get_json("/containers/json?all=1")
        if not isinstance(rows, list):
            raise ValueError("invalid container list")
        seen = set()
        for row in rows:
            ident = row["Id"]
            if not re.fullmatch("[0-9a-f]{64}", ident) or ident in seen:
                raise ValueError("invalid container ID")
            seen.add(ident)
            yield ident

    def inspect(self, container_id):
        data = self.get_json(f"/containers/{container_id}/json")
        if data["Id"] != container_id or not data["Name"].lstrip("/"):
            raise ValueError("unexpected container identity")
        # Missing classification data must not turn a service into an unrelated
        # container. An empty command or label map can be null on the wire.
        config = data["Config"]
        if not isinstance(config, dict):
            raise ValueError("missing container configuration")
        cmd, labels, image = config.get("Cmd"), config.get("Labels"), config.get("Image")
        if image is not None and not isinstance(image, str):
            raise ValueError("invalid container image")
        if cmd is not None and (not isinstance(cmd, list) or not all(isinstance(arg, str) for arg in cmd)):
            raise ValueError("invalid container command")
        if labels is not None and (not isinstance(labels, dict) or any(
                value is not None and not isinstance(value, str) for value in labels.values())):
            raise ValueError("invalid container labels")
        return data

    def host_pids(self, container_id):
        try:
            data = self.get_json(f"/containers/{container_id}/top?ps_args=-eo%20pid")
            rows = data["Processes"]
            if data["Titles"] != ["PID"]:
                return None
            if rows is None:  # Docker can encode a header-only process list as null.
                return []
            if not isinstance(rows, list) or not all(
                    isinstance(row, list) and len(row) == 1 and re.fullmatch("[0-9]+", row[0])
                    for row in rows):
                return None
            return [int(row[0]) for row in rows]
        except DOCKER_READ_ERRORS:
            # A failed PID query does not invalidate later inspections. Discard
            # the connection in case part of the response is still on the wire.
            self.close()
            return None


def collect(docker="docker", smi="nvidia-smi", meminfo="/proc/meminfo", *, local=False):
    memory = memory_gib(meminfo)
    sample = dict(mem_available_gib=memory.get("MemAvailable:"), mem_total_gib=memory.get("MemTotal:"),
                  gpu_processes=[], containers=[], other_containers=[], docker_status="unavailable")
    with ExitStack() as stack:
        reader = DockerCLI(docker)
        try:
            if use_docker_socket(docker):
                engine = DockerEngine()
                stack.callback(engine.close)
                if engine.negotiate():
                    reader = engine
            docker_available = reader.available()
        except DOCKER_READ_ERRORS:
            docker_available = False
        if docker_available or not local:
            sample["gpu_processes"] = gpu_processes(smi)
        if not docker_available:
            return sample
        sample["docker_status"] = "incomplete"
        try:
            for container_id in reader.container_ids():
                record = container_record(reader.inspect(container_id))
                if "labels" in record:
                    record["host_pids"] = reader.host_pids(container_id) if record["running"] else []
                    sample["containers"].append(record)
                else:
                    sample["other_containers"].append(record)
        except DOCKER_READ_ERRORS:
            return sample
    sample["docker_status"] = "ok"
    return sample


def read_sample(path):
    """Accept a complete node response before giving any of its rows to the classifier."""
    with path.open(encoding="utf-8") as source:
        sample = json.load(source)
    if not isinstance(sample, dict) or sample.get("docker_status") not in ("ok", "unavailable", "incomplete"):
        raise ValueError("missing Docker status")
    for key in ("mem_available_gib", "mem_total_gib"):
        value = sample[key]
        if value is not None and (type(value) not in (float, int) or not math.isfinite(value) or value < 0):
            raise ValueError("invalid memory reading")
    containers, processes = sample["containers"], sample["gpu_processes"]
    if not isinstance(containers, list) or not isinstance(processes, list):
        raise ValueError("missing node inventory rows")
    for row in containers:
        if not isinstance(row, dict) or not all(isinstance(row[k], str) for k in ("id", "name", "image", "status")):
            raise ValueError("invalid container identity")
        if not isinstance(row["running"], bool) or not isinstance(row["labels"], dict):
            raise ValueError("invalid container state")
        if not all(isinstance(v, str) for v in row["labels"].values()):
            raise ValueError("invalid container labels")
        if not isinstance(row["cmd"], list) or not all(isinstance(arg, str) for arg in row["cmd"]):
            raise ValueError("invalid container command")
        pids = row["host_pids"]
        if pids is None and row["running"]:
            continue
        if not isinstance(pids, list) or not all(type(pid) is int for pid in pids):
            raise ValueError("invalid container processes")
    others = sample.get("other_containers", [])
    if not isinstance(others, list) or not all(isinstance(row, dict) and all(
            isinstance(row.get(key), str) for key in ("id", "name", "image", "status")) for row in others):
        raise ValueError("invalid other container")
    for row in processes:
        if (not isinstance(row, dict) or type(row["pid"]) is not int or not isinstance(row["process_name"], str)
                or row["status"] != "ok" or (row["used_memory_mib"] is not None and type(row["used_memory_mib"]) is not int)):
            raise ValueError("invalid GPU process")
    return sample


if __name__ == "__main__":
    local = sys.argv[1:2] == ["--local"]
    sample = collect(*(sys.argv[2:] if local else sys.argv[1:]), local=local)
    if local and sample["docker_status"] != "ok":
        sys.exit("Docker is unavailable on this node — inventory is incomplete; no lifecycle action is safe"
                 if sample["docker_status"] == "unavailable" else "container inventory failed on this node")
    json.dump(sample, sys.stdout)
