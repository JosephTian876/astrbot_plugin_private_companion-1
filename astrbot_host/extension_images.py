"""Authorized image receipts for CEP. No backend credentials or prompts in projections."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from datetime import datetime, timezone

from companion_v2.conversation.media.output_settings import (
    apply_prompts, effective_settings, image_request_denial, resolve_image_subject_intent,
    resolve_nai_negative_prompt,
)
from companion_v2.execution.models import TaskError, digest, encode

from .extension_bus import EXTENSION_CAPABILITY_IMAGE_GENERATE
from .native_extensions.image_native.adapter import scope_key
from .native_extensions.image_native.types import (
    MAX_REFERENCE_IMAGES, ImageInvocation, NativeImageError, ReferenceImage,
)


def native_scope(context):
    # This is the provider's identity digest, not the shorter conversation ScopeRef.key.
    return scope_key(json.loads(encode(context)))


def generated_artifact(metadata, target):
    receipt = metadata.get("operation_receipt") or {}
    if (metadata.get("origin_key") != target["window_id"]
            or receipt.get("origin_key") != target["window_id"]
            or receipt.get("state") != "succeeded"
            or metadata.get("operation") not in ("generate", "edit", "mask_edit")):
        raise NativeImageError("artifact_not_found")
    data = {key: metadata[key] for key in ("artifact_id", "media_type", "width", "height", "size_bytes", "sha256")}
    data.update(kind="image", origin="generated", status="completed", content_type=metadata["media_type"],
                role_id=target["role_id"], user_id=target["user_id"], window_id=target["window_id"])
    if "completed_at" in metadata:
        data["created_at"] = datetime.fromtimestamp(metadata["completed_at"], timezone.utc).isoformat()
    return data


def _error(reason, *, unsent=False, retryable=False):
    return {"ok": False, "status": "failed" if unsent else "unknown", "reason": reason,
            "retryable": unsent and retryable,
            **({"failure_stage": "prepare", "submitted": False, "may_be_billed": False} if unsent else {})}


def _receipt(operation):
    state = operation["state"]
    receipt = operation["receipt"]
    if state == "succeeded":
        backend = receipt.get("backend") or {}
        return {"ok": True, "status": "completed", "submitted": True, "may_be_billed": True,
                "artifact_id": receipt["artifacts"][0]["artifact_id"], "retryable": False,
                "provider": backend.get("backend", ""), "model": backend.get("model", ""), "reason": ""}
    if state in ("prepared", "dispatching", "pending"):
        return {"ok": True, "status": "accepted", "retryable": False, "reason": state,
                **({"submitted": True, "may_be_billed": True} if state == "pending" else {})}
    error = operation.get("error", "")
    result = _error(error if re.fullmatch("[a-z_0-9]{1,96}", error) else "image_execution_unconfirmed")
    diagnostics = receipt.get("diagnostics") or []
    if diagnostics:
        last = diagnostics[-1]
        if last.get("failure_stage") in {"prepare", "connect", "submit", "response", "decode", "persist"}:
            result["failure_stage"] = last["failure_stage"]
        if type(last.get("status")) is int and 100 <= last["status"] <= 599:
            result["http_status"] = last["status"]
        if re.fullmatch("[A-Za-z][A-Za-z_0-9]{0,79}", str(last.get("error_type") or "")):
            result["error_type"] = last["error_type"]
        for flag in ("submitted", "may_be_billed"):
            if any(row.get(flag) is True for row in diagnostics):
                result[flag] = True
            elif state == "failed" and all(row.get(flag) is False for row in diagnostics):
                result[flag] = False
        if result.get("submitted") is False and result.get("may_be_billed") is False:
            result.update(status="failed", retryable=last.get("retryable") is True)
    return result


def _references(payload):
    rows = payload.get("references", [])
    if type(rows) is not list or len(rows) > MAX_REFERENCE_IMAGES:
        raise NativeImageError("invalid_image_references")
    refs = []
    for index, row in enumerate(rows):
        if type(row) is not dict or set(row) != {"role", "content", "sha256"}:
            raise NativeImageError("invalid_image_reference")
        role = row["role"]
        if role not in ("reference", "edit_source", "edit_mask") or not isinstance(row["sha256"], str):
            raise NativeImageError("invalid_image_reference")
        refs.append(ReferenceImage(f"ext-{index}", row["content"], row["sha256"], row["sha256"],
                                   "scene" if role == "reference" else role))
    roles = [item.role for item in refs]
    if payload["operation"] == "edit" and ("edit_source" not in roles or "edit_mask" in roles):
        raise NativeImageError("missing_edit_source")
    if payload["operation"] == "mask_edit" and sorted(roles) != ["edit_mask", "edit_source"]:
        raise NativeImageError("invalid_mask_reference_roles")
    return tuple(refs)


def _prepare(payload, resolved, key, settings):
    if set(payload) - {"source_plugin", "request_id", "attempt", "operation", "prompt", "negative_prompt",
                       "include_character", "aspect_ratio", "model", "references"}:
        raise NativeImageError("unsupported_image_parameter")
    operation = payload.get("operation")
    if operation not in ("generate", "edit", "mask_edit"):
        raise NativeImageError("unsupported_image_operation")
    model = payload.get("model", "")
    prompt, negative = payload.get("prompt"), payload.get("negative_prompt", "")
    include = payload.get("include_character", False)
    if (type(include) is not bool or not isinstance(model, str) or len(model) > 160
            or not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 16384
            or not isinstance(negative, str) or len(negative) > 8192):
        raise NativeImageError("invalid_image_request")
    refs = _references(payload)
    roles = tuple(item.role for item in refs)
    action = "image." + operation
    arguments = {"prompt": prompt, "negative_prompt": negative,
                 "subject_mode": "character" if include else "edit_preserve" if refs else "scene_only"}
    params = {"aspect_ratio": payload["aspect_ratio"]} if payload.get("aspect_ratio") else {}
    intent = resolve_image_subject_intent(arguments, action, settings, reference_roles=roles)
    prompts = apply_prompts(arguments, action, settings, reference_roles=roles)
    nai_style = settings.get("style_prompt", "") if settings.get("apply_style_prompt_to_nai") else ""
    nai = apply_prompts(arguments, action, {**settings, "style": "custom", "style_prompt": nai_style},
                        reference_roles=roles)
    neg, mode = resolve_nai_negative_prompt(arguments, action, settings)
    envelope = {
        "extension_request": True, "extension_model": model, "action": action, "arguments": arguments,
        "image_intent": {k: intent[k] for k in ("subject_mode", "preserve_source_style", "allow_fallback_references")},
        "image_prompt": {"positive": prompts["prompt"], "negative": prompts["negative_prompt"]},
        "nai_prompt": {"positive": nai["prompt"], "negative": neg, "negative_mode": mode},
    }
    return ImageInvocation(native_scope(resolved["context"]), key, key, resolved["window_id"], operation,
                           prompt, negative, parameters=params, reference_ids=tuple(r.reference_id for r in refs),
                           envelope=envelope), refs


class ExtensionImageJob:
    """Use the normal native image owner and durable operation ID for submission and read-only recovery."""

    def __init__(self, api, extension_id, token, version, user_id, account_id, role_id, window_id):
        self.api = api
        self.auth = dict(extension_id=extension_id, extension_token=token, authorization_version=version,
                         user_id=user_id, account_id=account_id, role_id=role_id, window_id=window_id,
                         capability=EXTENSION_CAPABILITY_IMAGE_GENERATE)

    def _key(self, request_id, attempt):
        if (type(attempt) is not int or attempt < 1 or type(request_id) is not str
                or not request_id.strip() or request_id != request_id.strip() or len(request_id) > 128):
            raise NativeImageError("invalid_image_request_id")
        return "cep-image-" + digest([self.auth["extension_id"], self.auth["window_id"], request_id, attempt])

    def _target(self):
        if any(not isinstance(item, str) or not item.strip() for item in self.auth.values()):
            raise NativeImageError("invalid_target_id")
        target, error = self.api._resolve_cep_v2_target(**self.auth)
        if error or not target or not self.auth["authorization_version"]:
            raise NativeImageError(error or "authorization_changed")
        return target

    def _check(self, owner, action):
        target = self._target()
        application, context = target["application"], target["context"]
        native = getattr(self.api.controller, "native_extensions", None)
        external = getattr(application, "external", None)
        if (native is None or external is None or owner is None or not callable(getattr(owner, "execute", None))
                or self.api._resolve_native_image_owner(application) is not owner
                or not external.is_invokable(action, context, application.tasks.now())):
            raise NativeImageError("image_provider_unavailable")
        current = any(d.descriptor.tool.action == action and native.current_declaration(d.host_tool_id) == d
                      for d in native.declarations())
        if not current:
            raise NativeImageError("image_operation_disabled")
        settings = effective_settings(target["runtime"], context)
        denial = image_request_denial(target["runtime"], context, settings)
        if denial:
            raise NativeImageError(denial[0])
        return settings

    async def _dispatch(self, owner, action):
        context = self._target()["context"]
        guard = getattr(self.api.controller.native_extensions, "role_guard", None)
        if callable(guard):
            await guard(context.scope, context.role_binding)
        self._check(owner, action)

    async def submit(self, payload):
        if not isinstance(payload, dict) or payload.get("source_plugin") != self.auth["extension_id"]:
            return _error("invalid_source_plugin", unsent=True)
        try:
            target = self._target()
            key = self._key(payload.get("request_id"), payload.get("attempt"))
            owner = self.api._resolve_native_image_owner(target["application"])
            action = "image." + str(payload.get("operation"))
            settings = self._check(owner, action)
            invocation, refs = await asyncio.to_thread(_prepare, payload, target, key, settings)
            self._check(owner, action)
        except (NativeImageError, TaskError) as error:
            return _error(error.code, unsent=True,
                          retryable=error.code in {"image_provider_unavailable", "unsupported_image_operation"})
        try:
            record = await owner.execute(invocation, references=refs,
                                         before_dispatch=lambda: self._dispatch(owner, action))
            self._target()
            return _receipt(record)
        except (NativeImageError, TaskError) as error:
            return _error(error.code)
        except (sqlite3.Error, OSError):
            return _error("image_receipt_unavailable")

    async def status(self, request_id, attempt):
        try:
            target = self._target()
            owner = self.api._resolve_native_image_owner(target["application"])
            if owner is None:
                return _error("image_provider_unavailable")
            scope = native_scope(target["context"])
            record = owner.store.by_request(scope, self._key(request_id, attempt))
            request = record["request"]
            if request.get("origin_key") != target["window_id"] or not request["envelope"].get("extension_request"):
                return _error("image_operation_not_found")
            if record["state"] == "pending":
                action = "image." + request["operation"]
                record = await owner.recover(scope, record["id"], authorize=lambda: self._dispatch(owner, action))
            self._target()
            return _receipt(record)
        except (NativeImageError, TaskError) as error:
            return _error(error.code)
        except (sqlite3.Error, OSError):
            return _error("image_receipt_unavailable")
