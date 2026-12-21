"""Gateway identity and session-scoped, in-memory replay of one successful refresh."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import hmac
import os
from pathlib import Path
import re
import secrets
import time


def gateway_identity(directory) -> str:
    """A public installation handle, independent of addresses and pairing secrets."""
    identifier = secrets.token_hex(16)
    if directory is None:
        return identifier
    path = Path(directory) / "mobile_gateway_id"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="ascii") as output:
            output.write(identifier)
            output.flush()
            os.fsync(output.fileno())
    except FileExistsError:
        identifier = path.read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[a-f0-9]{32}", identifier):
            raise ValueError("invalid mobile gateway identity")
    return identifier


def scoped_identity(gateway, session):
    return {"gateway_id": gateway._mobile_gateway_id, "user_id": session["user_id"],
            "persona_id": session.get("snapshot_persona_id") or "", "device_id": session.get("device_id") or ""}


def identity_matches(gateway, session, payload):
    identity = scoped_identity(gateway, session)
    return all("expected_" + key not in payload or bool(actual) and payload["expected_" + key] == actual
               for key, actual in identity.items())


def same_session(original, current):
    return bool(current and all(
        original.get(key) == current.get(key) for key in (
            "user_id", "device_id", "pairing_id", "snapshot_session_ref", "snapshot_subject_ref",
            "snapshot_context_key", "snapshot_persona_id", "pairing_hash",
        )
    ))


class DeviceEvents:
    """Send device updates only to registered subscribers of this active private window."""

    def __init__(self, bus, publish, window):
        self.events = bus.events
        self.publish = publish
        self.window = window

    def emit_event_nowait(self, topic, payload):
        if topic == "device.context_updated" and self.window:
            self.publish({**payload, "window_id": self.window, "scope": "private"})


def credential_binding(entry):
    return tuple(entry.get(k) or "" for k in ("user_id", "device_id", "pairing_id"))


def refresh_credentials(seed, ticket):
    """Re-create exactly the same pair only within this process without caching either secret."""
    def token(label, size):
        raw = hmac.digest(seed, (label + ticket).encode("ascii"), hashlib.sha512)
        return base64.urlsafe_b64encode(raw[:size]).decode("ascii").rstrip("=")
    return token("session:", 32), token("refresh:", 48)


@dataclass(frozen=True)
class Rotation:
    binding: tuple[str, str, str]
    ticket: str
    expires_at: float

    @classmethod
    def capture(cls, entry, old_hash, nonce):
        uid, device, pairing = credential_binding(entry)
        digest = hashlib.sha256((old_hash + ":" + nonce).encode()).hexdigest() if nonce else ""
        return cls((uid, device, pairing), digest, time.monotonic() + 15)

    def repeat(self, gateway, old_hash, nonce, device, now):
        if not (nonce and device and device == self.binding[1] and time.monotonic() <= self.expires_at):
            return None
        candidate = hashlib.sha256((old_hash + ":" + nonce).encode()).hexdigest()
        if not hmac.compare_digest(self.ticket, candidate):
            return None
        access, refresh = refresh_credentials(gateway._mobile_retry_seed, candidate)
        session = gateway._mobile_sessions.get(gateway._mobile_token_key(access))
        rotated = gateway._mobile_refresh_tokens.get(gateway._mobile_token_key(refresh))
        if (not session or not rotated or credential_binding(session) != self.binding
                or credential_binding(rotated) != self.binding or rotated.get("revoked")
                or session["expires_at"] <= now or rotated["expires_at"] <= now
                or not gateway._mobile_session_matches_pairing(session, gateway._mobile_pairing_scope_hash())
                or gateway._mobile_host_auth_state(session) != "authorized"):
            return None
        return {"session": session, "session_token": access, "refresh_token": refresh,
                "session_expires_at": session["expires_at"], "refresh_expires_at": rotated["expires_at"],
                "device_id": device, "device_name": session["device_name"], "platform": session["platform"]}
