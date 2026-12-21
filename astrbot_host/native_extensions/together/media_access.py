"""Offer one account-bound, provider-owned playback lookup to a private room."""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import secrets
import time

from .native_context import current_room_context, resolve_room_context


_VIDEO_PLUGIN = "astrbot_plugin_video_watch"
_LOG = logging.getLogger(__name__)


class MediaAccessChanged(Exception):
    """Discard this lookup. A plain anonymous request remains possible."""


def _provider(runtime):
    getter = getattr(getattr(runtime, "context", None), "get_registered_star", None)
    star = getter(_VIDEO_PLUGIN) if callable(getter) else None
    if getattr(star, "name", "") != _VIDEO_PLUGIN or getattr(star, "activated", False) is not True:
        return None
    candidate = getattr(star, "star_cls", None)
    if not all(callable(getattr(candidate, method, None)) for method in (
            "get_bilibili_room_binding", "resolve_bilibili_room_playurl")):
        return None
    return candidate


def _binding(provider, context):
    item = provider.get_bilibili_room_binding(context=dict(context))
    if not isinstance(item, dict):
        return None
    key, revision = item.get("binding_id"), item.get("revision")
    if not (isinstance(key, str) and 0 < len(key) <= 160 and type(revision) is int and revision > 0):
        return None
    return key, revision


@dataclass(frozen=True, slots=True, repr=False)
class MediaAccess:
    provider: object
    context: dict[str, str]
    binding: tuple[str, int]
    offer_id: str = field(default_factory=lambda: secrets.token_urlsafe(18))
    expires_at: float = field(default_factory=lambda: time.monotonic() + 120)

    def valid_for(self, runtime, room, *, check_window=True):
        if (room.integration_closed or room.mode != "watch" or len(room.members) != 1
                or room.websocket is None or room.websocket.closed
                or room.room_id != self.context["session_id"] or room.user_id != self.context["user_id"]):
            return False
        try:
            if _provider(runtime) is not self.provider:
                return False
            if check_window:
                live = current_room_context(runtime, room)
                if live is None or live.context.key != self.context["window_id"]:
                    return False
            return _binding(self.provider, self.context) == self.binding
        except Exception as error:
            _LOG.debug("房间账号授权暂不可用 (%s)", type(error).__name__)
            return False

    async def playurl(self, runtime, room, params):
        if not self.valid_for(runtime, room):
            raise MediaAccessChanged
        try:
            result = await self.provider.resolve_bilibili_room_playurl(
                context=dict(self.context), binding_id=self.binding[0], revision=self.binding[1], params=dict(params))
        except Exception as error:
            _LOG.debug("已授权账号解析不可用 (%s)", type(error).__name__)
            raise MediaAccessChanged from None
        if (not self.valid_for(runtime, room) or not isinstance(result, dict)
                or result.get("code") != 0 or not isinstance(result.get("data"), dict)):
            raise MediaAccessChanged
        return result


async def offer_media_access(runtime, room):
    room.media_offer_revision += 1
    revision = room.media_offer_revision
    room.media_offer = None
    if room.mode != "watch" or room.native_v2 is None or len(room.members) != 1:
        return None
    try:
        provider = _provider(runtime)
        if provider is None:
            return None
        live = await resolve_room_context(runtime, room)
        if (live is None or room.mode != "watch" or room.integration_closed
                or revision != room.media_offer_revision or len(room.members) != 1):
            return None
        scope = live.context.scope
        context = {
            "schema": "companion.together.media.v1", "session_id": room.room_id, "user_id": room.user_id,
            "platform": scope.platform, "bot_id": scope.bot_id, "account_id": scope.account_id,
            "role_id": live.context.role_binding.role.subject_id, "window_id": live.context.key,
        }
        binding = _binding(provider, context)
        if binding and provider is _provider(runtime):
            room.media_offer = MediaAccess(provider, context, binding)
        return room.media_offer
    except Exception as error:
        _LOG.debug("未能确认房间的账号归属 (%s)", type(error).__name__)
        return None


def take_media_access(runtime, room, offer_id):
    room.media_offer_revision += 1
    offer, room.media_offer = room.media_offer, None
    if offer is None or offer_id != offer.offer_id or time.monotonic() >= offer.expires_at:
        return None
    return offer if offer.valid_for(runtime, room) else None
