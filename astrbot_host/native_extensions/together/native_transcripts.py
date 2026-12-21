"""Observe actual room text without creating an AstrBot reply or QQ receipt."""

from hashlib import sha256
from uuid import uuid4

from .native_context import current_room_context, resolve_room_context
from .turns import current_turn, still_current


def received_input(runtime, room, text, *, turn_id, visual_context_used=False, visual_digest=""):
    transcript = {
        "event_id": "together-room-" + room.room_id + "-" + turn_id,
        "user_text": text,
        "mode": room.mode,
        "member_revision": room.member_revision,
        "visual_context_used": visual_context_used,
        "visual_digest": str(visual_digest or "").strip(),
    }
    if room.native_v2 is not None and runtime.record_visible_turns and not any(m.role == "guest" for m in room.members.values()):
        _schedule(runtime, room, text, kind="input", transcript=transcript)
    return transcript


def delivered_output(runtime, room, payload, *, transcript=None):
    """Record the visible text once, only after at least one room send returned."""
    if payload.get("type") not in {"bot_text", "audio", "tts_fallback"} or payload.get("replayed"):
        return False
    text = str(payload.get("display_text") or payload.get("text") or "").strip()
    turn = current_turn(room)
    if not text or room.integration_closed or not still_current(room, turn):
        return False
    if transcript is None:
        transcript = {}
    event_id = transcript.get("event_id") or payload.get("message_id") or "together-room-" + uuid4().hex
    if (event_id in room.delivered_turns or transcript.get("mode", room.mode) != room.mode
            or transcript.get("member_revision", room.member_revision) != room.member_revision):
        return False
    room.delivered_turns.add(event_id)
    transcript.update(event_id=event_id, delivered=True)
    user_text = transcript.get("user_text", "")
    history_turns = getattr(runtime, "history_turns", 12)
    if user_text:
        room.append_turn("user", transcript.get("speaker_text") or user_text, history_turns=history_turns)
    room.append_turn("assistant", text, history_turns=history_turns)
    if any(m.role == "guest" for m in room.members.values()):
        return True
    runtime._create_background_task(runtime._push_live_subtitle(text, source="together_companion"))
    if room.native_v2 is not None and getattr(runtime, "record_visible_turns", False):
        _schedule(runtime, room, text, kind="assistant", transcript=transcript)
    if room.native_v2 is None:
        runtime._create_background_task(runtime._sync_short_term_realtime_continuity(room))
    if getattr(runtime, "sync_astrbot_conversation", False):
        async def sync():
            if room.native_v2 is None or await resolve_room_context(runtime, room) is not None:
                await runtime._record_astrbot_turns(room, user_text, text,
                    visual_context_used=bool(transcript.get("visual_context_used")),
                    visual_digest=transcript.get("visual_digest", ""),
                    message_id="together-output-" + sha256(event_id.encode()).hexdigest())
        runtime._create_background_task(sync())
    return True


def _schedule(runtime, room, text, *, kind, transcript):
    at = runtime.controller.now()
    event_id = (transcript or {}).get("event_id") or "together-room-" + room.room_id + "-" + uuid4().hex
    identifier = event_id if kind == "input" else "together-room-output-" + sha256(event_id.encode()).hexdigest()

    async def observe():
        resolved = await resolve_room_context(runtime, room)
        if resolved is None:
            return
        queue = getattr(resolved.session, "core_reply_observations", None)
        if queue is None:
            return

        def record():
            if current_room_context(runtime, room) != resolved:
                return None
            resolved.session.authorize(resolved.context)
            reference = queue.owner.capture_together(resolved.context, observation_id=identifier,
                event_id=event_id, text=text, at=at, kind=kind)
            resolved.application.notify()
            return reference

        queue.submit(record)

    runtime._create_background_task(observe())
