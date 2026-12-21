"""Map a provider's single event or list into bounded private proactive candidates."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime, timezone


def _stamp(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(value, timezone.utc)
        except (OverflowError, ValueError, OSError):
            return None
    if not isinstance(value, str):
        return None
    try:
        observed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return observed if observed.tzinfo is not None else None


def polled_signals(provider, raw, request):
    """Keep the v1 signal envelope, making each real event visible to the scheduler."""
    values = raw if isinstance(raw, (list, tuple)) else [raw]
    request = request if isinstance(request, Mapping) else {}
    now = _stamp(request.get("at")) or datetime.now(timezone.utc)
    context = request.get("context")
    role = request.get("role_id") or ""
    result = []
    for value in values[:16]:
        if isinstance(value, str):
            value = {"text": value}
        if not isinstance(value, Mapping) or value.get("consumed") is True:
            continue
        facts = value.get("facts")
        if (value.get("user_explicit") or (isinstance(facts, Mapping) and facts.get("user_explicit"))
                or value.get("urgency") not in (None, "ambient", "timely")):
            continue
        if value.get("window_id") and value["window_id"] != getattr(context, "key", None):
            continue
        if value.get("user_id") and value["user_id"] != getattr(getattr(context, "scope", None), "native_scope_id", None):
            continue
        if value.get("role_id") and role and value["role_id"] != role:
            continue
        identifier = value.get("signal_id") or value.get("event_id") or value.get("candidate_id") or value.get("id")
        if identifier is not None and (type(identifier) is not str or not 0 < len(identifier.strip()) <= 120):
            continue
        summary = value.get("summary") or value.get("prompt_hint") or value.get("caption") or value.get("text")
        if not summary:
            summary = " · ".join(str(value[key]).strip() for key in ("title", "detail")
                                 if isinstance(value.get(key), str) and value[key].strip())
        if not isinstance(summary, str) or not summary.strip():
            continue
        ttl = value.get("ttl_seconds", 1800)
        if type(ttl) not in (int, float) or not 0 < ttl < math.inf:
            continue
        if value.get("expires_at"):
            expires = _stamp(value["expires_at"])
            if expires is None:
                continue
            ttl = min(ttl, (expires - now).total_seconds())
        if ttl < 1:
            continue
        result.append({
            "provider_id": provider, "signal": dict(value), "source_plugin": provider,
            "signal_id": identifier.strip() if identifier else "",
            "summary": summary.strip()[:500], "kind": str(value.get("event_type") or value.get("kind") or "")[:64],
            "role_id": role, "urgency": value.get("urgency") or "ambient", "user_explicit": False,
            "ttl_seconds": min(7200, int(ttl)),
        })
    return result
