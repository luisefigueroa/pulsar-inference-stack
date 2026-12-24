"""Plan OpenSSH management calls for already validated membership and config.

Bash also calls socket_path with the SSH arguments it built. Never use this
for discovery, enrollment, trust checks or a file-transfer route.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import sys

FRESH = ["-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ControlPersist=no"]
BENCHMARK_DIR = "_PULSAR_SSH_BENCHMARK_DIR"
BENCHMARK_ROOT = Path("/tmp")
# OpenSSH adds a dot and 16 random characters while binding its socket.
MAX_PATH = 107 - 17


def benchmark_root() -> Path:
    """Follow the system /tmp alias only, never a path supplied by a caller."""
    return BENCHMARK_ROOT.resolve(strict=True)


def _private(directory: Path, uid: int) -> bool:
    info = directory.lstat()
    return (stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700
            and info.st_uid == uid and directory.resolve() == directory)


def _directory(env) -> Path | None:
    uid = os.geteuid()
    if BENCHMARK_DIR in env:
        # The benchmark creates its own private parent under /tmp. Never
        # fall back to a live socket if its isolated directory is unusable.
        directory = Path(env[BENCHMARK_DIR])
        if directory.parent.parent != benchmark_root() or not _private(directory.parent, uid):
            return None
    else:
        runtime = Path(f"/run/user/{uid}")
        if runtime.exists() and _private(runtime, uid):
            directory = runtime / "pulsar-ssh"
        else:
            shared = Path("/tmp").lstat()
            if not stat.S_ISDIR(shared.st_mode) or shared.st_uid != 0 or not shared.st_mode & stat.S_ISVTX:
                return None
            directory = Path(f"/tmp/pulsar-ssh-{uid}")
    if not re.fullmatch(r"[/a-zA-Z0-9_.-]+", str(directory)):
        return None
    directory.mkdir(mode=0o700, exist_ok=True)
    return directory if _private(directory, uid) else None


def _system_ssh(binary: str, env) -> str | None:
    # Do not send a speculative -G command to a double or wrapper. Resolve
    # the real program behind the timing shim so this local configuration
    # query does not count as a node call.
    path = os.pathsep.join(entry for entry in env.get("PATH", os.defpath).split(os.pathsep)
                           if not entry.endswith("/scripts/trace-shims/ssh"))
    program = shutil.which(binary, path=path)
    if program and Path(program).resolve() == Path("/usr/bin/ssh"):
        return "/usr/bin/ssh"
    return None


def _metadata(path: Path):
    # Detect replacement and permission changes without opening a key.
    try:
        info = path.stat()
    except FileNotFoundError:
        return [str(path), None]
    return [str(path), info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size]


def _credential_path(value: str) -> Path:
    if value.startswith("~/"):
        value = pwd.getpwuid(os.getuid()).pw_dir + value[1:]
    if any(char in value for char in ("%", "$", "~")):
        raise ValueError("dynamic SSH credential path")
    return Path(value).absolute()


def _credentials(settings: list[str], env) -> list:
    files = []
    agent = env.get("SSH_AUTH_SOCK")
    for line in settings:
        key, _, value = line.partition(" ")
        if key == "identityagent":
            if value != "SSH_AUTH_SOCK":
                agent = None if value == "none" else value
        elif key in ("identityfile", "certificatefile", "revokedhostkeys") and value != "none":
            files.append(_metadata(_credential_path(value)))
            if key == "identityfile":
                files.extend(_metadata(_credential_path(value + suffix)) for suffix in (".pub", "-cert.pub"))
        elif key == "pkcs11provider" and value != "none":
            raise ValueError("dynamic SSH credentials")
    if agent:
        path = _credential_path(agent)
        agent_metadata = _metadata(path)
        files.append(agent_metadata)
        # A stale SSH_AUTH_SOCK leaves OpenSSH with its file identities.
        # Include the missing path in the scope. A returning agent, even at
        # that same path, gets a different scope. Other stat errors or a
        # failed query of an existing agent still force fresh authentication.
        if agent_metadata[1] is None:
            return files
        # An agent can change its key set without replacing its socket.
        # Keep only the digest of the public listing, never the listing.
        result = subprocess.run(["/usr/bin/ssh-add", "-l"], env={**env, "SSH_AUTH_SOCK": str(path)},
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=2, check=True)
        files.append(hashlib.sha256(result.stdout).hexdigest())
    return files


def socket_path(topology_id, topology_path, config_path, control_ip, argv, env) -> str | None:
    """Return a private path, or require fresh authentication if sharing is unsafe."""
    if env.get("PULSAR_SSH_REUSE", "1") != "1":
        return None
    try:
        program = _system_ssh(argv[0], env)
        if not program:
            return None
        result = subprocess.run([program, "-G", *argv[1:]], env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3, check=True)
        settings = result.stdout.decode().splitlines()
        # The generated configuration includes both user and system settings.
        # %C alone misses the pinned alias, trust generation and login key.
        if f"hostname {control_ip}" not in settings or f"hostkeyalias {argv[-1]}" not in settings:
            return None
        scope = [os.geteuid(), str(Path(__file__).resolve()), str(Path(topology_path).resolve()),
                 topology_id, str(Path(config_path).resolve()), _metadata(Path(config_path)),
                 argv[-1], _metadata(Path(program)), settings, _credentials(settings, env)]
        name = hashlib.sha256(json.dumps(scope, separators=(",", ":")).encode()).hexdigest()[:40]
        directory = _directory(env)
        if directory is None:
            return None
        path = directory / name
        if len(os.fsencode(path)) > MAX_PATH:
            return None
        try:
            info = path.lstat()
        except FileNotFoundError:
            return str(path)
        if stat.S_ISSOCK(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077:
            return str(path)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        # This is only the optimization. The real call still uses all trust
        # checks. Never retry a remote command whose outcome is uncertain.
        return None
    return None


def management_argv(validated_topology, rank, *, topology_path, config_path, ssh_bin, timeout, env,
                    control_endpoint=False) -> list[str]:
    """Return arguments through the remote host, leaving stdin to the caller."""
    if not 0 < rank < len(validated_topology["nodes"]):
        raise ValueError("SSH needs a confirmed remote rank")
    node = validated_topology["nodes"][rank]
    host, address = node["ssh_host"], node["control"]["ip"]
    options = []
    if control_endpoint:
        options += ["-o", f"HostName={address}", "-o", f"HostKeyAlias={host}", "-o", "StrictHostKeyChecking=yes",
                    "-o", "UpdateHostKeys=no", "-o", "CanonicalizeHostname=no", "-o", "ProxyCommand=none",
                    "-o", "ProxyJump=none"]
    options += ["-o", "BatchMode=yes", "-o", f"ConnectTimeout={timeout}", "-o", "ConnectionAttempts=1",
                "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2", "-o", "ForwardAgent=no"]
    enrolled = (validated_topology["schema_version"] == 2
                and validated_topology["validation"]["ssh_identity_enrolled"] is True)
    if enrolled:
        options += ["-F", str(config_path), "-o", "AddressFamily=inet", "-o", "CanonicalizeHostname=no",
                    "-o", "CheckHostIP=no", "-o", "ProxyCommand=none", "-o", "ProxyJump=none",
                    "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no", "-o", "VerifyHostKeyDNS=no",
                    "-o", "ClearAllForwardings=yes", "-o", "ForwardX11=no"]
    args = [*options, "--", host]
    path = (socket_path(validated_topology["topology_id"], topology_path, config_path, address,
                        [ssh_bin, *args], env) if enrolled else None)
    sharing = ["-o", "ControlMaster=auto", "-o", "ControlPersist=60s", "-o", f"ControlPath={path}"] if path else FRESH
    return [ssh_bin, *sharing, *args]


if __name__ == "__main__":
    try:
        print(socket_path(*sys.argv[1:5], sys.argv[5:], os.environ) or "")
    except KeyboardInterrupt:
        sys.exit(130)
