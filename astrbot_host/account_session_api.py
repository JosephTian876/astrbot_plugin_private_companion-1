"""Dashboard-owned account bindings and native session controls."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import asdict
import json
import logging

from astrbot.api.web import request
from astrbot.core import sp

from companion_v2.adapters.astrbot.native import bounded_native_lookup, native_client_connected, native_platform_client, route_id
from companion_v2.execution.models import TaskError, digest
from .management_identity import current_request_username, require_controller_management_operator
from .model_settings import configured_fallback_ids, requested_fallback_ids, write_fallback_ids
from .multi_settings import MultiHostSettings
from .native import remember_session_settings
from .settings import HostControlError, repair_host_policy_sections
from .bootstrap_provider import (resolve_bootstrap_provider, supported_text_provider,
                                 text_provider_catalog, text_provider_predicate)


PREFIX = "/astrbot_plugin_private_companion/accounts"
logger = logging.getLogger(__name__)


class AccountSessionWebAPI:
    def __init__(self, controller):
        self.controller = controller
        self._session_updates = asyncio.Lock()

    def routes(self):
        return [(PREFIX, self.get, ["GET"], "Read account bindings and native session topology"),
                (PREFIX, self.save, ["POST"], "Apply reviewed account and group bindings"),
                (PREFIX + "/model-provider", self.save_model_provider, ["POST"],
                 "Choose the shared model provider used to initialize the V2 host"),
                (PREFIX + "/role", self.add_role, ["POST"],
                 "Create a companion role for one connected Bot and selected native personas"),
                (PREFIX + "/window-link", self.link_window, ["POST"],
                 "Merge private windows into a primary window or share their role"),
                (PREFIX + "/window-unlink", self.unlink_window, ["POST"],
                 "Remove one private-window merge"),
                (PREFIX + "/group-target", self.save_group_target, ["POST"],
                 "Enable or disable one discovered group target"),
                (PREFIX + "/session", self.save_session, ["POST"], "Manage a discovered native session")]

    def _admin(self):
        username = current_request_username(request)
        require_controller_management_operator(self.controller, username)
        if request.query:
            raise TaskError("account_config_invalid", "query fields are not allowed")

    def _model_providers(self):
        """Return loaded AstrBot providers that can start the V2 host."""
        context = getattr(self.controller, "context", None)
        expected_type = text_provider_predicate(getattr(self.controller, "native_types", None))
        if context is None:
            return []
        return text_provider_catalog(context, expected_type)

    def _configured_provider_id(self):
        config = getattr(self.controller, "config", {})
        section = config.get("model", {}) if isinstance(config, dict) else {}
        return str(section.get("provider_id", "")) if isinstance(section, dict) else ""

    def _configured_fallbacks(self):
        config = getattr(self.controller, "config", {})
        section = config.get("model", {}) if isinstance(config, dict) else {}
        return configured_fallback_ids(section) if isinstance(section, dict) else ()

    def _model_selection(self):
        context = getattr(self.controller, "context", None)
        expected_type = text_provider_predicate(getattr(self.controller, "native_types", None))
        if context is None:
            return None
        return resolve_bootstrap_provider(context, expected_type, self._configured_provider_id())

    def _model_view(self):
        configured = self._configured_provider_id()
        backups = self._configured_fallbacks()
        context = getattr(self.controller, "context", None)
        expected_type = text_provider_predicate(getattr(self.controller, "native_types", None))
        selection = (resolve_bootstrap_provider(context, expected_type, configured)
                     if context is not None else None)
        providers = self._model_providers()
        if selection is not None and selection.provider_id and not any(
                item["id"] == selection.provider_id for item in providers):
            providers.append({"id": selection.provider_id, "name": selection.name or selection.provider_id})
        effective_id = selection.provider_id if selection is not None else ""
        source = selection.source if selection is not None else "unavailable"
        if configured and source == "fallback":
            # A saved provider is a reviewed choice; never switch it silently.
            effective_id, source = configured, "unavailable"
        return {"provider_id": effective_id, "provider_source": source,
                "configured_provider_id": configured,
                "fallback_provider_id": next(iter(backups), ""),
                "fallback_provider_ids": list(backups),
                "providers": providers}

    def _view(self):
        controller = self.controller
        section = controller.config.get("multi_host", {})
        targets = deepcopy(section.get("targets", []))
        groups = deepcopy(section.get("group_targets", []))
        personas = deepcopy(section.get("personas", []))
        configured_personas = personas
        parsed = None
        try:
            # Reading through the same parser as the runtime keeps a persona that
            # is shared by several Bot accounts on one role id in the editor too.
            # The controller already holds the parsed settings; only reparse when
            # the host has not assembled them yet.
            parsed = getattr(controller, "settings", None)
            if parsed is None or not hasattr(parsed, "personas"):
                parsed = MultiHostSettings.parse(controller.config)
            personas = [asdict(mapping) for mapping in parsed.personas]
        except (HostControlError, ValueError):
            pass
        enabled = bool(section.get("enabled", False))
        accounts = {(row["platform_id"], row["account_id"], row["bot_id"]):
                    {name: row[name] for name in ("platform_id", "account_id", "bot_id")}
                    for row in [*section.get("accounts", []), *targets, *groups]}
        return {"mode": "multi", "enabled": enabled,
                "accounts": list(accounts.values()), "personas": personas, "sessions": targets, "groups": groups,
                "window_links": deepcopy(section.get("window_links", [])),
                "window_link_token": self._link_token(section),
                "binding_details": {
                    "installation_id": getattr(parsed, "installation_key", section.get("installation_id", "")),
                    "capabilities": list(getattr(parsed, "capabilities", section.get("capabilities")) or []),
                    "personas": configured_personas,
                },
                "model": self._model_view()}

    async def _discovered(self):
        from .setup_api import SetupWebAPI
        setup = getattr(self.controller, "_setup_api", None) or SetupWebAPI(self.controller)
        response = await setup.api_targets()
        if response.get("status") != "ok":
            data = response.get("data") if isinstance(response.get("data"), dict) else {}
            code = data.get("code") or response.get("message") or "setup_targets_unavailable"
            reason = response.get("reason") or "the native session directory could not be read"
            raise TaskError(code, reason)
        discovered = deepcopy(response["data"])
        lookup = getattr(getattr(self.controller, "context", None), "get_platform_inst", None)
        if callable(lookup):
            for row in discovered.get("accounts", []):
                row["connection_status"] = self._connection_status(lookup, row)
        return discovered

    @staticmethod
    def _connection_status(lookup, account):
        # Read adapter-owned objects only; no login, transport call or runtime
        # mutation. These hints explain a refusal, never authorize a save.
        try:
            platform = lookup(account["platform_id"])
            if platform is None:
                return "platform_unavailable"
            client = native_platform_client(platform)
            if client is None:
                return "client_unavailable"
            return ("ready" if native_client_connected(platform, account["account_id"], client)
                    else "account_unavailable")
        except Exception:
            return "unknown"

    async def get(self):
        try:
            self._admin()
            view, discovered = await asyncio.gather(
                asyncio.to_thread(self._view),
                self._discovered(),
            )
            return {"status": "ok", "data": {**view, "discovered": discovered}}
        except (TaskError, HostControlError) as error:
            return self._error(error.code, str(error))

    async def add_role(self):
        """Add one role without replacing concurrent account, window or group edits."""
        try:
            self._admin()
            body = await self._body()
            if set(body) != {"platform_id", "account_id", "bot_id", "persona_ids", "role_id"}:
                raise TaskError("account_config_invalid", "select a Bot, at least one native persona and a role name")
            platform_id, account_id, bot_id, persona_ids, role_id = (body[key] for key in
                ("platform_id", "account_id", "bot_id", "persona_ids", "role_id"))
            if any(type(value) is not str or not value.strip() or len(value) > 128
                   for value in (platform_id, account_id, bot_id, role_id)) or (
                   type(persona_ids) is not list or not persona_ids or len(persona_ids) > 128 or
                   any(type(value) is not str or not value.strip() or len(value) > 128
                       for value in persona_ids) or len(set(persona_ids)) != len(persona_ids)):
                raise TaskError("account_config_invalid", "select a Bot, at least one native persona and a role name")
            role_id = role_id.strip()
            account = (platform_id, account_id, bot_id)
            discovered = await self._discovered()
            if not any((item["platform_id"], item["account_id"], item["bot_id"]) == account
                       for item in discovered["accounts"]):
                raise TaskError("account_config_invalid", "the selected Bot is no longer connected")
            available_personas = {item["persona_id"] for item in discovered["personas"]
                                  if item["bot_id"] == bot_id}
            if not set(persona_ids) <= available_personas:
                raise TaskError("host_persona_unavailable", "select a loaded AstrBot persona")

            def build_candidate():
                expected = deepcopy(dict(self.controller.config))
                candidate = deepcopy(expected)
                section = candidate.setdefault("multi_host", {})
                if type(section) is not dict:
                    raise TaskError("account_config_invalid", "the shared host configuration is invalid")
                saved_personas = section.setdefault("personas", [])
                if any(item.get("bot_id") == bot_id and item.get("persona_id") in persona_ids
                       for item in saved_personas):
                    raise TaskError("account_role_persona_in_use", "this persona already belongs to a role")
                if any(item.get("bot_id") == bot_id and item.get("role_id") == role_id
                       for item in saved_personas):
                    raise TaskError("account_role_name_in_use", "choose another role name for this Bot")
                accounts = section.setdefault("accounts", [])
                if not any((item.get("platform_id"), item.get("account_id"), item.get("bot_id")) == account
                           for item in accounts):
                    accounts.append(dict(zip(("platform_id", "account_id", "bot_id"), account)))
                targets = section.setdefault("targets", [])
                if not any((item.get("platform_id"), item.get("account_id"), item.get("bot_id")) == account
                           and str(item.get("participant_id")) == "*" for item in targets):
                    targets.append({"target_id": "private-" + digest((platform_id, account_id, "*"))[:20],
                                    "platform_id": platform_id, "account_id": account_id,
                                    "bot_id": bot_id, "participant_id": "*"})
                saved_personas.extend({"bot_id": bot_id, "persona_id": persona_id, "role_id": role_id}
                                      for persona_id in persona_ids)
                section["enabled"] = True
                MultiHostSettings.parse(candidate)
                return expected, candidate

            expected, candidate = await asyncio.to_thread(build_candidate)
            result = await self.controller.apply_bindings(candidate, expected_config=expected)
            return {"status": "ok", "data": {**result, "bot_id": bot_id,
                                             "persona_ids": persona_ids, "role_id": role_id}}
        except (TaskError, HostControlError) as error:
            return self._error(error.code, str(error))
        except (ValueError, TypeError, KeyError):
            return self._error("account_config_invalid", "the role could not be validated")
        except OSError:
            return self._error("account_config_save_failed", "the role could not be saved")

    @staticmethod
    def _link_token(section):
        return digest([section.get(name, []) for name in ("targets", "personas", "window_links")])

    @classmethod
    def _change_links(cls, expected, body, *, unlink):
        candidate = deepcopy(expected)
        section = candidate.setdefault("multi_host", {})
        primary = body.get("primary_target_id")
        selected = body.get("alias_target_ids")
        allowed = {"primary_target_id", "alias_target_ids", "edit_token"}
        if not unlink:
            allowed.add("mode")
        if set(body) - allowed or type(primary) is not str or not primary.strip():
            raise TaskError("account_config_invalid", "select a primary window")
        if "edit_token" in body and body["edit_token"] != cls._link_token(section):
            raise TaskError("account_session_changed", "window assignments changed")
        links = section.setdefault("window_links", [])
        if not isinstance(links, list) or not all(isinstance(row, dict) for row in links):
            raise TaskError("account_config_invalid", "invalid saved links")
        matches = [link for link in links if link.get("primary_target_id") == primary]
        if len(matches) > 1:
            raise TaskError("account_session_ambiguous", "multiple groups share this primary")
        current = matches[0] if matches else None
        existing = list(current.get("alias_target_ids", ())) if current else []
        if unlink and selected is None and len(existing) == 1:
            selected = existing  # Older clients only sent the primary.
        if (type(selected) is not list or not 1 <= len(selected) <= 128
                or any(type(item) is not str or not item or item != item.strip() for item in selected)
                or len(set(selected)) != len(selected) or primary in selected):
            raise TaskError("account_config_invalid", "select exact private windows")
        if unlink:
            if current is None or not set(selected).issubset(existing):
                raise TaskError("account_session_changed", "the selected link no longer exists")
            remaining = [item for item in existing if item not in selected]
            if remaining:
                current["alias_target_ids"] = remaining
            else:
                links.remove(current)
        else:
            mode = body.get("mode")
            if mode not in ("primary", "role"):
                raise TaskError("account_config_invalid", "select a valid sharing mode")
            for other in links:
                if other is current:
                    continue
                taken = {other.get("primary_target_id"), *other.get("alias_target_ids", [])}
                if primary in taken or taken.intersection(selected):
                    raise TaskError("host_mappings_conflict", "detach the existing window link first")
            if current and current.get("mode", "primary") != mode and not set(existing).issubset(selected):
                raise TaskError("account_session_changed", "review all affected windows before changing mode")
            # MultiSession resolves the primary role on capture. Rewriting an
            # account's persona mapping here also changes unrelated windows.
            if current is None:
                current = {"primary_target_id": primary}
                links.append(current)
            current.update(mode=mode, alias_target_ids=list(dict.fromkeys([*existing, *selected])))
        MultiHostSettings.parse(candidate)
        return candidate, links

    async def _edit_links(self, *, unlink):
        try:
            self._admin()
            body = await self._body()
            expected = deepcopy(dict(self.controller.config))
            candidate, links = await asyncio.to_thread(self._change_links, expected, body, unlink=unlink)
            result = await self.controller.apply_bindings(candidate, expected_config=expected)
            return {"status": "ok", "data": {**result, "window_links": links}}
        except (TaskError, HostControlError) as error:
            return self._error(error.code, str(error))
        except (ValueError, TypeError, KeyError):
            return self._error("account_config_invalid", "the window link could not be validated")

    async def link_window(self):
        return await self._edit_links(unlink=False)

    async def unlink_window(self):
        return await self._edit_links(unlink=True)

    @staticmethod
    def _error(code, reason):
        from .web_api import outcome_response
        from companion_v2.foundation.outcome import Outcome
        return outcome_response(Outcome.failed(code, reason))

    @staticmethod
    async def _body():
        raw = await request.body()
        if len(raw) > 65536:
            raise TaskError("account_config_invalid", "configuration is too large")
        try:
            def unique(pairs):
                result = {}
                for key, value in pairs:
                    if key in result:
                        raise TaskError("account_config_invalid", "duplicate account setting")
                    result[key] = value
                return result
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise TaskError("account_config_invalid", "configuration must be UTF-8 JSON") from error
        if type(data) is not dict:
            raise TaskError("account_config_invalid", "configuration must be an object")
        return data

    async def save_session(self):
        try:
            self._admin()
            body = await self._body()
            editable = {"llm_enabled", "tts_enabled", "session_enabled", "persona_id"}
            if (set(body) - {"session_key", "edit_token", *editable} or not editable.intersection(body)
                    or type(body.get("session_key")) is not str
                    or ("edit_token" in body and (type(body["edit_token"]) is not str or not body["edit_token"]))):
                raise TaskError("account_config_invalid", "select a native session and its settings")
            if any(field in body and type(body[field]) is not bool
                   for field in ("llm_enabled", "tts_enabled", "session_enabled")):
                raise TaskError("account_config_invalid", "session switches must be booleans")
            async with self._session_updates:
                return await self._save_session(body)
        except (TaskError, HostControlError) as error:
            return self._error(error.code, str(error))
        except OSError:
            return self._error("account_config_save_failed", "the account settings could not be saved")

    def _invalidate_window(self, topology, row, *, persona):
        if persona:
            topology.invalidate_persona_selection(row)
        setup = getattr(self.controller, "_setup_api", None)
        if setup is not None:
            setup.invalidate_targets()

    async def _save_session(self, body):
        async with self.controller._control_lock:
            if self.controller._terminated:
                raise TaskError("staging_host_terminated", "the plugin has stopped")
            topology = self.controller.session_topology
            settings = getattr(self.controller, "settings", None)
            context = self.controller.context
            host_version = getattr(getattr(self.controller, "native_types", None), "version", None)
        row = await topology.select(body["session_key"])
        if row is None or not row["native"] or row.get("details_available") is False:
            raise TaskError("account_session_unavailable", "the selected native session is no longer available")
        if "edit_token" in body and body["edit_token"] != row.get("edit_token"):
            raise TaskError("account_session_changed", "the selected native window has changed")
        if "persona_id" in body:
            from .persona_catalog import available_personas
            persona = body["persona_id"]
            if type(persona) is not str or persona not in ["", "[%None]", *await available_personas(context)]:
                raise TaskError("host_persona_unavailable", "select a currently loaded AstrBot persona")
            if row["managed"] and persona:
                view = await asyncio.to_thread(self._view)
                if not any(
                        item["bot_id"] == row["bot_id"] and item["persona_id"] == persona
                        for item in view["personas"]):
                    raise TaskError("account_session_persona_unmapped", "add this persona to the Bot bindings first")
        umo = row["unified_msg_origin"]
        changes = {
            field: body[field]
            for field in ("llm_enabled", "tts_enabled", "session_enabled", "persona_id")
            if field in body
        }
        from .astrbot_compat import SessionOverridesCompat
        if "edit_token" in body:
            current = await SessionOverridesCompat.read(
                umo, context=context, sp_client=sp, host_version=host_version)
            defaults = {"persona_id": "", "llm_enabled": True, "tts_enabled": True, "session_enabled": True}
            for field in changes:
                observed = row.get("persona_override" if field == "persona_id" else field, defaults[field])
                if current.get(field, defaults[field]) != observed:
                    remember_session_settings(umo, current)
                    self._invalidate_window(topology, row, persona="persona_id" in changes)
                    raise TaskError("account_session_changed", "session settings were updated elsewhere")
            manager = getattr(context, "conversation_manager", None)
            current_id = await bounded_native_lookup(manager.get_curr_conversation_id(umo), operation="conversation_verify")
            if current_id != row.get("conversation_id"):
                raise TaskError("account_session_changed", "the selected conversation changed")
        async with self.controller._control_lock:
            if self.controller._terminated:
                raise TaskError("staging_host_terminated", "the plugin has stopped")
            if (self.controller.session_topology is not topology
                    or getattr(self.controller, "settings", None) is not settings):
                raise TaskError("account_session_changed", "the host profile changed")
            self._admin()
        services = await SessionOverridesCompat.write(
            umo, changes, context=context, sp_client=sp, host_version=host_version,
        )
        remember_session_settings(umo, services)
        self._invalidate_window(topology, row, persona="persona_id" in changes)
        return {"status": "ok", "data": {"saved": True, "requires_reload": False}}

    async def save_group_target(self):
        try:
            self._admin()
            controller = self.controller
            body = await self._body()
            fields = {"platform_id", "account_id", "bot_id", "group_id", "enabled"}
            if set(body) != fields or type(body.get("enabled")) is not bool:
                raise TaskError("account_config_invalid", "select one group target and its desired state")
            enabled = body["enabled"]
            platform_id, account_id, bot_id, group_id = (body[name] for name in
                ("platform_id", "account_id", "bot_id", "group_id"))
            if any(type(value) is not str or len(value) > 128
                   for value in (platform_id, account_id, bot_id, group_id)):
                raise TaskError("account_config_invalid", "group target identity fields must be nonempty text")
            if not platform_id.strip() or not group_id.strip():
                raise TaskError("account_config_invalid", "group target identity fields must be nonempty text")
            if enabled and (not account_id.strip() or not bot_id.strip()):
                raise TaskError("account_group_target_route_unresolved",
                                "the native group session is not associated with one connected Bot account yet")
            if not account_id.strip() or not bot_id.strip():
                raise TaskError("account_config_invalid", "group target identity fields must be nonempty text")
            account_id = route_id(account_id)
            group_id = route_id(group_id)
            current = await asyncio.to_thread(self._view)
            route = (platform_id, account_id, bot_id, group_id)
            group_rows = deepcopy(current["groups"])
            existing = next((row for row in group_rows if
                (row["platform_id"], row["account_id"], row["bot_id"], row["group_id"]) == route), None)
            if enabled and existing is None:
                account_key = (platform_id, account_id, bot_id)
                if account_key not in {(row["platform_id"], row["account_id"], row["bot_id"])
                                       for row in current["accounts"]}:
                    raise TaskError("account_group_target_account_required",
                                    "bind this Bot account and persona in account management first")
                if group_id != "*":
                    discovered = await self._discovered()
                    if not any(row.get("scope_kind") == "group"
                               and row.get("platform_id") == platform_id
                               and row.get("account_id") in ("", account_id)
                               and row.get("group_id") == group_id
                               for row in discovered.get("targets", [])):
                        issue = next((item for item in discovered.get("directory", {}).get("issues", [])
                                      if item.get("platform_id") in ("", platform_id)), None)
                        if issue:
                            raise TaskError(issue["code"], issue["reason"])
                        raise TaskError("account_group_target_unavailable",
                                        "select a group currently present in the native session directory")
                target_id = "group-" + digest((platform_id, account_id, group_id))[:20]
                group_rows.append({"target_id": target_id, "platform_id": platform_id,
                                   "account_id": account_id, "bot_id": bot_id, "group_id": group_id})
            elif enabled:
                target_id = existing["target_id"]
            elif existing is None:
                return {"status": "ok", "data": {"saved": True, "configured": False, "target_id": None}}
            else:
                target_id = existing["target_id"]
                group_rows.remove(existing)

            def prepare_group_candidate():
                candidate = deepcopy(dict(controller.config))
                section = candidate.setdefault("multi_host", {})
                if type(section) is not dict:
                    raise TaskError("account_config_invalid", "group targets require a valid shared host configuration")
                section["group_targets"] = group_rows
                MultiHostSettings.parse(candidate)
                return candidate

            candidate = await asyncio.to_thread(prepare_group_candidate)
            result = await controller.apply_bindings(candidate)
            return {"status": "ok", "data": {"saved": True, "configured": enabled,
                                                   "target_id": target_id if enabled else None,
                                                   "requires_reload": result["requires_reload"],
                                                   "requires_initialize": result["requires_initialize"],
                                                   "waiting_accounts": list(result.get("waiting_accounts") or ())}}
        except (TaskError, HostControlError) as error:
            return self._error(error.code, str(error))
        except (ValueError, TypeError, KeyError):
            return self._error("account_config_invalid", "the selected group target could not be validated")
        except OSError:
            return self._error("account_config_save_failed", "the group access setting could not be saved")
        except Exception as error:
            logger.exception("V2 group target update failed")
            detail = " ".join(str(error).split())
            reason = f"{type(error).__name__}: {detail[:512]}" if detail else type(error).__name__
            return self._error("account_group_target_apply_failed", reason)

    async def save_model_provider(self):
        """Persist the global default text provider (and optional fallback) without requiring a live role runtime."""
        try:
            self._admin()
            body = await self._body()
            if (not body or "provider_id" not in body
                    or set(body) - {"provider_id", "fallback_provider_id", "fallback_provider_ids"}
                    or type(body.get("provider_id")) is not str):
                raise TaskError("account_model_provider_invalid", "choose a valid default model provider")
            provider_id = body["provider_id"].strip()
            if len(provider_id) > 512:
                raise TaskError("account_model_provider_invalid", "the shared model provider id is invalid")

            def persist_provider_sync():
                available = {item["id"] for item in self._model_view()["providers"]}
                expected_type = text_provider_predicate(getattr(self.controller, "native_types", None))
                context = getattr(self.controller, "context", None)
                effective_auto_id = ""
                if provider_id:
                    provider = (context.get_provider_by_id(provider_id)
                                if context is not None else None)
                    # ``expected_type`` may be NativeAdapterTypes.is_text_provider, a bound
                    # method; never use it as the second argument of isinstance().
                    if (provider is None or provider_id not in available
                            or not supported_text_provider(provider, expected_type)):
                        raise TaskError("host_provider_unavailable",
                                        "choose a loaded AstrBot text provider supported by V2")
                else:
                    auto_selection = (resolve_bootstrap_provider(context, expected_type, "")
                                      if context is not None else None)
                    if (auto_selection is not None and auto_selection.source == "auto"
                            and auto_selection.provider_id):
                        effective_auto_id = auto_selection.provider_id
                config = self.controller.config
                if not isinstance(config, dict):
                    raise TaskError("account_config_persistence_unavailable",
                                    "the plugin configuration cannot be edited here")
                save = getattr(self.controller, "save_plugin_config", None)
                if not callable(save):
                    raise TaskError("account_config_persistence_unavailable",
                                    "restart the plugin with Dashboard configuration support")
                candidate = deepcopy(dict(config))
                model_settings = candidate.setdefault("model", {})
                if type(model_settings) is not dict:
                    raise TaskError("account_model_provider_invalid",
                                    "the plugin model settings have an invalid shape")
                try:
                    requested = requested_fallback_ids(body, model_settings)
                except ValueError as error:
                    raise TaskError("account_model_provider_invalid", "check the ordered fallback models") from error
                if "fallback_provider_id" in body and provider_id and provider_id in requested:
                    raise TaskError("model_fallback_duplicate",
                                    "fallback model provider must differ from the primary provider")
                effective_primary = provider_id or effective_auto_id
                backups = tuple(item for item in requested if item != effective_primary)
                saved = configured_fallback_ids(model_settings)
                for item in backups:
                    if item not in saved and (item not in available or not supported_text_provider(
                            context.get_provider_by_id(item) if context is not None else None, expected_type)):
                        raise TaskError("host_provider_unavailable",
                                        "choose a loaded AstrBot text provider for the fallback model")
                model_settings["provider_id"] = provider_id
                profiles = model_settings.get("additional_providers")
                if provider_id and type(profiles) is list:
                    model_settings["additional_providers"] = [
                        profile for profile in profiles
                        if not isinstance(profile, dict) or profile.get("provider_id") != provider_id
                    ]
                write_fallback_ids(model_settings, backups)
                save(candidate)
                refresh = getattr(self.controller, "refresh_settings", None)
                if callable(refresh):
                    refresh()
                return backups

            saved_backups = await asyncio.to_thread(persist_provider_sync)
            prepared = False
            initialization_error = None
            restart_required = False
            if getattr(self.controller, "settings_error", None) is None:
                try:
                    initialized = await self.controller.initialize_profile()
                    failure = getattr(initialized, "failure", None)
                    if failure is None:
                        prepared = True
                    elif getattr(failure, "code", "") == "host_must_stop":
                        # Editing the bootstrap provider while the host is
                        # already serving is valid; apply it on the next reload.
                        prepared = True
                        restart_required = True
                    else:
                        initialization_error = getattr(failure, "code", "host_initialization_failed")
                except Exception as error:
                    initialization_error = getattr(error, "code", "host_initialization_failed")
            view, status = await asyncio.to_thread(lambda: (self._view(), self.controller.status()))
            return {"status": "ok", "data": {**view, "saved": True,
                "provider_id": provider_id, "fallback_provider_id": next(iter(saved_backups), ""),
                "fallback_provider_ids": list(saved_backups), "prepared": prepared,
                "restart_required": restart_required,
                "initialization_error": initialization_error,
                "status": status}}
        except TaskError as error:
            # ``_admin``/``_body`` are shared helpers and still raise the generic
            # account code; this endpoint owns a separate code so the page never
            # blames role mappings or session sources for a model problem.
            code = ("account_model_provider_invalid" if error.code == "account_config_invalid"
                    else error.code)
            return self._error(code, str(error))
        except HostControlError as error:
            return self._error(error.code, str(error))
        except (ValueError, TypeError, KeyError, UnicodeError):
            logger.exception("V2 shared model provider update could not be validated")
            return self._error("account_model_provider_invalid",
                               "the shared model provider could not be validated")
        except OSError:
            return self._error("account_config_save_failed", "the shared model provider could not be saved")
        except Exception as error:
            logger.exception("V2 shared model provider update failed")
            detail = " ".join(str(error).split())
            reason = f"{type(error).__name__}: {detail[:512]}" if detail else type(error).__name__
            return self._error("account_model_provider_failed", reason)

    async def save(self):
        try:
            self._admin()
            controller = self.controller
            body = await self._body()
            if set(body) - {"enabled", "accounts", "sessions", "personas", "groups"}:
                raise TaskError("account_config_invalid", "configuration has unknown fields")
            enabled = body.get("enabled", True)
            if type(enabled) is not bool:
                raise TaskError("account_config_invalid", "enabled must be a boolean")
            current = await asyncio.to_thread(self._view)
            sync_private_targets = "sessions" not in body
            accounts = body.get("accounts")
            sessions = body.get("sessions", current["sessions"])
            personas = body.get("personas")
            groups = body.get("groups", current["groups"])
            if accounts is None:
                accounts = []
            if personas is None:
                personas = current["personas"]
            if any(type(rows) is not list or any(type(row) is not dict for row in rows)
                   for rows in (accounts, sessions, personas, groups)):
                raise TaskError("account_config_invalid", "account bindings must be lists of objects")
            discovered = await self._discovered()
            known = {(row["platform_id"], row["account_id"], row["bot_id"]): row for row in discovered["accounts"]}

            def account_key(row):
                raw = str(row.get("account_key", ""))
                return tuple(raw.split("|")) if raw else tuple(str(row.get(key, "")).strip()
                    for key in ("platform_id", "account_id", "bot_id"))

            selected = {account_key(row) for row in accounts}
            if not selected and not body.get("accounts"):
                selected = set(known)
            if not selected or any(key not in known for key in selected):
                raise TaskError("account_config_invalid", "select currently connected Bot accounts")
            private, group_rows = [], []
            for rows, old, peer_field, kind, output in ((sessions, current["sessions"], "participant_id", "private", private),
                                                      (groups, current["groups"], "group_id", "group", group_rows)):
                existing = {(row["platform_id"], row["account_id"], row[peer_field]): row for row in old}
                for row in rows:
                    key = account_key(row)
                    peer = row.get(peer_field)
                    peer = "*" if peer == "*" else route_id(peer)
                    if kind == "group" and peer == "*":
                        if key not in selected:
                            previous = existing.get((key[0], key[1], peer))
                            if previous is not None and account_key(previous) == key:
                                continue
                            raise TaskError("account_config_invalid",
                                            "each window must select a configured Bot account")
                        previous = existing.get((key[0], key[1], peer))
                        output.append({
                            "target_id": (previous["target_id"] if previous else
                                          "group-" + digest((key[0], key[1], peer))[:20]),
                            "platform_id": key[0], "account_id": key[1],
                            "bot_id": key[2], peer_field: peer,
                        })
                        continue
                    route = (key[0], key[1], peer)
                    previous = existing.get(route)
                    if key not in selected:
                        # A removed account must not be retained by its old windows.
                        # Reject newly supplied references to unselected accounts.
                        if previous is not None and account_key(previous) == key:
                            continue
                        raise TaskError("account_config_invalid", "each window must select a configured Bot account")
                    if kind == "group" and previous is None and not any(
                            item.get("scope_kind") == "group" and item["platform_id"] == key[0]
                            and item.get("account_id") in ("", key[1]) and item.get("group_id") == peer
                            for item in discovered["targets"]):
                        issue = next((item for item in discovered.get("directory", {}).get("issues", [])
                                      if item.get("platform_id") in ("", key[0])), None)
                        if issue:
                            raise TaskError(issue["code"], issue["reason"])
                        raise TaskError("account_config_invalid", "select a group from the native session directory")
                    output.append({"target_id": previous["target_id"] if previous else kind + "-" + digest(route)[:20],
                                   "platform_id": key[0], "account_id": key[1], "bot_id": key[2], peer_field: peer})
            if sync_private_targets:
                # Keep existing private routes and stable IDs. Every selected
                # account also gets one wildcard admission template so a new
                # private window is picked up after its first message without
                # another manual save. Exact windows keep their own target and
                # still win over the template in MultiHostSettings.private_target.
                wildcard_accounts = {account_key(row) for row in private
                                     if str(row.get("participant_id")) == "*"}
                for key in sorted(selected - wildcard_accounts):
                    private.append({"target_id": "private-" + digest((key[0], key[1], "*"))[:20],
                                   "platform_id": key[0], "account_id": key[1],
                                   "bot_id": key[2], "participant_id": "*"})
            mapped = []
            available = {(row["bot_id"], row["persona_id"]) for row in discovered["personas"]}
            old_roles = {(row["bot_id"], row["persona_id"]): row["role_id"] for row in current["personas"]}
            selected_bots = {key[2] for key in selected}
            for row in personas:
                key = (str(row.get("bot_id", "")), str(row.get("persona_id", "")))
                if key[0] not in selected_bots:
                    if key in old_roles:
                        continue
                    raise TaskError("account_config_invalid", "each persona must select a configured Bot account")
                if key not in available:
                    raise TaskError("host_persona_unavailable", "select a currently loaded AstrBot persona")
                role_id = str(row.get("role_id", old_roles.get(key, ""))).strip()
                if not role_id or len(role_id) > 128:
                    raise TaskError("account_config_invalid", "each registered persona needs a role name")
                mapped.append({"bot_id": key[0], "persona_id": key[1],
                               "role_id": role_id})

            def prepare_save_candidate():
                candidate = deepcopy(dict(controller.config))
                section = candidate.setdefault("multi_host", {})
                section.update(enabled=enabled, accounts=[{"platform_id": key[0], "account_id": key[1], "bot_id": key[2]}
                                                          for key in sorted(selected)],
                               targets=private, personas=mapped, group_targets=group_rows)
                raw_links = section.get("window_links")
                if isinstance(raw_links, list):
                    kept_private_ids = {row["target_id"] for row in private}
                    cleaned_links = []
                    for link in raw_links:
                        if not isinstance(link, dict):
                            continue
                        primary_id = link.get("primary_target_id")
                        aliases = [aid for aid in (link.get("alias_target_ids") or []) if aid in kept_private_ids]
                        if primary_id in kept_private_ids and aliases:
                            cleaned_links.append({**link, "alias_target_ids": aliases})
                    section["window_links"] = cleaned_links
                repaired = repair_host_policy_sections(candidate)
                if repaired:
                    logger.warning("[CompanionV2] 保存角色映射时自动修复旧策略字段：%s", repaired)
                MultiHostSettings.parse(candidate)
                return candidate, repaired

            candidate, repaired = await asyncio.to_thread(prepare_save_candidate)
            result = await controller.apply_bindings(candidate)
            if repaired:
                result["repaired_settings"] = repaired
            try:
                discovered = await self._discovered()
            except (TaskError, HostControlError):
                # The configuration is already persisted. A subsequent native
                # directory read must not turn that save into a failure receipt.
                result = {**result, "directory_refresh_pending": True}
            view = await asyncio.to_thread(self._view)
            return {"status": "ok", "data": {**result, "configuration": {**view, "discovered": discovered}}}
        except (TaskError, HostControlError) as error:
            return self._error(error.code, str(error))
        except (ValueError, TypeError, KeyError):
            return self._error("account_config_invalid", "the selected account bindings could not be validated")
        except OSError:
            return self._error("account_config_save_failed", "the account bindings could not be saved")
