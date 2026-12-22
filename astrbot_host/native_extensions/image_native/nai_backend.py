"""Bridge the installed NAI plugin into the bundled image owner's routes."""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Mapping

from .owner import checked
from .types import BackendResult, NativeImageError, inspect_image, normalize_characters

logger = logging.getLogger(__name__)
PLUGIN_NAME = "astrbot_plugin_nai_image"
_FAILURE_STAGES = frozenset(("prepare", "connect", "submit", "response", "decode", "persist"))
_UPSTREAM_POLICY_REASONS = frozenset({
    "http_402", "policy_blocked", "quota_exceeded", "insufficient_balance", "anlas_disabled", "billing_restricted",
})
_SUBJECT_MODES = frozenset(("character", "scene_only", "edit_preserve"))
_NAI_EDIT_ROLE_PRIORITY = {
    "edit_source": 0,
    "identity": 1,
    "continuity": 2,
    "outfit": 3,
    "pose": 4,
    "scene": 5,
    "style": 6,
    "background": 7,
}


class NAIImageBackend:
    def __init__(self, context, directory):
        self.context = context
        self.directory = Path(directory)
        self.config = {"id": "nai"}

    def _metadata(self):
        getter = getattr(self.context, "get_registered_star", None)
        return getter(PLUGIN_NAME) if callable(getter) else None

    def _api(self):
        metadata = self._metadata()
        if metadata is None or getattr(metadata, "activated", True) is not True:
            return None
        api = getattr(getattr(metadata, "star_cls", None), "extension_api", None)
        if not all(callable(getattr(api, name, None)) for name in
                   ("status", "capability_status", "generate_for_companion")):
            return None
        return api

    def status(self):
        """Return connection state and defaults without copying plugin credentials."""
        result = {"installed": False, "available": False, "reason": "nai_plugin_unavailable",
                  "call_mode": "", "api_profile": "", "default_model": "",
                  "default_style": "", "default_size": "", "prompt_format": "",
                  "artist_slot_name": "", "reference_mode": "",
                  "characters_supported": False, "supports_multi_char": False, "operations": []}
        try:
            metadata = self._metadata()
            if metadata is None:
                return result
            result["installed"] = True
            if getattr(metadata, "activated", True) is not True:
                result["reason"] = "nai_plugin_disabled"
                return result
            api = self._api()
            if api is None:
                result["reason"] = "nai_plugin_incompatible"
                return result
            status = api.status()
            capability = api.capability_status(self)
            available = capability.get("available") is True
            call_mode = str(status.get("call_mode", "direct"))
            declared = capability.get("operations", status.get("operations"))
            if isinstance(declared, (list, tuple)):
                declared_set = set(declared)
                operations = [operation for operation in ("generate", "edit", "mask_edit")
                              if available and operation in declared_set]
                if available and "mask_edit" not in operations and "infill" in declared_set:
                    operations.append("mask_edit")
            else:
                # Older NAI APIs do not declare operations. Both transports can
                # carry references; model-specific validation remains in NAI.
                operations = ["generate"] if available else []
                if (available and call_mode in ("openai", "novelai")
                        and status.get("reference_supported") is True):
                    operations.append("edit")
            supports_multi_char = bool(
                available
                and "generate" in operations
                and (
                    capability.get("supports_multi_char") is True
                    or capability.get("characters_supported") is True
                    or status.get("supports_multi_char") is True
                    or status.get("characters_supported") is True
                )
            )
            result.update(available=available, reason=str(capability.get("reason", ""))[:80],
                          call_mode=call_mode,
                          api_profile=str(status.get("api_profile", ""))[:40],
                          default_model=str(status.get("default_model", ""))[:160],
                          default_style=str(status.get("default_style", ""))[:80],
                          default_size=str(status.get("default_size", ""))[:80],
                          prompt_format=("nai" if "nai" in str(status.get("prompt_format", "")).casefold()
                                         else "natural" if status.get("prompt_format") else ""),
                          artist_slot_name=str(status.get("artist_slot_name", ""))[:80],
                          reference_mode=str(status.get("reference_mode", ""))[:40],
                          characters_supported=supports_multi_char,
                          supports_multi_char=supports_multi_char,
                          operations=operations)
        except Exception:
            result.update(available=False, reason="nai_status_unavailable",
                          characters_supported=False, supports_multi_char=False, operations=[])
        return result

    @property
    def operations(self):
        return tuple(self.status()["operations"])

    async def execute(self, invocation, references, before_dispatch):
        if invocation.model_call is not None:
            return await invocation.model_call("nai", invocation.operation,
                lambda dispatch: self._execute(invocation, references, dispatch), before_dispatch)
        return await self._execute(invocation, references, before_dispatch)

    @staticmethod
    def _select_edit_references(operation, references):
        """NAI edit carries one core reference; prioritize edit_source/identity when trimming."""
        if operation != "edit" or len(references) <= 1:
            return tuple(references), None
        kept = min(
            references,
            key=lambda ref: _NAI_EDIT_ROLE_PRIORITY.get(getattr(ref, "role", ""), 99),
        )
        dropped_roles = [getattr(ref, "role", "") for ref in references if ref is not kept]
        logger.info(
            "[CompanionV2][nai] edit reference limit trimmed references provided=%d kept=1 kept_role=%s dropped_roles=%s",
            len(references),
            getattr(kept, "role", ""),
            dropped_roles,
        )
        return (kept,), {
            "provided": len(references),
            "kept": 1,
            "kept_role": getattr(kept, "role", ""),
        }

    async def _execute(self, invocation, references, before_dispatch):
        api = self._api()
        status = self.status()
        if api is None or invocation.operation not in status["operations"]:
            raise NativeImageError("nai_plugin_unavailable", unconfirmed=False)
        if invocation.parameters.keys() - {"width", "height", "aspect_ratio", "denoising_strength", "characters"}:
            raise NativeImageError("unsupported_image_parameter", unconfirmed=False)
        if "characters" in invocation.parameters and invocation.operation != "generate":
            raise NativeImageError("unsupported_image_parameter", unconfirmed=False)
        effective_references, trimmed_info = self._select_edit_references(invocation.operation, references)
        prepared = invocation.envelope.get("nai_prompt") or {}
        prompt = self._sanitize_nai_prompt(prepared.get("positive", invocation.prompt))
        negative = prepared.get("negative", invocation.negative_prompt)
        negative_mode = prepared.get("negative_mode")
        if negative_mode not in ("merge", "replace"):
            negative_mode = "merge" if "negative_mode" not in prepared and not negative else "replace"
        roles = [reference.role for reference in effective_references]
        image_intent = invocation.envelope.get("image_intent")
        if not isinstance(image_intent, dict):
            image_intent = {}
        arguments = invocation.envelope.get("arguments")
        raw_subject_mode = image_intent.get("subject_mode")
        if not raw_subject_mode and isinstance(arguments, dict):
            raw_subject_mode = arguments.get("subject_mode")
        if isinstance(raw_subject_mode, str) and raw_subject_mode in _SUBJECT_MODES:
            subject_mode = raw_subject_mode
        elif invocation.operation in {"edit", "mask_edit"} and "identity" not in roles and "character" not in roles:
            subject_mode = "edit_preserve"
        else:
            subject_mode = "character"
        preserve_source_style = image_intent.get("preserve_source_style")
        if type(preserve_source_style) is not bool:
            preserve_source_style = subject_mode == "edit_preserve"
        allow_fallback_references = image_intent.get("allow_fallback_references")
        if type(allow_fallback_references) is not bool:
            allow_fallback_references = subject_mode == "character"
        characters_payload = []
        raw_characters = invocation.parameters.get("characters")
        if raw_characters is None and invocation.operation == "generate" and isinstance(arguments, Mapping):
            raw_characters = arguments.get("characters")
        if raw_characters is not None:
            normalized_characters = normalize_characters(raw_characters, allow_tuple=True)
            if normalized_characters:
                if not status["characters_supported"]:
                    raise NativeImageError("unsupported_image_characters", unconfirmed=False)
                for entry in normalized_characters:
                    clean_cap = self._sanitize_nai_prompt(entry["prompt"])
                    clean_cap = clean_cap.strip() if isinstance(clean_cap, str) else ""
                    if not clean_cap:
                        raise NativeImageError("invalid_image_characters", unconfirmed=False)
                    characters_payload.append({
                        "prompt": clean_cap,
                        "x": entry["x"],
                        "y": entry["y"],
                    })
        request = {"prompt_text": prompt, "negative": negative,
                   "negative_mode": negative_mode,
                   "workflow_kind": invocation.operation,
                   "session_key": invocation.scope_key, "reference_roles": roles,
                   "character_source": "companion",
                   "subject_mode": subject_mode,
                   "preserve_source_style": preserve_source_style,
                   "allow_fallback_references": allow_fallback_references}
        if characters_payload:
            request["characters"] = characters_payload
        from ..image_prompt_capture import write_submission
        captured_prompts = {"prompt_text": prompt, "negative": negative}
        if characters_payload:
            captured_prompts["characters"] = characters_payload
        write_submission("nai", captured_prompts,
                         reference_roles=roles, boundary="nai_plugin_input")
        parameters = invocation.parameters
        if "width" in parameters or "height" in parameters:
            if "width" not in parameters or "height" not in parameters:
                raise NativeImageError("invalid_image_parameter", unconfirmed=False)
            request["size"] = f"{parameters['width']}x{parameters['height']}"
        elif "aspect_ratio" in parameters:
            request["ratio"] = parameters["aspect_ratio"]
        if "denoising_strength" in parameters:
            if not 0 < parameters["denoising_strength"] <= 1:
                raise NativeImageError("invalid_image_parameter", unconfirmed=False)
            request["strength"] = parameters["denoising_strength"]
        from ...subprocess_kit import SafeTemporaryDirectory

        self.directory.mkdir(parents=True, exist_ok=True)
        with SafeTemporaryDirectory(prefix="nai-", dir=self.directory) as temporary:
            paths = []
            for index, reference in enumerate(effective_references):
                info = await asyncio.to_thread(inspect_image, reference.data)
                path = Path(temporary) / f"reference-{index}.{info['media_type'].split('/')[1]}"
                await asyncio.to_thread(path.write_bytes, reference.data)
                paths.append(str(path))
            if paths:
                request["reference_image_paths"] = paths
            if api is not self._api() or invocation.operation not in self.operations:
                raise NativeImageError("nai_plugin_unavailable", unconfirmed=False)
            # The existing owner fence must run before NAI can incur any charge.
            await checked(before_dispatch)
            try:
                result = await api.generate_for_companion(self, request)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                timed_out = isinstance(error, TimeoutError)
                connecting = isinstance(error, ConnectionError) or type(error).__name__ == "ClientConnectorError"
                code = ("nai_generation_timed_out" if timed_out else
                        "nai_connect_failed" if connecting else "nai_generation_failed")
                raise NativeImageError(code, diagnostics=self._diagnostic(
                    code, stage="connect" if connecting else "submit", error_type=type(error).__name__,
                    retryable=False)) from None
        if isinstance(result, dict) and result.get("handled") is False and result.get("reason") == "disabled":
            # This legacy capability refusal never enters generation. A newer
            # port can explicitly contradict that guarantee.
            unknown = None if invocation.envelope.get("extension_request") else False
            safe = result.get("submitted", unknown) is False and result.get("may_be_billed", unknown) is False
            raise NativeImageError("nai_plugin_unavailable", unconfirmed=not safe,
                                   diagnostics=self._diagnostic("nai_plugin_unavailable", confirmed=safe,
                                                                stage="prepare", retryable=False))
        if not isinstance(result, dict) or result.get("handled") is not True or not result.get("image_path"):
            code, status, detail, confirmed, retryable = self._classify_failure(result)
            fields = result if isinstance(result, dict) else {}
            raise NativeImageError(code, unconfirmed=not confirmed, diagnostics=self._diagnostic(
                code, confirmed=confirmed, status=status, detail=detail, retryable=retryable,
                stage=fields.get("failure_stage"), submitted=fields.get("submitted"),
                may_be_billed=fields.get("may_be_billed"), error_type=fields.get("error_type")))
        try:
            path = Path(result["image_path"])
            if not path.is_file() or not 0 < path.stat().st_size <= 50 * 1024 * 1024:
                raise ValueError("invalid image path")
            image = await asyncio.to_thread(path.read_bytes)
        except (TypeError, ValueError, OSError) as error:
            raise NativeImageError("nai_output_unavailable", diagnostics=self._diagnostic(
                "nai_output_unavailable", stage="persist", submitted=True, may_be_billed=True,
                retryable=False, error_type=type(error).__name__)) from None
        try:
            await asyncio.to_thread(inspect_image, image)
        except (ValueError, OSError) as error:
            raise NativeImageError("nai_output_invalid", diagnostics=self._diagnostic(
                "nai_output_invalid", stage="decode", submitted=True, may_be_billed=True,
                retryable=False, error_type=type(error).__name__)) from None
        result_meta = result.get("metadata") if isinstance(result.get("metadata"), dict) else {}
        effective_negative = result_meta.get("effective_negative")
        receipt_negative = effective_negative if isinstance(effective_negative, str) else negative
        model_name = str(result_meta.get("model") or status.get("default_model") or "").strip()
        receipt = {
            "backend": "nai",
            "plugin": PLUGIN_NAME,
            "response_received": True,
            "negative_mode": negative_mode,
            **invocation.outfit_prompt_receipt(prompt, receipt_negative),
        }
        if model_name:
            receipt["model"] = model_name
        if trimmed_info is not None:
            receipt["references_trimmed"] = trimmed_info
        return BackendResult(images=(image,), receipt=receipt)

    @staticmethod
    def _sanitize_nai_prompt(prompt):
        """Guard NovelAI against accidental raw JSON blobs or oversized CJK instruction dumps."""
        if not isinstance(prompt, str) or not prompt.strip():
            return prompt
        try:
            from companion_v2.references.prompt_authoring import sanitize_polluted_nai_prompt
            sanitized, reason = sanitize_polluted_nai_prompt(prompt)
        except Exception:
            # Minimal zero-dependency fallback if companion_v2 helper is unavailable.
            raw = prompt.strip()
            has_json = bool(re.search(r'\{\s*"[^"\r\n]{1,64}"\s*:', raw))
            cjk_count = len(re.findall(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]", raw))
            if not has_json and not (len(raw) > 1500 and cjk_count / max(1, len(raw)) >= 0.15):
                return prompt
            reason = "raw_json_blob" if has_json else "oversized_cjk_or_meta_dump"
            stripped = re.sub(r'\{[^{}]{0,4000}\}', " ", raw)
            tags = [
                part.strip() for part in re.split(r"[,，\n;]+", stripped)
                if part.strip() and len(part.strip()) <= 50
                and not re.search(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff{}\"]", part)
            ]
            sanitized = ", ".join(tags[:30])[:600] or "1girl, solo, casual outfit, natural lighting, clean composition, no text"
        if reason:
            logger.warning(
                "[CompanionV2][nai] sanitized polluted NAI prompt reason=%s raw_chars=%d sanitized_chars=%d",
                reason, len(prompt), len(sanitized),
            )
            return sanitized
        return prompt

    @staticmethod
    def _classify_failure(result):
        """Keep failure cause separate from proof that a paid job was never submitted."""
        if not isinstance(result, dict):
            return "nai_generation_unconfirmed", 0, "", False, False
        reason = str(result.get("reason") or "").strip()
        stage = result.get("failure_stage")
        status = result.get("http_status")
        if type(status) is not int or not 100 <= status <= 599:
            status = int(reason[5:]) if re.fullmatch(r"http_[1-5][0-9]{2}", reason) else 0
        # A response status or retry hint says nothing about a preceding
        # reference-encoding charge. Older ports without both flags stay pending.
        safe = result.get("submitted") is False and result.get("may_be_billed") is False
        if stage in ("decode", "persist"):
            code = "nai_output_invalid" if stage == "decode" else "nai_output_unavailable"
            return code, status, "未取得可用的图片。", False, False
        if stage == "connect" or reason == "connection_error":
            code, detail = "nai_connect_failed", "生图服务连接失败。"
        elif reason == "timeout":
            code, detail = "nai_generation_timed_out", "生图请求超时。"
        elif reason in {"no_token", "no_session", "openai_not_configured", "openai_key_missing"} or status in (401, 403):
            code, detail = "nai_plugin_unavailable", "生图服务未配置或授权不可用。"
        elif status == 429 or reason == "rate_limited":
            code, detail = "backend_rate_limited", "上游限流。"
        elif status == 402 or reason in _UPSTREAM_POLICY_REASONS:
            code = "nai_upstream_policy_blocked"
            detail = "暂时禁止消耗 Anlas。" if reason == "anlas_disabled" else "上游额度或策略限制。"
        elif status in (400, 422) or reason in {"no_reference_image", "empty_prompt",
                                                "reference_model_unsupported", "director_ref_rejected"}:
            code, detail = "nai_request_rejected", "上游请求失败，参数不被接受。"
        elif status >= 500 or reason in {"upstream_unavailable", "bad_gateway", "service_unavailable",
                                         "gateway_timeout", "network_error"}:
            code, detail = "nai_upstream_unavailable", "上游生图服务暂不可用。"
        else:
            code, detail = "nai_generation_unconfirmed", ""
        retryable = safe and result.get("retryable") is True and code in {
            "nai_connect_failed", "nai_upstream_unavailable", "backend_rate_limited",
        }
        return code, status, detail, safe, retryable

    @staticmethod
    def _diagnostic(code, *, confirmed=False, status=0, detail="", retryable=False,
                    stage=None, submitted=None, may_be_billed=None, error_type=None):
        entry = {"endpoint_id": "nai", "status": status, "reason": code, "detail": detail,
                 "scope": "endpoint" if confirmed else "unconfirmed", "retry_after": "",
                 "retryable": confirmed and retryable is True}
        if isinstance(stage, str) and stage in _FAILURE_STAGES:
            entry["failure_stage"] = stage
        elif status:
            entry["failure_stage"] = "response"
        if confirmed:
            entry.update(submitted=False, may_be_billed=False)
        else:
            if type(submitted) is bool:
                entry["submitted"] = submitted
            if type(may_be_billed) is bool:
                entry["may_be_billed"] = may_be_billed
        if isinstance(error_type, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", error_type):
            entry["error_type"] = error_type
        return (entry,)
