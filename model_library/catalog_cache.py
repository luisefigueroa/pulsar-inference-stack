"""Private verification receipts for local catalog display only.

The cache stores a digest, never a spec or a saved observation. Read and
decode the actual spec on every call, even after a verification hit.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import sys

from release_spec import verify
from release_spec.normalize import pretty_json_bytes
from release_spec.schema import fail
from .integrity import StorageError, atomic_json, directory, file_at, metadata
from .state import ensure_directory


def verifier_digest() -> bytes:
    """Invalidate receipts when validation code or the interpreter changes."""
    digest = hashlib.sha256(sys.version.encode())
    for path in sorted(Path(verify.__file__).parent.glob("*.py")):
        digest.update(os.fsencode(path.name))
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.digest()


def cache_directory(repo: Path) -> Path:
    redirected = os.environ.get("_PULSAR_CATALOG_CACHE_DIR")
    if redirected:
        root = Path(redirected)
    else:
        xdg = os.environ.get("XDG_CACHE_HOME")
        base = Path(xdg or os.environ.get("HOME", ""))
        if not base.is_absolute() or ".." in base.parts:
            raise StorageError("cache base must be absolute without parent traversal")
        # Follow system aliases above the configured base only. The base
        # itself and all created descendants retain the no-follow checks.
        base = base.parent.resolve(strict=True) / base.name
        if not xdg:
            if not stat.S_ISDIR(base.lstat().st_mode):
                raise StorageError("home must be an existing directory")
            base = base / ".cache"
        root = base / "pulsar" / "catalog"
    checkout = hashlib.sha256(os.fsencode(repo.absolute())).hexdigest()
    return ensure_directory(root / checkout)


def private(info: os.stat_result) -> bool:
    return info.st_uid == os.geteuid() and not info.st_mode & 0o077


class SpecCache:
    def __init__(self, repo: Path):
        self.root = None
        try:
            self.verifier = verifier_digest()
            root = cache_directory(repo)
            with directory(root) as parent:
                if private(os.fstat(parent)):
                    self.root = root
        except (OSError, RuntimeError, StorageError):
            # A read-only checkout or unavailable home must still work.
            self.root = None

    def load(self, path: Path) -> dict:
        if self.root is None:
            return verify.load_spec(path)
        try:
            with path.open(encoding="utf-8", newline="") as source:
                info = os.fstat(source.fileno())
                text = source.read()
        except OSError as exc:
            fail(f"cannot read {path}: {exc}")
        # Match load_spec's universal newlines for JSON error locations.
        document = verify.parse_document(text.replace("\r\n", "\n").replace("\r", "\n"))
        if not stat.S_ISREG(info.st_mode):
            return verify.verify_spec(document)
        name = hashlib.sha256(os.fsencode(path.absolute())).hexdigest()
        digest = hashlib.sha256(self.verifier + name.encode() + str(metadata(info)).encode())
        digest.update(text.encode())
        value = digest.hexdigest()
        expected = pretty_json_bytes(value)
        receipt = self.root / name
        try:
            with directory(self.root) as parent:
                with file_at(parent, name) as fd:
                    saved = os.fstat(fd)
                    if not private(saved) or saved.st_nlink != 1:
                        return verify.verify_spec(document)
                    if os.read(fd, len(expected) + 1) == expected:
                        return document
        except (OSError, StorageError):
            # Missing or unreadable receipts never substitute for verification.
            pass
        canonical = verify.verify_spec(document)
        # Compare JSON types too. Python equality would conflate True and 1.
        if (path.name == f"{canonical['spec_id']}.json"
                and json.dumps(canonical, sort_keys=True) == json.dumps(document, sort_keys=True)):
            try:
                atomic_json(receipt, value)
            except (OSError, StorageError):
                # Publishing a receipt is optional for a successful read.
                pass
        return canonical
