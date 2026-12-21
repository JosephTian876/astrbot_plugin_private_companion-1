"""Dashboard review of model-suggested growth progress."""

from __future__ import annotations

import json

from companion_v2.execution.models import TaskError, digest, encode, require, stamp
from companion_v2.execution.service import outcome
from companion_v2.foundation.outcome import Outcome
from companion_v2.foundation.refs import ReferenceValidationError
from companion_v2.sources.dependencies import validation_batch

from .management import RoleGrowthManagement
from .models import GrowthState
from .progress import KIND as PROGRESS_KIND, MAX_BATCH_RETRY_ITEMS, receipt_fingerprint

_BATCH_RETRY_RECEIPT_PREFIX = "role.growth.progress.batch_retry.v1:"


class GrowthProgressManagement:
    def __init__(self, app):
        self.app = app
        self.ledger = app.role_growth
        self.runtime = self.ledger.runtime
        self.growth = RoleGrowthManagement(self.ledger)
        self.receipts = app.growth_progress.receipts

    @staticmethod
    def _token(operator, context, row, policy_revision):
        return digest(["growth-progress-review.v1", operator.subject, operator.binding_id,
            operator.binding_revision, context.key, row["review_id"], row["base_revision"],
            row["source_json"], policy_revision])

    def _row(self, review_id, owner, context):
        if (type(review_id) is not str or not review_id.strip() or len(review_id) > 512
                or review_id != review_id.strip()):
            raise TaskError("growth_progress_review_invalid", "select an original progress review")
        row = self.runtime.read_one("""SELECT * FROM role_growth_progress_reviews
            WHERE review_id = ? AND owner_key = ? AND scope_key = ?""",
            (review_id, digest(owner), digest(context.scope)))
        if row is None:
            raise TaskError("growth_progress_review_unavailable", "progress review is unavailable in this role")
        return row

    def _basis(self, row, owner, context, at):
        try:
            source = json.loads(row["source_json"])
            if (type(source) is not dict or set(source) != {"stream", "operation_id", "receipt_hash"}
                    or source["operation_id"] != row["receipt_operation_id"]
                    or type(source["receipt_hash"]) is not str):
                raise ValueError("invalid stored receipt identity")
            experience = self.receipts.read(context, source["stream"], source["operation_id"], at)
            if experience is None or receipt_fingerprint(experience) != source["receipt_hash"]:
                raise TaskError("growth_progress_receipt_changed", "completed receipt changed or was withdrawn")
            record = self.growth._record(row["growth_id"], owner, context)
            unavailable = self.growth._unavailable(record, context, at)
            if unavailable:
                raise TaskError(unavailable, "original growth evidence is no longer available")
            if (record.revision != row["base_revision"] or record.state not in
                    (GrowthState.ACTIVE, GrowthState.PAUSED) or record.created_at > experience.occurred_at):
                raise TaskError("growth_revision_conflict", "growth target changed after the suggestion")
            for item in experience.sources:
                if item.scope != context.scope:
                    raise TaskError("source_scope_mismatch", "receipt evidence belongs to another private scope")
                require(self.growth.sources.validate_reference_for_audience(
                    item, recipient=context.actor.subject, observed_at=at))
            return source, experience, record
        except TaskError:
            raise
        except (KeyError, TypeError, ValueError) as error:
            raise TaskError("growth_progress_receipt_changed", "stored receipt identity is invalid") from error

    def _readable_record(self, growth_id, owner, context, at):
        """Return the target record only when it stays authorized and source-readable in this scope."""
        try:
            record = self.growth._record(growth_id, owner, context)
        except TaskError:
            return None
        if self.growth._unavailable(record, context, at) is not None:
            return None
        return record

    @outcome
    def list(self, *, operator, context, limit=20, after_id=None):
        if type(limit) is not int or not 1 <= limit <= 50 or (after_id is not None and
                (type(after_id) is not str or not after_id.strip() or len(after_id) > 512)):
            raise TaskError("growth_progress_query_invalid", "invalid review page")
        at = self.ledger.now()
        with self.runtime.read_snapshot(), validation_batch(self.runtime, at):
            owner, policy_revision = self.growth._authorize(operator, context, at)
            rows = self.runtime.read_all("""SELECT * FROM role_growth_progress_reviews
                WHERE owner_key = ? AND scope_key = ? AND state = 'pending'
                  AND (? IS NULL OR review_id > ?) ORDER BY review_id LIMIT ?""",
                (digest(owner), digest(context.scope), after_id, after_id, limit + 1))
            items = []
            for row in rows[:limit]:
                unavailable, evidence = None, []
                try:
                    source, experience, record = self._basis(row, owner, context, at)
                    evidence = [value[:2000] for value in (experience.title, *experience.statements)[:8]]
                except TaskError as error:
                    unavailable = error.code
                    source = None
                    record = self._readable_record(row["growth_id"], owner, context, at)
                item = {"review_id": row["review_id"], "growth_id": row["growth_id"],
                    "base_revision": row["base_revision"], "growth_title": record.title if record else None,
                    "progress_note": row["progress_note"] if unavailable is None else None,
                    "evidence": evidence if unavailable is None else [],
                    "receipt_stream": source["stream"] if source else None,
                    "created_at": row["created_at"], "unavailable_reason": unavailable,
                    "actions": ["accept", "reject"] if unavailable is None else ["reject"],
                    "view_token": self._token(operator, context, row, policy_revision)}
                if record is not None:
                    item["current_revision"] = record.revision
                    item["current_state"] = record.state.value
                items.append(item)
            return {"items": items, "next_cursor": rows[limit - 1]["review_id"] if len(rows) > limit else None,
                "context_key": context.key, "role_id": owner.persona_id}

    @outcome
    def command(self, *, operator, context, review_id, action, expected_revision,
                view_token, operation_key):
        if action not in ("accept", "reject") or type(expected_revision) is not int or expected_revision < 1:
            raise TaskError("growth_progress_command_invalid", "select accept or reject and its base revision")
        self.growth._validate_operation_key(operation_key)
        at = self.ledger.now()
        with self.runtime.transaction() as connection:
            owner, policy_revision = self.growth._authorize(operator, context, at)
            row = self._row(review_id, owner, context)
            if (row["base_revision"] != expected_revision or type(view_token) is not str
                    or view_token != self._token(operator, context, row, policy_revision)):
                raise TaskError("growth_view_stale", "refresh the progress review before deciding")
            decision_key = digest([operator.subject, context.key, operation_key, review_id, action])
            if row["state"] != "pending":
                if (row["state"] == "accepted" if action == "accept" else row["state"] == "rejected") and row["decision_key"] == decision_key:
                    return {"review_id": review_id, "state": row["state"],
                        "applied_revision": row["applied_revision"], "replayed": True}
                raise TaskError("growth_progress_decided", "progress review has already been decided")
            applied_revision = None
            if action == "accept":
                _, experience, record = self._basis(row, owner, context, at)
                operation_id = "growth-progress-accept:" + digest([review_id, decision_key])
                try:
                    updated = self.ledger.apply_progress(row["growth_id"], owner=owner,
                        scope=context.scope, expected_revision=record.revision,
                        operation_id=operation_id, progress_note=row["progress_note"],
                        sources=experience.sources, actor=operator.subject, observed_at=at)
                except ReferenceValidationError:
                    raise TaskError("growth_revision_conflict", "growth target changed during review") from None
                applied_revision = updated.revision
            changed = connection.execute("""UPDATE role_growth_progress_reviews
                SET state = ?, decided_at = ?, decided_by = ?, decision_key = ?, applied_revision = ?
                WHERE review_id = ? AND owner_key = ? AND scope_key = ? AND state = 'pending'""",
                ("accepted" if action == "accept" else "rejected", stamp(at),
                 operator.subject.subject_id, decision_key, applied_revision,
                 review_id, digest(owner), digest(context.scope)))
            if changed.rowcount != 1:
                raise TaskError("growth_progress_decided", "progress review changed during decision")
            self.app.notify()
            return {"review_id": review_id, "state": "accepted" if action == "accept" else "rejected",
                "applied_revision": applied_revision, "replayed": False}

    @staticmethod
    def _failure_token(operator, context, item, policy_revision):
        return digest([
            "growth-progress-failure.v1",
            operator.subject,
            operator.binding_id,
            operator.binding_revision,
            context.key,
            item["task_id"],
            item["state"],
            item["updated_at"],
            item["request_ref"],
            policy_revision,
        ])

    @outcome
    def list_failures(self, *, operator, context, limit=20, after_id=None):
        """List failed/unresolved growth progress attempts without exposing receipt or growth prose."""
        if type(limit) is not int or not 1 <= limit <= 50 or (after_id is not None and
                (type(after_id) is not str or not after_id.strip() or len(after_id) > 512)):
            raise TaskError("growth_progress_query_invalid", "invalid failure page")
        at = self.ledger.now()
        with self.runtime.read_snapshot():
            owner, policy_revision = self.growth._authorize(operator, context, at)
            rows = self.runtime.read_all(
                """SELECT task_id FROM execution_tasks
                   WHERE origin_key = ? AND kind = ?
                     AND state IN ('failed', 'uncertain', 'expired', 'cancelled', 'dead_letter', 'running')
                     AND (? IS NULL OR task_id > ?)
                   ORDER BY task_id LIMIT ?""",
                (context.key, PROGRESS_KIND, after_id, after_id, limit * 3 + 1),
            )
            items = []
            has_more = False
            for row in rows:
                info = self.app.growth_progress.inspect_failure(context, row["task_id"])
                if info is None or info.get("retry_task_id") is not None:
                    continue
                if len(items) >= limit:
                    has_more = True
                    break
                items.append({
                    **info,
                    "view_token": self._failure_token(operator, context, info, policy_revision),
                })
            return {
                "items": items,
                "next_cursor": items[-1]["task_id"] if has_more and items else None,
                "has_more": has_more,
                "context_key": context.key,
                "role_id": owner.persona_id,
            }

    async def retry_failures(self, *, operator, context, items, operation_key):
        """Explicitly retry settled failed growth progress attempts with version/fingerprint checks."""
        try:
            self.growth._validate_operation_key(operation_key)
            if not isinstance(items, (list, tuple)) or not 1 <= len(items) <= MAX_BATCH_RETRY_ITEMS:
                raise TaskError("growth_progress_command_invalid", "select one to twenty failed progress attempts")
            normalized = []
            seen_ids = set()
            for entry in items:
                if type(entry) is not dict or set(entry) != {"task_id", "view_token"}:
                    raise TaskError("growth_progress_command_invalid", "each item requires task_id and view_token")
                tid, tok = entry["task_id"], entry["view_token"]
                if (type(tid) is not str or not tid.strip() or len(tid) > 512 or tid != tid.strip()
                        or type(tok) is not str or not tok.strip() or len(tok) > 128 or tok != tok.strip()):
                    raise TaskError("growth_progress_command_invalid", "invalid failed attempt identity")
                if tid in seen_ids:
                    raise TaskError("growth_progress_command_invalid", "duplicate task_id in batch retry")
                seen_ids.add(tid)
                normalized.append((tid, tok))

            at = self.ledger.now()
            owner, policy_revision = self.growth._authorize(operator, context, at)
            receipt_key = _BATCH_RETRY_RECEIPT_PREFIX + digest([operator.subject, context.key, operation_key])
            param_hash = digest([context.key, normalized])
            existing_row = self.runtime.read_one(
                "SELECT value FROM runtime_metadata WHERE key = ?",
                (receipt_key,),
            )
            if existing_row is not None:
                saved = json.loads(existing_row["value"])
                if saved.get("parameter_hash") != param_hash:
                    raise TaskError("growth_progress_operation_conflict", "operation_key used for different retry items")
                return Outcome.success({
                    "operation_key": operation_key,
                    "results": saved["results"],
                    "succeeded": saved["succeeded"],
                    "failed": saved["failed"],
                    "replayed": True,
                    "context_key": context.key,
                    "role_id": owner.persona_id,
                })

            bound = self.app.state_maintenance.bindings.get(context.key)
            if bound is None or bound[0] != context:
                raise TaskError("growth_progress_binding_changed", "the original private role is no longer bound")
            instruction = bound[1]

            results = []
            for tid, tok in normalized:
                info = self.app.growth_progress.inspect_failure(context, tid)
                if info is None:
                    results.append({"task_id": tid, "ok": False, "state": "rejected",
                                    "retry_task_id": None, "code": "growth_progress_retry_unavailable"})
                    continue
                expected_tok = self._failure_token(operator, context, info, policy_revision)
                if tok != expected_tok:
                    results.append({"task_id": tid, "ok": False, "state": "rejected",
                                    "retry_task_id": None, "code": "growth_view_stale"})
                    continue
                if not info["retryable"]:
                    code = (
                        "growth_progress_uncertain"
                        if info.get("blocked_reason") == "unresolved_model_attempt"
                        else "growth_progress_retry_unavailable"
                    )
                    results.append({"task_id": tid, "ok": False, "state": "rejected",
                                    "retry_task_id": info.get("retry_task_id"), "code": code})
                    continue
                try:
                    report = await self.app.growth_progress.retry_failed(context, instruction, retry_of=tid)
                    ok = report.get("state") in ("succeeded", "already_attempted")
                    results.append({
                        "task_id": tid,
                        "ok": ok,
                        "state": report.get("state", "failed"),
                        "retry_task_id": report.get("task_id"),
                        "code": report.get("code"),
                    })
                except TaskError as error:
                    results.append({
                        "task_id": tid,
                        "ok": False,
                        "state": "failed",
                        "retry_task_id": None,
                        "code": error.code,
                    })

            succeeded_count = sum(1 for r in results if r["ok"])
            failed_count = len(results) - succeeded_count
            receipt_doc = {
                "parameter_hash": param_hash,
                "results": results,
                "succeeded": succeeded_count,
                "failed": failed_count,
                "recorded_at": stamp(self.ledger.now()),
            }
            with self.runtime.transaction() as connection:
                connection.execute(
                    """INSERT INTO runtime_metadata(key, value) VALUES (?, ?)
                       ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
                    (receipt_key, encode(receipt_doc)),
                )
            return Outcome.success({
                "operation_key": operation_key,
                "results": results,
                "succeeded": succeeded_count,
                "failed": failed_count,
                "replayed": False,
                "context_key": context.key,
                "role_id": owner.persona_id,
            })
        except TaskError as error:
            return Outcome.failed(error.code, str(error))
