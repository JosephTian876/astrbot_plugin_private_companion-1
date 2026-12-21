"""One explicit private scene reply. Recording history and delivery have separate receipts."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time

from companion_v2.delivery.media import payload_hash
from companion_v2.delivery.models import DeliveryEnvelope, DeliveryReceipt
from companion_v2.execution.models import TaskError, digest, require
from companion_v2.foundation.refs import OperationRef, VersionRef
from companion_v2.storage.models import OperationState
from companion_v2.storage.repositories import OperationRepository

logger = logging.getLogger(__name__)


def _denied(code):
    return {"ok": False, "error": code, "reason": code, "delivery_status": "unknown"}


class ExtensionSceneChat:
    def __init__(self, api, auth, *, sync):
        self.api, self.auth, self.sync = api, auth, sync

    def check(self):
        if any(type(item) is not str or not item.strip() for item in self.auth.values()):
            raise TaskError("invalid_target_id", "a verified private target is required")
        target, error = self.api._resolve_cep_v2_target(capability="scene_chat.reply", **self.auth)
        if self.sync and not error:
            _, error = self.api._resolve_cep_v2_target(capability="scene_chat.deliver", **self.auth)
        if error or not target:
            raise TaskError(error or "target_not_found", "the original window or consent has changed")
        return target

    async def reply(self, request_id, text, hint, scope):
        if scope != "private":
            return _denied("group_scope_forbidden")
        if (type(self.sync) is not bool or not isinstance(request_id, str) or not 0 < len(request_id) <= 128
                or request_id != request_id.strip() or not isinstance(text, str) or not text.strip()
                or len(text) > 1200 or not isinstance(hint, str) or len(hint) > 4096):
            return _denied("invalid_scene_request")
        try:
            target = await asyncio.to_thread(self.check)
            context = target["context"]
            key = digest([self.auth["extension_id"], context.key, request_id])
            operation = OperationRef("scene-chat-" + key, "cep.scene.chat", context.scope, VersionRef(key, 1), key)
            repository = OperationRepository(target["runtime"])
            reserved = require(await asyncio.to_thread(
                repository.reserve, operation, parameter_hash=digest([text, hint, self.sync]),
                observed_at=self.api.controller.now(),
            ))
            if reserved.replayed:
                # Never repeat generation or a delivery with an uncertain outcome after a restart.
                self.check()
                prior = self.api._scene_replies.get(key)
                if (prior and prior[0] == self.auth["authorization_version"]
                        and time.monotonic() < prior[1]):
                    return {**prior[2], "deduplicated": True}
                return {**_denied("delivery_unknown"), "deduplicated": True}
            result = await self.api._whisper(
                text=text, scene_hint=hint, user_id=target["user_id"], role_id=target["role_id"],
                sync_to_chat=False, authorized=self.check,
            )
            self.check()
            if not result.get("ok"):
                return _denied(result.get("reason") or "reply_unavailable")
            recorded, status = False, "not_requested"
            if self.sync:
                recorded = await self._record(text, result["reply"])
                status = await self._send(operation.operation_id, result["reply"])
            receipt = {**result, "request_id": request_id, "history_recorded": recorded,
                       "delivered": status == "delivered", "synced_to_chat": recorded,
                       "delivery_status": status, "deduplicated": False}
            require(await asyncio.to_thread(
                repository.transition, operation.operation_id, expected_state=OperationState.ACCEPTED,
                next_state=OperationState.UNKNOWN if status == "unknown" else OperationState.COMPLETED,
                observed_at=self.api.controller.now(),
            ))
            self.check()
            cache = self.api._scene_replies
            if len(cache) >= 128:
                cache.pop(next(iter(cache)))
            cache[key] = self.auth["authorization_version"], time.monotonic() + 300, receipt
            return dict(receipt)
        except TaskError as error:
            return _denied(error.code)

    async def _record(self, text, reply):
        from .core_reply_perception import _canonical_umo_and_cid

        target = self.check()
        manager = getattr(self.api.controller.context, "conversation_manager", None)
        if manager is None:
            return False
        origin, expected_id = _canonical_umo_and_cid(target["context"])
        if not expected_id or origin != target["session_id"]:
            return False
        try:
            cid = manager.get_curr_conversation_id(origin)
            if inspect.isawaitable(cid):
                cid = await cid
            if cid != expected_id:
                return False
            self.check()
            result = manager.add_message_pair(
                cid, {"role": "user", "content": text}, {"role": "assistant", "content": reply},
            )
            if inspect.isawaitable(result):
                result = await result
            return result is None or result is True
        except TaskError:
            raise
        except Exception as error:
            logger.warning("Scene history unavailable (%s)", type(error).__name__)
            return False

    async def _send(self, identifier, reply):
        target = self.check()
        session = target["session"]
        send = getattr(session, "send", None)
        binding = getattr(session, "sender_binding", None)
        if not callable(send) or binding is None:
            return "failed"
        context = target["context"]
        envelope = DeliveryEnvelope(identifier, identifier, context, 0, reply, payload_hash(reply),
                                    binding, before_dispatch=self.check)
        try:
            receipt = await send(envelope)
        except Exception as error:
            logger.warning("Unconfirmed scene delivery (%s)", type(error).__name__)
            return "unknown"
        if (not isinstance(receipt, DeliveryReceipt) or receipt.sender != binding
                or receipt.operation_id != identifier or receipt.part_id != identifier
                or receipt.origin_key != context.key or receipt.payload_hash != envelope.payload_hash):
            return "unknown"
        return {"delivered": "delivered", "not_sent": "failed"}.get(receipt.status, "unknown")
