"""The directory snapshot retained between scan and recheck."""
from __future__ import annotations

from dataclasses import dataclass, field

from .immutable_io import close_quietly, fail


@dataclass
class ImmutableDirectorySnapshot:
    root_identity: tuple[int, int]
    root_mode: int
    root_names: tuple[str, ...]
    subdirs: dict[str, tuple[int, tuple[int, int], int, tuple[str, ...]]] = field(
        default_factory=dict
    )
    files: dict[str, tuple[str, bytes, tuple[int, int, int, int, int, int]]] = field(
        default_factory=dict
    )

    def close(self) -> None:
        for handle, _identity, _mode, _names in self.subdirs.values():
            close_quietly(handle)
        self.subdirs.clear()

    def file_bytes(self, relative: str) -> bytes:
        if relative not in self.files:
            fail("candidate file is missing")
        return self.files[relative][1]

    def file_digest(self, relative: str) -> str:
        if relative not in self.files:
            fail("candidate file is missing")
        return self.files[relative][0]

    def relative_names(self) -> set[str]:
        return set(self.files)
