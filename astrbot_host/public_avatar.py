"""Read only the authorized role's local avatar for the public CEP identity."""

import base64
import hashlib
import io
import sqlite3

from PIL import Image, ImageOps

from companion_v2.role_profile.configuration import (
    MAX_AVATAR_BYTES,
    MAX_AVATAR_DATA_URL_CHARS,
    RoleProfileConfigurationOwner,
    configuration_fields,
    target_for,
)
from companion_v2.storage.runtime import StorageOpenError

_PREFIX = "data:image/jpeg;base64,"
_FIELD = next(field for field in configuration_fields() if field.field_id == "role.profile.avatar_data_url")


def _thumbnail(value: str) -> bytes:
    if len(value) > MAX_AVATAR_DATA_URL_CHARS or not value.startswith(_PREFIX):
        return b""
    raw = base64.b64decode(value[len(_PREFIX):], validate=True)
    if not raw or len(raw) > MAX_AVATAR_BYTES:
        return b""
    with Image.open(io.BytesIO(raw), formats=("JPEG",)) as image:
        if image.width * image.height > 4096 * 4096:
            return b""
        image.draft("RGB", (384, 384))
        image.thumbnail((384, 384), Image.Resampling.LANCZOS)
        clean = ImageOps.exif_transpose(image).convert("RGB")
        clean.info.clear()
        output = io.BytesIO()
        clean.save(output, format="JPEG", quality=90)
        return output.getvalue()


def public_avatar(runtime, context) -> dict[str, str | bool]:
    """Missing or unreadable data must never clear an extension's last good copy."""
    try:
        owner = RoleProfileConfigurationOwner(runtime)
        snapshot = owner.read_local(target_for(context), (_FIELD,))
        avatar = snapshot.fields[_FIELD.field_id]
        if not avatar.explicit:
            return {}
        if avatar.value == "":
            return {"avatar_removed": True}
        image = _thumbnail(avatar.value)
    except (ValueError, OSError, Image.DecompressionBombError, sqlite3.Error, StorageOpenError):
        return {}
    if not image or len(image) > 1024 * 1024:
        return {}
    return {
        "avatar_data_url": _PREFIX + base64.b64encode(image).decode("ascii"),
        "avatar_version": hashlib.sha256(image).hexdigest(),
    }
