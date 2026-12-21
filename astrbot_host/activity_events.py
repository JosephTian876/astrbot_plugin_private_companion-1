"""Publish confirmed participation on the host's existing, window-scoped CEP bus."""
from __future__ import annotations

from datetime import datetime, timezone
import logging

from .extension_bus import extension_bus_for


_LOG = logging.getLogger(__name__)
_KINDS = {"start": "created", "update": "updated", "end": "ended"}


def publish_activity(host, *, source, window_id, role_id, user_id, session_id, phase, revision,
                     mode="", activity="", game_type="", room_id=""):
    """Only activity metadata leaves the owner. No links, titles, or turn content."""
    if not all((window_id, role_id, user_id, session_id)):
        return False
    bus = extension_bus_for(host)
    if bus is None:
        return False
    payload = {
        "schema": "cep.activity.v1", "extension": source, "source": source,
        "kind": f"{source}_room_{_KINDS[phase]}", "phase": phase,
        "window_id": window_id, "role_id": role_id, "user_id": user_id,
        "session_id": session_id, "room_id": room_id or session_id,
        "revision": revision, "occurred_at": datetime.now(timezone.utc).isoformat(),
        "co_present": phase != "end", "active": phase != "end",
    }
    if source == "game":
        payload.update(game_type=game_type, match_id=session_id, engine="external_game_companion")
    else:
        payload.update(mode=mode, activity=activity)
    try:
        bus.emit_event_nowait("activity.interaction", payload)
        return True
    except Exception as exc:
        _LOG.warning("活动状态通知未完成 source=%s phase=%s error=%s", source, phase, type(exc).__name__)
        return False
