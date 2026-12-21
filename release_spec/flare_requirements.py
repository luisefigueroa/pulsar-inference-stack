"""Fixed Flare execution requirements, also sent to the standalone node probe.

Keep this module independent of the checkout. Site paths and observations
belong to the deployment, outside the serving recipe.
"""
from __future__ import annotations

from pathlib import PurePosixPath
import re
import stat

SITE_SCHEMA_VERSION = 1
API_PORT = 8000
RENDEZVOUS_PORT = 29800
KV_CACHE_LIMIT = "memory"
UID = 10001
GID = 10001
USER = f"{UID}:{GID}"
PLATFORM = "linux/arm64"
OS, ARCH = PLATFORM.split("/")
HOST_ARCHITECTURES = (ARCH, "aarch64")
# The named user's ACL entry and its mask must have the same three permission bits.
FILE_RIGHTS = 4
DIRECTORY_RIGHTS = 5
FILE_ACCESS = stat.filemode(FILE_RIGHTS)[-3:]
DIRECTORY_ACCESS = stat.filemode(DIRECTORY_RIGHTS)[-3:]
SITE_DIR = "/etc/pulsar/flare"
FILES = {
    "seccomp": "seccomp-io-uring.json",
    "rank_config": "flare.toml",
    "publisher_trust": "trust.toml",
    "api_key": "api-key",
}


def site_files(rank: int) -> dict[str, str]:
    """Only the API rank needs the credential."""
    return {key: name for key, name in FILES.items() if rank == 0 or key != "api_key"}


def site_directory(value: str | None) -> str:
    """Validate the controller's path without inspecting the local filesystem."""
    if value is None or value == "":
        return SITE_DIR
    if (not isinstance(value, str) or not re.fullmatch(r"/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", value)
            or ".." in PurePosixPath(value).parts or str(PurePosixPath(value)) != value):
        raise ValueError("Flare needs one absolute site directory on every rank")
    return value


def uid_mapping(text: str, owner: int) -> str:
    """Check the preparation account and /proc/self/uid_map before a grant."""
    if owner == UID:
        return "uid_conflict"
    if not isinstance(text, str) or type(owner) is not int or owner < 0:
        return "observation_unavailable"
    result = "uid_unmapped"
    for row in text.splitlines():
        fields = row.split()
        if len(fields) != 3 or any(not re.fullmatch(r"[0-9]{1,10}", field) for field in fields):
            return "observation_unavailable"
        inside, outside, count = map(int, fields)
        if count == 0 or max(inside, outside) + count > 0xffffffff:
            return "observation_unavailable"
        if inside <= UID < inside + count:
            if result != "uid_unmapped":
                return "observation_unavailable"
            result = "ok" if inside == outside else "uid_remapped"
    return result
