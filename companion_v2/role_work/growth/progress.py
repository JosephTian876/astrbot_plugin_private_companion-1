"""Reviewable growth progress derived from original completed role receipts."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import json

from companion_v2.conversation.foreground import BackgroundPromptTrigger, PromptMaterial, PromptRequest, SealedForegroundContext
from companion_v2.execution.models import (Lane, ProviderBinding, SideEffect, TaskDefinition, TaskError,
    TaskRegistration, TaskResult, TaskSpec, digest, encode, require, stamp)
from companion_v2.execution.runner import ExactTaskRunner
from companion_v2.execution.service import outcome
from companion_v2.foundation.refs import OperationRef, ScopeKind, SourceRef, VersionRef
from companion_v2.memory.activity_receipts import RoleReceiptReader, TABLES
from companion_v2.model_gateway.models import ModelTaskProfile
from companion_v2.storage.models import OperationState
from companion_v2.storage.repositories import OperationRepository

from .configuration import skill_settings, skills_enabled
from .models import GrowthKind, GrowthState


KIND = "role.growth.progress"
OWNER = "role.growth.progress"
CURSOR_PREFIX = "role.growth.progress.cursor.v1:"
ATTEMPT_PREFIX = "role.growth.progress.attempt.v1:"
BATCH_LIMIT = 10
MAX_BATCH_RETRY_ITEMS = 20
GROWTH_BUDGET_SECONDS = 180
GROWTH_MARGIN_SECONDS = 30
GROWTH_PROVIDER_TIMEOUT_SECONDS = GROWTH_BUDGET_SECONDS - GROWTH_MARGIN_SECONDS
TERMINAL_UNAVAILABLE = frozenset({"source_revoked", "source_expired",
    "source_dependency_unavailable", "source_dependency_expired",
    "journal_unavailable", "journal_dependency_changed", "memory_evidence_forgotten"})
PROMPT = (
    "根据执行端已完成的活动或日记保存回执，判断当前已确认的成长目标是否有值得审阅的进展。只能依据提供的回执和目标，不把计划、时间经过、用户自述、日记或梦境正文当成实际完成事实；日记回执只证明保存过主观文字，不据此声称其中事件真实发生。不编造经验值、能力等级或现实世界的成绩，用贴合角色口吻的简洁、审慎定性笔触写清进展说明（如某处细节摸索出的手感、比之前顺手的地方或仍待琢磨的生疏处），避免写成生硬的行政验收报告并保留不确定性。只输出 JSON 对象，精确包含 growth_id 和 progress_note 两个字段：若无目标匹配回执则均用 null，有匹配时用原目标 ID 和非空进展说明。"
)
BATCH_PROMPT = (
    "根据执行端近期已完成的若干活动或日记保存回执（completed_receipts），逐条判断当前已确认的成长目标（active_growth_targets）是否有值得审阅的进展。"
    "只能依据提供的回执和目标，不把计划、时间经过、用户自述、日记或梦境正文当成实际完成事实；日记回执只证明保存过主观文字，不据此声称其中事件真实发生。"
    "不编造经验值、能力等级或现实世界的成绩，用贴合角色口吻的简洁、审慎定性笔触写清进展说明（如某处细节摸索出的手感、比之前顺手的地方或仍待琢磨的生疏处），避免写成生硬的行政验收报告并保留不确定性。"
    "只输出 JSON 对象，精确包含 matches 字段（数组）：每项精确包含 operation_id、growth_id、progress_note 三个字段，"
    "其中 operation_id 必须来自 completed_receipts 且每条回执最多出现一次，growth_id 必须取自该回执的 eligible_growth_ids（且位于 active_growth_targets 中），progress_note 为非空进展说明；"
    '没有任何回执匹配目标时返回 {"matches":[]}。'
)


def growth_progress_profile(provider, *, max_output_tokens=768,
                            timeout_seconds=GROWTH_PROVIDER_TIMEOUT_SECONDS,
                            reasoning_policy="off"):
    return ModelTaskProfile(KIND, Lane.BACKGROUND, provider,
        "依据已完成回执，为已确认目标提出待审阅的成长进展。",
        max_output_tokens=max_output_tokens, timeout_seconds=timeout_seconds,
        reasoning_policy=reasoning_policy)


def receipt_fingerprint(experience):
    return digest([experience.title, experience.statements, experience.entities,
                   experience.occurred_at, experience.sources])


def _parse_json_object(raw):
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("duplicate JSON field")
            value[key] = item
        return value

    try:
        value = json.loads(raw, object_pairs_hook=unique)
    except (TypeError, ValueError, RecursionError) as error:
        raise TaskError("growth_progress_output_invalid", "growth progress needs one JSON object") from error
    if type(value) is not dict:
        raise TaskError("growth_progress_output_invalid", "growth progress needs one JSON object")
    return value


def _validated_target(value, references):
    target, note = value["growth_id"], value["progress_note"]
    if type(target) is not str or target not in references:
        raise TaskError("growth_progress_unknown_target", "select an original active target")
    if type(note) is not str or not note.strip() or len(note) > 8192:
        raise TaskError("growth_progress_note_invalid", "a bounded progress note is required")
    return target, note.strip()


def parse_progress(raw, references):
    value = _parse_json_object(raw)
    if set(value) != {"growth_id", "progress_note"}:
        raise TaskError("growth_progress_fields_invalid", "growth progress fields changed")
    if value == {"growth_id": None, "progress_note": None}:
        return None
    return _validated_target(value, references)


def parse_batch_progress(raw, *, receipt_operations, target_references, valid_targets_by_operation=None):
    value = _parse_json_object(raw)
    allowed_ops = set(receipt_operations)
    if set(value) == {"matches"}:
        items = value["matches"]
        if type(items) is not list or len(items) > len(allowed_ops):
            raise TaskError("growth_progress_output_invalid", "growth progress matches must be a bounded list")
        matched = {}
        for item in items:
            if type(item) is not dict or set(item) != {"operation_id", "growth_id", "progress_note"}:
                raise TaskError("growth_progress_fields_invalid", "growth progress match fields changed")
            operation_id = item["operation_id"]
            if type(operation_id) is not str or operation_id not in allowed_ops:
                raise TaskError("growth_progress_unknown_receipt", "receipt was not supplied")
            if operation_id in matched:
                raise TaskError("growth_progress_duplicate_receipt", "receipt has a previous match")
            allowed_targets = (valid_targets_by_operation.get(operation_id, ())
                               if valid_targets_by_operation is not None else target_references)
            matched[operation_id] = _validated_target(item, allowed_targets)
        return matched
    if len(allowed_ops) == 1 and set(value) == {"growth_id", "progress_note"}:
        only_op = next(iter(allowed_ops))
        allowed_targets = (valid_targets_by_operation.get(only_op, ())
                           if valid_targets_by_operation is not None else target_references)
        selected = parse_progress(raw, allowed_targets)
        return {only_op: selected} if selected is not None else {}
    raise TaskError("growth_progress_fields_invalid", "growth progress batch fields changed")


class GrowthProgressService:
    page_size = 16
    batch_limit = BATCH_LIMIT

    def __init__(self, runtime):
        self.runtime = runtime
        self.operations = OperationRepository(runtime)
        self.pending, self.committed, self.workers, self.results = {}, set(), {}, {}
        self.next_checks = {}
        self.cursor = 0
        self.closed = False
        self.registrations = (TaskRegistration(TaskDefinition(KIND, OWNER, "role.growth.read", Lane.BACKGROUND,
            side_effect=SideEffect.LOCAL, binding=ProviderBinding(OWNER, "local", "1", "progress-1"),
            timeout_seconds=GROWTH_BUDGET_SECONDS, max_attempts=1, concurrency=1), self.validate),)

    def attach(self, app):
        self.app, self.tasks, self.gateway = app, app.tasks, app.gateway
        self.ledger = app.role_growth
        self.growth = app.role_growth_context.reader
        self.receipts = RoleReceiptReader(app.life_context)
        self.runner = ExactTaskRunner(self.tasks, frozenset({KIND}), self.generate,
                                      waiting=app.background_waiting)

    @staticmethod
    def identifier(context, operation_id):
        return "growth-progress:" + digest([context.scope, context.role_binding.role, operation_id])

    @staticmethod
    def batch_identifier(context, operation_ids):
        return "growth-progress-batch:" + digest([context.scope, context.role_binding.role, tuple(operation_ids)])

    @staticmethod
    def retry_identifier(context, task_id):
        return "growth-progress-retry:" + digest([context.key, task_id])

    @staticmethod
    def _attempt_key(task_id):
        return ATTEMPT_PREFIX + task_id

    def _record_attempt(self, connection, *, task_id, context, job):
        items = job["items"] if job.get("batch") else (job,)
        metadata = {
            "schema": "growth.progress.attempt.v1",
            "task_id": task_id,
            "context_key": context.key,
            "owner_key": digest(self.growth.owner(context)),
            "scope_key": digest(context.scope),
            "batch": bool(job.get("batch")),
            "items": [
                {
                    "stream": item["stream"],
                    "operation_id": item["operation_id"],
                    "receipt_hash": item["receipt_hash"],
                    "at": stamp(item["at"]),
                }
                for item in items
            ],
            "target_revisions": [
                {"growth_id": target["growth_id"], "revision": target["revision"]}
                for target in job["targets"]
            ],
            "request_ref": digest(job),
            "retry_of": job.get("retry_of"),
            "created_at": stamp(job["at"]),
        }
        connection.execute(
            """INSERT INTO runtime_metadata(key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
            (self._attempt_key(task_id), encode(metadata)),
        )

    def read_attempt_metadata(self, context, task_id):
        if type(task_id) is not str or not task_id.strip() or len(task_id) > 512:
            return None
        row = self.runtime.read_one(
            "SELECT value FROM runtime_metadata WHERE key = ?",
            (self._attempt_key(task_id),),
        )
        if row is None:
            return None
        try:
            doc = json.loads(row["value"])
        except (TypeError, ValueError):
            return None
        if (type(doc) is not dict or doc.get("schema") != "growth.progress.attempt.v1"
                or doc.get("task_id") != task_id
                or doc.get("context_key") != context.key
                or doc.get("owner_key") != digest(self.growth.owner(context))
                or doc.get("scope_key") != digest(context.scope)):
            return None
        return doc

    def inspect_failure(self, context, task_id):
        """Return prose-free status and retry eligibility for one failed/unresolved progress attempt."""
        attempt = self.read_attempt_metadata(context, task_id)
        if attempt is None:
            return None
        task_row = self.runtime.read_one(
            "SELECT task_id, state, updated_at, record_json FROM execution_tasks WHERE task_id = ? AND origin_key = ?",
            (task_id, context.key),
        )
        if task_row is None:
            return None
        try:
            task = require(self.tasks.read(context, task_id))
        except TaskError:
            return None
        if task.spec.kind != KIND:
            return None
        op_outcome = self.operations.get(task_id)
        op_accepted = (
            op_outcome.is_success
            and op_outcome.unwrap().operation.owner == OWNER
            and op_outcome.unwrap().operation.scope == context.scope
            and op_outcome.unwrap().state is OperationState.ACCEPTED
        )
        unresolved_call = self.runtime.read_one(
            """SELECT 1 FROM model_calls WHERE task_id = ?
               AND state IN ('reserved','dispatched','unknown') LIMIT 1""",
            (task_id,),
        ) is not None
        slot_held = self.runtime.read_one(
            "SELECT 1 FROM execution_attempts WHERE task_id = ? AND slot_held = 1 LIMIT 1",
            (task_id,),
        ) is not None
        retry_id = self.retry_identifier(context, task_id)
        already_retried = self.operations.get(retry_id).is_success
        owner_key = digest(self.growth.owner(context))
        scope_key = digest(context.scope)
        items = attempt.get("items") or ()
        reviewed_already = False
        for item in items:
            if self.runtime.read_one(
                """SELECT 1 FROM role_growth_progress_reviews
                   WHERE owner_key = ? AND scope_key = ? AND receipt_operation_id = ? LIMIT 1""",
                (owner_key, scope_key, item["operation_id"]),
            ) is not None:
                reviewed_already = True
                break
        batch_items_accepted = True
        if attempt.get("batch"):
            for item in items:
                item_op = self.operations.get(self.identifier(context, item["operation_id"]))
                if not item_op.is_success or item_op.unwrap().state is not OperationState.ACCEPTED:
                    batch_items_accepted = False
                    break
        blocked_reason = None
        if attempt.get("retry_of"):
            blocked_reason = "already_retry_attempt"
        elif already_retried:
            blocked_reason = "already_retried"
        elif unresolved_call or slot_held or task.state == "uncertain" or task.effect != "none":
            blocked_reason = "unresolved_model_attempt"
        elif task.state != "failed" or task.operation_id is not None:
            blocked_reason = "not_settled_failure"
        elif reviewed_already:
            blocked_reason = "review_already_recorded"
        elif not op_accepted or not batch_items_accepted:
            blocked_reason = "operation_not_pending"
        return {
            "task_id": task_id,
            "state": task.state,
            "effect": task.effect,
            "reason": task.reason,
            "batch": bool(attempt.get("batch")),
            "item_count": len(items),
            "streams": sorted({str(item.get("stream") or "") for item in items if item.get("stream")}),
            "target_count": len(attempt.get("target_revisions") or ()),
            "request_ref": task.spec.request_ref,
            "created_at": attempt.get("created_at"),
            "updated_at": task_row["updated_at"],
            "retry_task_id": retry_id if already_retried else None,
            "retryable": blocked_reason is None,
            "blocked_reason": blocked_reason,
        }

    def _bound(self, context, instruction):
        bound = self.app.state_maintenance.bindings.get(context.key)
        if bound is None or bound[:2] != (context, instruction):
            raise TaskError("growth_progress_binding_changed", "the original private role is no longer bound")
        return bound[2]

    async def guard(self, context, instruction):
        check = self._bound(context, instruction)
        if check is not None:
            await check(context.scope, context.role_binding, instruction)

    def prepare(self, context, instruction, stream, operation_id):
        self.app.require_running()
        at = self.tasks.now()
        self._bound(context, instruction)
        self.growth._authorize(context, at)
        experience = self.receipts.read(context, stream, operation_id, at)
        if experience is None:
            return None
        for source in experience.sources:
            if not isinstance(source, SourceRef) or source.scope != context.scope:
                raise TaskError("growth_progress_source_scope", "receipt evidence belongs to another private scope")
            require(self.growth.sources.validate_reference_for_audience(
                source, recipient=context.actor.subject, observed_at=at))
        candidates = self.growth.candidates(context, at)
        targets = []
        use_skills = skills_enabled(self.runtime, context)
        for item in candidates.items:
            record = self.ledger.record(item.reference["growth_id"], owner=self.growth.owner(context))
            if record.kind is GrowthKind.SKILL and not use_skills:
                continue
            if record.state is GrowthState.ACTIVE and record.created_at <= experience.occurred_at:
                targets.append({"growth_id": record.growth_id, "revision": record.revision,
                    "kind": record.kind.value, "title": record.title,
                    "description": record.description, "progress_note": record.progress_note})
        if not targets:
            return None
        return {"context": context, "instruction": instruction, "stream": stream,
            "operation_id": operation_id, "at": at, "receipt_hash": receipt_fingerprint(experience),
            "receipt": {"title": experience.title, "statements": experience.statements,
                "occurred_at": stamp(experience.occurred_at), "sources": experience.sources},
            "targets": tuple(targets)}

    def _validate_receipt_job(self, context, job, at, *, committed):
        experience = self.receipts.read(context, job["stream"], job["operation_id"], at)
        if experience is None or receipt_fingerprint(experience) != job["receipt_hash"]:
            raise TaskError("growth_progress_receipt_changed", "completed receipt changed or was withdrawn")
        for source in experience.sources:
            if not isinstance(source, SourceRef) or source.scope != context.scope:
                raise TaskError("growth_progress_source_scope", "receipt evidence belongs to another private scope")
            require(self.growth.sources.validate_reference_for_audience(
                source, recipient=context.actor.subject, observed_at=at))
        if not committed:
            references = tuple({"growth_id": item["growth_id"], "revision": item["revision"]}
                               for item in job["targets"])
            self.growth.read(references, context, at)
            for item in job["targets"]:
                record = self.ledger.record(item["growth_id"], owner=self.growth.owner(context))
                if record.state is not GrowthState.ACTIVE or record.created_at > experience.occurred_at:
                    raise TaskError("growth_progress_target_changed", "confirmed growth target changed")

    @outcome
    def validate(self, spec, at):
        self.app.require_running()
        job = self.pending.get(spec.task_id)
        if job is None or job["context"] != spec.context or digest(job) != spec.request_ref:
            raise TaskError("growth_progress_job_unavailable", "original progress inputs are unavailable")
        self._bound(spec.context, job["instruction"])
        self.growth._authorize(spec.context, at)
        committed = spec.task_id in self.committed
        if job.get("batch"):
            for item in job["items"]:
                self._validate_receipt_job(spec.context, item, at, committed=committed)
        else:
            self._validate_receipt_job(spec.context, job, at, committed=committed)
        return True

    async def run(self, context, instruction, stream, operation_id):
        if self.closed:
            raise TaskError("growth_progress_closed", "progress worker is stopped")
        if KIND not in self.gateway.router.profiles:
            raise TaskError("model_task_unregistered", "growth progress needs its background profile")
        await self.guard(context, instruction)
        identifier = self.identifier(context, operation_id)
        if self.operations.get(identifier).is_success:
            return {"state": "already_attempted", "task_id": identifier}
        job = self.prepare(context, instruction, stream, operation_id)
        if job is None:
            return {"state": "no_active_target", "task_id": identifier}
        return await self._submit(context, job, identifier)

    async def retry(self, context, instruction, stream, operation_id, *, retry_of):
        """A deliberate retry of a known failed single review, never called by the scanner."""
        if self.closed:
            raise TaskError("growth_progress_closed", "progress worker is stopped")
        if KIND not in self.gateway.router.profiles:
            raise TaskError("model_task_unregistered", "growth progress needs its background profile")
        await self.guard(context, instruction)
        identifier = self.identifier(context, operation_id)
        if retry_of != identifier:
            raise TaskError("growth_progress_receipt_changed", "select the original failed review")
        retry_id = self.retry_identifier(context, identifier)
        if self.operations.get(retry_id).is_success:
            return {"state": "already_attempted", "task_id": retry_id}
        job = self.prepare(context, instruction, stream, operation_id)
        if job is None:
            raise TaskError("growth_progress_target_changed", "the original target is no longer available")
        job["retry_of"] = retry_of
        return await self._submit(context, job, retry_id)

    async def retry_failed(self, context, instruction, *, retry_of):
        """Explicitly retry one settled failed single or batch review, preserving original fingerprints."""
        from datetime import datetime

        if self.closed:
            raise TaskError("growth_progress_closed", "progress worker is stopped")
        if KIND not in self.gateway.router.profiles:
            raise TaskError("model_task_unregistered", "growth progress needs its background profile")
        await self.guard(context, instruction)
        attempt = self.read_attempt_metadata(context, retry_of)
        if attempt is None:
            raise TaskError("growth_progress_retry_unavailable", "the prior failed attempt cannot be reconstructed")
        if attempt.get("retry_of"):
            raise TaskError("growth_progress_retry_unavailable", "retry attempts cannot be chained automatically")
        retry_id = self.retry_identifier(context, retry_of)
        if self.operations.get(retry_id).is_success:
            return {"state": "already_attempted", "task_id": retry_id}
        items = attempt.get("items") or ()
        if not items:
            raise TaskError("growth_progress_retry_unavailable", "the prior attempt has no valid receipts")
        if not attempt.get("batch"):
            only = items[0]
            return await self.retry(context, instruction, only["stream"], only["operation_id"], retry_of=retry_of)

        prepared_items = []
        item_ids = []
        original_item_timestamps = []
        for entry in items:
            stream, op_id, expected_hash = entry["stream"], entry["operation_id"], entry["receipt_hash"]
            item_job = self.prepare(context, instruction, stream, op_id)
            if item_job is None:
                raise TaskError("growth_progress_target_changed", "the original target is no longer available")
            if item_job["receipt_hash"] != expected_hash:
                raise TaskError("growth_progress_receipt_changed", "completed receipt changed or was withdrawn")
            prepared_items.append(item_job)
            item_ids.append(self.identifier(context, op_id))
            original_item_timestamps.append(datetime.fromisoformat(entry["at"]))
        batch_at = max(item["at"] for item in prepared_items)
        merged_targets = {}
        for item in prepared_items:
            for target in item["targets"]:
                merged_targets.setdefault(target["growth_id"], target)
        batch_job = {
            "batch": True,
            "context": context,
            "instruction": instruction,
            "at": batch_at,
            "items": tuple(prepared_items),
            "item_ids": tuple(item_ids),
            "targets": tuple(merged_targets.values()),
            "retry_of": retry_of,
        }
        with self.runtime.transaction() as connection:
            self._check_failed_batch_review(context, batch_job, original_item_timestamps=original_item_timestamps)
            reservation = require(self.operations.reserve(
                OperationRef(retry_id, OWNER, context.scope, VersionRef(retry_id, 1), retry_id),
                parameter_hash=digest([context.key, [(i["stream"], i["operation_id"]) for i in prepared_items], retry_of]),
                observed_at=batch_at,
            ))
            if reservation.replayed:
                return {"state": "already_attempted", "task_id": retry_id}
            self._record_attempt(connection, task_id=retry_id, context=context, job=batch_job)
            self.pending[retry_id] = batch_job
            try:
                require(self.tasks.submit(TaskSpec(
                    retry_id, context, KIND, digest(batch_job), retry_id,
                    batch_at, batch_at + timedelta(seconds=GROWTH_BUDGET_SECONDS),
                )))
            except BaseException:
                self.pending.pop(retry_id, None)
                raise
        try:
            result = require(await self.runner.run(context, retry_id))
            report = {
                "state": result.task.state,
                "task_id": retry_id,
                "code": result.failure_code or result.task.reason,
                "batch_size": len(prepared_items),
            }
            self.results[context.key] = report
            return report
        finally:
            self.pending.pop(retry_id, None)
            self.committed.discard(retry_id)

    def _check_failed_batch_review(self, context, batch_job, *, original_item_timestamps):
        identifier = batch_job["retry_of"]
        original = require(self.operations.get(identifier))
        task = require(self.tasks.read(context, identifier))
        if (original.operation.owner != OWNER or original.operation.scope != context.scope
                or original.state is not OperationState.ACCEPTED or task.spec.kind != KIND
                or task.state != "failed" or task.effect != "none" or task.operation_id is not None
                or self.runtime.read_one(
                    """SELECT 1 FROM model_calls WHERE task_id = ?
                       AND state IN ('reserved','dispatched','unknown') LIMIT 1""",
                    (identifier,),
                )
                or self.runtime.read_one(
                    "SELECT 1 FROM execution_attempts WHERE task_id = ? AND slot_held = 1 LIMIT 1",
                    (identifier,),
                )):
            raise TaskError("growth_progress_retry_unavailable", "the prior batch attempt is not a settled failure")
        owner_key = digest(self.growth.owner(context))
        scope_key = digest(context.scope)
        for item_id, item in zip(batch_job["item_ids"], batch_job["items"]):
            item_op = require(self.operations.get(item_id))
            if (item_op.operation.owner != OWNER or item_op.operation.scope != context.scope
                    or item_op.state is not OperationState.ACCEPTED):
                raise TaskError("growth_progress_retry_unavailable", "a receipt in this batch is no longer pending")
            if self.runtime.read_one(
                """SELECT 1 FROM role_growth_progress_reviews
                   WHERE owner_key = ? AND scope_key = ? AND receipt_operation_id = ? LIMIT 1""",
                (owner_key, scope_key, item["operation_id"]),
            ):
                raise TaskError("growth_progress_retry_unavailable", "a receipt in this batch was already reviewed")
        reconstructed_items = tuple(
            dict(item, at=orig_at)
            for item, orig_at in zip(batch_job["items"], original_item_timestamps)
        )
        basis = dict(batch_job, at=task.spec.not_before, items=reconstructed_items)
        del basis["retry_of"]
        if task.spec.request_ref != digest(basis):
            raise TaskError("growth_progress_receipt_changed", "the original batch inputs have changed")

    def _check_failed_review(self, context, job):
        identifier = job["retry_of"]
        original = require(self.operations.get(identifier))
        task = require(self.tasks.read(context, identifier))
        if (original.operation.owner != OWNER or original.operation.scope != context.scope
                or original.state is not OperationState.ACCEPTED or task.spec.kind != KIND
                or task.state != "failed" or task.effect != "none" or task.operation_id is not None
                or self.runtime.read_one("""SELECT 1 FROM model_calls WHERE task_id = ?
                    AND state IN ('reserved','dispatched','unknown') LIMIT 1""", (identifier,))
                or self.runtime.read_one(
                    "SELECT 1 FROM execution_attempts WHERE task_id = ? AND slot_held = 1 LIMIT 1",
                    (identifier,),
                )
                or self.runtime.read_one("""SELECT 1 FROM role_growth_progress_reviews
                    WHERE owner_key = ? AND scope_key = ? AND receipt_operation_id = ?""",
                    (digest(self.growth.owner(context)), digest(context.scope), job["operation_id"]))):
            raise TaskError("growth_progress_retry_unavailable", "the prior attempt is not a settled failure")
        # Reconstruct the exact original request, including target revisions and evidence.
        basis = dict(job, at=task.spec.not_before)
        del basis["retry_of"]
        if task.spec.request_ref != digest(basis):
            raise TaskError("growth_progress_receipt_changed", "the original inputs have changed")

    async def _submit(self, context, job, identifier):
        with self.runtime.transaction() as connection:
            if "retry_of" in job:
                self._check_failed_review(context, job)
            reservation = require(self.operations.reserve(OperationRef(identifier, OWNER, context.scope,
                VersionRef(identifier, 1), identifier),
                parameter_hash=digest([context.key, job["stream"], job["operation_id"]]), observed_at=job["at"]))
            if reservation.replayed:
                return {"state": "already_attempted", "task_id": identifier}
            self._record_attempt(connection, task_id=identifier, context=context, job=job)
            self.pending[identifier] = job
            try:
                require(self.tasks.submit(TaskSpec(identifier, context, KIND, digest(job), identifier,
                    job["at"], job["at"] + timedelta(seconds=GROWTH_BUDGET_SECONDS))))
            except BaseException:
                self.pending.pop(identifier, None)
                raise
        try:
            result = require(await self.runner.run(context, identifier))
            report = {"state": result.task.state, "task_id": identifier, "code": result.failure_code or result.task.reason}
            self.results[context.key] = report
            return report
        finally:
            self.pending.pop(identifier, None)
            self.committed.discard(identifier)

    async def run_batch(self, context, instruction, receipts):
        """Review up to ``batch_limit`` unreviewed receipts in one model call while preserving per-operation idempotency."""
        if self.closed:
            raise TaskError("growth_progress_closed", "progress worker is stopped")
        if KIND not in self.gateway.router.profiles:
            raise TaskError("model_task_unregistered", "growth progress needs its background profile")
        await self.guard(context, instruction)
        prepared = []
        seen_ops = set()
        had_already_attempted = False
        for stream, operation_id in receipts:
            if operation_id in seen_ops:
                continue
            seen_ops.add(operation_id)
            item_id = self.identifier(context, operation_id)
            if self.operations.get(item_id).is_success:
                had_already_attempted = True
                continue
            job = self.prepare(context, instruction, stream, operation_id)
            if job is not None:
                prepared.append(job)
                if len(prepared) >= self.batch_limit:
                    break
        if not prepared:
            return {"state": "already_attempted" if had_already_attempted else "no_active_target", "task_id": None}
        if len(prepared) == 1:
            only = prepared[0]
            return await self.run(context, instruction, only["stream"], only["operation_id"])
        batch_id = None
        batch_job = None
        with self.runtime.transaction() as connection:
            active_items = []
            active_item_ids = []
            for item in prepared:
                item_id = self.identifier(context, item["operation_id"])
                reservation = require(self.operations.reserve(
                    OperationRef(item_id, OWNER, context.scope, VersionRef(item_id, 1), item_id),
                    parameter_hash=digest([context.key, item["stream"], item["operation_id"]]),
                    observed_at=item["at"],
                ))
                if reservation.replayed:
                    continue
                active_items.append(item)
                active_item_ids.append(item_id)
            if not active_items:
                return {"state": "already_attempted", "task_id": None}
            if len(active_items) == 1:
                only = active_items[0]
                batch_id = active_item_ids[0]
                batch_job = only
            else:
                batch_id = self.batch_identifier(context, [item["operation_id"] for item in active_items])
                batch_at = max(item["at"] for item in active_items)
                reservation = require(self.operations.reserve(
                    OperationRef(batch_id, OWNER, context.scope, VersionRef(batch_id, 1), batch_id),
                    parameter_hash=digest([context.key, [(item["stream"], item["operation_id"]) for item in active_items]]),
                    observed_at=batch_at,
                ))
                if reservation.replayed:
                    return {"state": "already_attempted", "task_id": batch_id}
                merged_targets = {}
                for item in active_items:
                    for target in item["targets"]:
                        merged_targets.setdefault(target["growth_id"], target)
                batch_job = {
                    "batch": True,
                    "context": context,
                    "instruction": instruction,
                    "at": batch_at,
                    "items": tuple(active_items),
                    "item_ids": tuple(active_item_ids),
                    "targets": tuple(merged_targets.values()),
                }
            self._record_attempt(connection, task_id=batch_id, context=context, job=batch_job)
            self.pending[batch_id] = batch_job
            try:
                require(self.tasks.submit(TaskSpec(batch_id, context, KIND, digest(batch_job), batch_id,
                    batch_job["at"], batch_job["at"] + timedelta(seconds=GROWTH_BUDGET_SECONDS))))
            except BaseException:
                self.pending.pop(batch_id, None)
                raise
        try:
            result = require(await self.runner.run(context, batch_id))
            report = {
                "state": result.task.state,
                "task_id": batch_id,
                "code": result.failure_code or result.task.reason,
                "batch_size": len(batch_job["items"]) if batch_job.get("batch") else 1,
            }
            self.results[context.key] = report
            return report
        finally:
            self.pending.pop(batch_id, None)
            self.committed.discard(batch_id)

    async def generate(self, run):
        job = self.pending[run.task.task_id]
        context = job["context"]
        await self.guard(context, job["instruction"])
        run.validate()
        batch_mode = bool(job.get("batch"))
        if batch_mode:
            material = {
                "completed_receipts": [
                    {
                        "operation_id": item["operation_id"],
                        "stream": item["stream"],
                        "eligible_growth_ids": [target["growth_id"] for target in item["targets"]],
                        **item["receipt"],
                    }
                    for item in job["items"]
                ],
                "active_growth_targets": job["targets"],
            }
            prompt = BATCH_PROMPT
            trigger_ref = run.task.task_id
        else:
            material = {"completed_receipt": job["receipt"], "active_growth_targets": job["targets"]}
            prompt = PROMPT
            trigger_ref = job["operation_id"]
        skills, _ = skill_settings(self.runtime, context)
        if skills:
            prompt += ("\n角色自定义技能域：" + "、".join(skills)
                       + "。进展说明优先结合匹配的技能域表述；未匹配时保持原判。")
        request = PromptRequest(BackgroundPromptTrigger(trigger_ref, context.actor.principal,
            context.scope, job["at"]), job["instruction"], SealedForegroundContext(
                (PromptMaterial(OWNER, "completed_receipt_and_growth", encode(material)),), (), ()),
            prompt, context.role_binding, output_format="role_growth_progress")
        completion = await self.gateway.generate(run, request)
        try:
            if completion.draft is None:
                raise TaskError("growth_progress_output_invalid", "growth progress needs a complete response")
            if batch_mode:
                valid_by_op = {
                    item["operation_id"]: {target["growth_id"] for target in item["targets"]}
                    for item in job["items"]
                }
                matches = parse_batch_progress(
                    completion.draft.text,
                    receipt_operations=tuple(item["operation_id"] for item in job["items"]),
                    target_references={target["growth_id"] for target in job["targets"]},
                    valid_targets_by_operation=valid_by_op,
                )
            else:
                selected = parse_progress(completion.draft.text,
                    {item["growth_id"] for item in job["targets"]})
                matches = {job["operation_id"]: selected} if selected is not None else {}
            await self.guard(context, job["instruction"])
            with self.runtime.transaction() as connection:
                run.validate()
                run.begin_effect()
                owner = self.growth.owner(context)
                now = self.tasks.now()
                recorded_reviews = []
                items_to_save = job["items"] if batch_mode else (job,)
                for item in items_to_save:
                    matched = matches.get(item["operation_id"])
                    review_id = "growth-review:" + digest([owner, context.scope, item["operation_id"]])
                    source_json = encode({"stream": item["stream"], "operation_id": item["operation_id"],
                        "receipt_hash": item["receipt_hash"]})
                    reference = next((target for target in item["targets"] if matched and
                        target["growth_id"] == matched[0]), None)
                    connection.execute("""INSERT INTO role_growth_progress_reviews VALUES
                        (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL)""",
                        (review_id, digest(owner), digest(context.scope), item["operation_id"],
                         reference["growth_id"] if reference else None,
                         reference["revision"] if reference else None, source_json,
                         matched[1] if matched else "", "pending" if matched else "skipped", stamp(now)))
                    recorded_reviews.append(review_id)
                if batch_mode:
                    for item_id in job["item_ids"]:
                        require(self.operations.transition(item_id, expected_state=OperationState.ACCEPTED,
                            next_state=OperationState.COMPLETED, observed_at=now))
                if "retry_of" in job:
                    require(self.operations.transition(job["retry_of"], expected_state=OperationState.ACCEPTED,
                        next_state=OperationState.COMPLETED, observed_at=now))
                require(self.operations.transition(run.task.task_id, expected_state=OperationState.ACCEPTED,
                    next_state=OperationState.COMPLETED, observed_at=now))
                self.committed.add(run.task.task_id)
                run.record_operation(run.task.task_id)
            self.app.notify()
            result_ref = recorded_reviews[0] if len(recorded_reviews) == 1 else digest(recorded_reviews)
            return TaskResult("succeeded", effect="committed", result_ref=result_ref,
                receipt_ref=run.task.task_id, operation_id=run.task.task_id)
        except BaseException:
            if run.task.task_id not in self.committed:
                self.gateway.ledger.discard(completion.call_id)
            raise

    def _next_receipts(self, context, *, limit=None):
        max_items = self.batch_limit if limit is None else max(1, int(limit))
        key = CURSOR_PREFIX + digest([self.growth.owner(context), context.scope])
        with self.runtime.read_snapshot() as connection:
            row = connection.execute("SELECT value FROM runtime_metadata WHERE key = ?", (key,)).fetchone()
            initial_cursor = json.loads(row["value"]) if row else {stream: 0 for stream in TABLES}
            if type(initial_cursor) is not dict or set(initial_cursor) != set(TABLES) or any(
                    type(value) is not int or value < 0 for value in initial_cursor.values()):
                raise TaskError("growth_progress_cursor_invalid", "progress receipt cursor is invalid")
            cursor = dict(initial_cursor)
            selected = []
            owner_key = digest(self.growth.owner(context))
            row_limit = max(self.page_size, max_items)
            for stream, table in TABLES.items():
                if len(selected) >= max_items:
                    break
                rows = connection.execute(f"SELECT rowid AS scan_id, operation_id, owner_key FROM {table} "
                    "WHERE rowid > ? ORDER BY rowid LIMIT ?", (cursor[stream], row_limit)).fetchall()
                stream_locked = False
                for item in rows:
                    if item["owner_key"] != owner_key:
                        if not stream_locked:
                            cursor[stream] = item["scan_id"]
                        continue
                    operation = require(self.operations.get(item["operation_id"]))
                    if operation.operation.scope != context.scope:
                        if not stream_locked:
                            cursor[stream] = item["scan_id"]
                        continue
                    identifier = self.identifier(context, item["operation_id"])
                    if self.operations.get(identifier).is_success:
                        if not stream_locked:
                            cursor[stream] = item["scan_id"]
                        continue
                    try:
                        if self.prepare(context, self.app.state_maintenance.bindings[context.key][1],
                                        stream, item["operation_id"]) is not None:
                            selected.append((stream, item["operation_id"]))
                            stream_locked = True
                            if len(selected) >= max_items:
                                break
                            continue
                    except TaskError as error:
                        if error.code not in TERMINAL_UNAVAILABLE:
                            if not selected:
                                raise
                            break
                    if not stream_locked:
                        cursor[stream] = item["scan_id"]
        if row is None or cursor != initial_cursor:
            with self.runtime.transaction() as connection:
                current_row = connection.execute("SELECT value FROM runtime_metadata WHERE key = ?", (key,)).fetchone()
                if current_row:
                    current_cursor = json.loads(current_row["value"])
                    if type(current_cursor) is dict and set(current_cursor) == set(TABLES):
                        for stream in TABLES:
                            val = current_cursor.get(stream, 0)
                            if type(val) is int and val > cursor[stream]:
                                cursor[stream] = val
                connection.execute("""INSERT INTO runtime_metadata(key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value""", (key, encode(cursor)))
        return tuple(selected)

    def _next_receipt(self, context):
        batch = self._next_receipts(context, limit=1)
        return batch[0] if batch else None

    def advance(self):
        if self.closed:
            return
        for key, worker in tuple(self.workers.items()):
            if worker.done():
                del self.workers[key]
                if not worker.cancelled():
                    error = worker.exception()
                    if error:
                        self.results[key] = {"state": "failed", "code": getattr(error, "code", "growth_progress_failed")}
        if self.workers or KIND not in self.gateway.router.profiles:
            return
        bindings = tuple(self.app.state_maintenance.bindings.values())
        if not bindings:
            self.next_checks.clear()
            return
        for _ in range(min(16, len(bindings))):
            context, instruction, _ = bindings[self.cursor % len(bindings)]
            self.cursor += 1
            at = self.tasks.now()
            if context.scope.kind is not ScopeKind.PRIVATE or self.next_checks.get(context.key, at) > at:
                continue
            self.next_checks[context.key] = at + timedelta(seconds=30)
            try:
                if not self.growth.candidates(context, at).items:
                    continue
                selected = self._next_receipts(context, limit=self.batch_limit)
                if selected:
                    coro = (self.run(context, instruction, *selected[0]) if len(selected) == 1
                            else self.run_batch(context, instruction, selected))
                    worker = asyncio.create_task(coro, name="companion:growth-progress")
                    self.workers[context.key] = worker
                    worker.add_done_callback(lambda done: self.app.notify())
                    return
            except TaskError as error:
                self.results[context.key] = {"state": "blocked", "code": error.code}

    def cancel_running(self):
        for worker in self.workers.values():
            worker.cancel()

    @property
    def active_handles(self):
        return self.runner.active_handles + tuple("growth-progress:" + key for key, worker in
            self.workers.items() if not worker.done())

    async def close(self):
        self.closed = True
        self.cancel_running()
        await self.runner.close()
        if self.workers:
            await asyncio.wait(tuple(self.workers.values()), timeout=0.25)
