"""Content identity for the native provider and its reused transport files."""
from __future__ import annotations

import hashlib
from pathlib import Path

from companion_v2.references import image_geometry


def package_hash() -> str:
    native = Path(__file__).parent
    paths = [*native.glob("*.py"), Path(image_geometry.__file__)]
    digest = hashlib.sha256()
    for path in sorted(paths, key=lambda item: item.name):
        digest.update(path.name.encode("utf-8") + b"\x00" + path.read_bytes() + b"\x00")
    return digest.hexdigest()
