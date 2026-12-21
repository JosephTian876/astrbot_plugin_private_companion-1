"""Associate asynchronous room output with the member that started the turn."""

from contextlib import contextmanager
from contextvars import ContextVar

from companion_v2.together.models import RoomTurn


_turn = ContextVar("together_turn", default=None)


@contextmanager
def start_turn(room, member, utterance_id, *, text_only=False):
    # asyncio copies this immutable context into the recognition, generation
    # and speech tasks. A late callback never borrows a newer speaker's ID.
    turn = RoomTurn(member.member_id, utterance_id, member.display_name or "房主",
                    room.mode, room.member_revision, text_only)
    room.active_turn = turn
    token = _turn.set((room.room_id, turn))
    try:
        yield
    finally:
        _turn.reset(token)


def current_turn(room):
    captured = _turn.get()
    return captured[1] if captured and captured[0] == room.room_id else None


def still_current(room, turn):
    return turn is None or (
        not room.integration_closed and room.active_turn is turn
        and turn.mode == room.mode and turn.member_revision == room.member_revision
    )


def correlated(payload, turn):
    if turn is None or payload.get("replayed"):
        return payload
    kind = payload.get("type")
    if kind not in {"user_text", "bot_text", "audio", "tts_fallback", "error", "status", "after_playback_action"}:
        return payload
    fields = {"utterance_id": turn.utterance_id, "replayed": False}
    if kind == "user_text":
        fields.update(member_id=turn.member_id, speaker_label=turn.speaker_label)
    return {**payload, **fields}


def remember_transcript(room, payload):
    """Retain visible text only, never audio, hidden prompt history or playback actions."""
    kind = payload.get("type")
    if payload.get("replayed") or kind not in {"user_text", "bot_text", "audio", "tts_fallback"}:
        return
    if kind in {"audio", "tts_fallback"} and payload.get("stream_turn_id"):
        return
    text = payload.get("display_text") or payload.get("text")
    if not text:
        return
    item = {k: payload[k] for k in ("member_id", "speaker", "speaker_label", "utterance_id", "stream_turn_id")
            if k in payload}
    item.update(type="user_text" if kind == "user_text" else "bot_text", text=text, replayed=True)
    room.recent_transcripts.append(item)
