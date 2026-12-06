"""Media root layout. Plain files only; no symlinks or chmod reliance (NTFS-safe).

Paths are derived from ids only (never from titles or other untrusted text) and are stored
in the DB relative to the media root with '/' separators.
"""

import uuid
from pathlib import Path


class MediaStore:
    def __init__(self, root: Path):
        self.root = Path(root)

    def source_dir(self, source_id: uuid.UUID | str, create: bool = True) -> Path:
        d = self.root / "sources" / str(source_id)
        if create:
            d.mkdir(parents=True, exist_ok=True)
        return d

    def rel(self, path: Path) -> str:
        return path.resolve().relative_to(self.root.resolve()).as_posix()

    def abs(self, rel: str) -> Path:
        p = (self.root / rel).resolve()
        p.relative_to(self.root.resolve())  # raises if it escapes the root
        return p
