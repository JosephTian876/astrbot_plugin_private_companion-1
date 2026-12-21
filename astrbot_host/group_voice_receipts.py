"""Track actual group text deliveries while their optional narration is pending."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from hashlib import sha256
from time import monotonic
from weakref import WeakValueDictionary

from companion_v2.conversation.voice_reply import VoiceIntentTier


class _GroupTimeline:
    """Coordinate only later bubbles, using actual visible text returns."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.returned = 0.0

    async def wait_gap(self, gap):
        while True:
            last = self.returned
            remaining = gap - max(0.0, monotonic() - last)
            if remaining <= 0:
                return
            await asyncio.sleep(remaining)
            # A different turn may publish its first bubble during the wait.
            if last == self.returned:
                return


class _TextReceipt:
    def __init__(self, previous):
        self.timeline = previous.timeline if previous is not None else _GroupTimeline()
        self.replaced = False
        self.parts = {}


# A completed event owns its receipt. The registry retains no message text
# and cannot keep a finished event or inactive group alive.
_latest: WeakValueDictionary = WeakValueDictionary()


def _part_key(slot):
    if not isinstance(slot, Mapping):
        return "", ""
    return str(slot.get("slot") or ""), str(slot.get("sender_id") or "")


def note_group_text(state: dict, session: str, text: str) -> None:
    prepared = state.get("prepared")
    if not text or not isinstance(prepared, Mapping) or prepared.get("channel") != "group":
        return
    receipt = state.get("_voice_text_receipt")
    if receipt is None:
        context = prepared.get("context")
        scope = getattr(context, "scope", None)
        binding = getattr(context, "role_binding", None)
        role = getattr(binding, "role", None)
        key = (session, getattr(scope, "installation_id", ""), getattr(scope, "bot_id", ""),
               getattr(scope, "account_id", ""), getattr(scope, "native_scope_id", ""),
               getattr(role, "subject_id", ""), getattr(binding, "revision", 0))
        previous = _latest.get(key)
        if previous is not None:
            previous.replaced = True
        receipt = _TextReceipt(previous)
        _latest[key] = state["_voice_text_receipt"] = receipt
    receipt.timeline.returned = monotonic()
    slot = _part_key(state.get("_multitarget_active_route"))
    receipt.parts.setdefault(slot, sha256()).update("".join(text.split()).encode())


def replaced_narration(state: dict, *, tier, policy, visible: str, slot=None) -> bool:
    """Only a superseded, already visible, unsolicited reading may be omitted."""
    receipt = state.get("_voice_text_receipt")
    if (receipt is None or not receipt.replaced or not visible
            or tier is not VoiceIntentTier.AMBIENT or getattr(policy, "delivery_mode", None) != "voice_and_text"):
        return False
    digest = receipt.parts.get(_part_key(slot))
    return digest is not None and digest.digest() == sha256("".join(visible.split()).encode()).digest()


def slot_current(event, slot) -> bool:
    if not isinstance(slot, Mapping) or slot.get("valid") is False or not slot.get("slot"):
        return True
    from .core_reply_followup_guard import GROUP_MULTITARGET_EXTRA

    bundle = event.get_extra(GROUP_MULTITARGET_EXTRA)
    slots = bundle.get("slot_map") if isinstance(bundle, Mapping) else None
    current = slots.get(slot["slot"]) if isinstance(slots, Mapping) else None
    return (isinstance(current, Mapping) and not current.get("recalled")
            and _part_key(current) == _part_key(slot)
            and str(slot.get("quote_msg_id") or "") in {
                str(current.get("quote_msg_id") or ""), *(str(mid) for mid in current.get("message_ids", ())),
            })


async def target_current(event, state, slot) -> bool:
    """Recheck a historical alias or secondary speaker on the live route."""
    if not slot_current(event, slot):
        return False
    if not isinstance(slot, Mapping) or slot.get("valid") is False:
        return True
    prepared = state["prepared"]
    message_id = slot.get("quote_msg_id")
    if not message_id or message_id == prepared.get("event_id"):
        return True  # The ordinary authorization check covers the trigger.
    recalls = getattr(getattr(state.get("application"), "messages", None), "recalls", None)
    scope = getattr(prepared.get("context"), "scope", None)
    if recalls is not None and scope is not None:
        if await asyncio.to_thread(recalls.recalled, scope, str(message_id), str(slot.get("sender_id") or "")):
            return False
    return slot_current(event, slot)
