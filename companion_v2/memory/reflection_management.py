"""Core administration of captured reflection failures, without raw-text exposure."""

import json

from companion_v2.execution.models import TaskContext, TaskError, digest, encode, require, stamp
from companion_v2.execution.service import outcome

from .management import MemoryManagement
from .models import owner_key, text
from .reflection_jobs import describe_job

MAX_BATCH_ENQUEUE_ITEMS = 20

_FAILURE_STATE_LABELS = {
    "running": "调用结果待核对",
    "failed": "整理失败，待处理",
    "partial": "部分已保存，仍有待处理项",
}


class ReflectionManagement:
    def __init__(self, application, operator):
        self.reflection = application.memory_reflection
        self.continuations = application.memory_schedule.continuations
        self.manager = MemoryManagement(application.memory, operator)

    def _row(self, context, batch_id):
        self.manager.writer.access.check(context)
        text(batch_id, "batch_id", 256)
        row = self.reflection.runtime.read_one("SELECT * FROM memory_reflections WHERE batch_id = ? AND owner_key = ?",
                                                (batch_id, owner_key(context)))
        if row is None or TaskContext.restore(json.loads(row["context_json"])).key != context.key:
            raise TaskError("memory_reflection_unavailable", "reflection belongs to another authenticated context")
        return row

    @outcome
    def list(self, context, *, batch_id=None, limit=20, after_id="", history=False):
        self.manager.writer.access.check(context)
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("invalid reflection queue limit")
        if type(history) is not bool:
            raise ValueError("invalid reflection history mode")
        text(after_id, "after_id", 256, empty=True)
        if batch_id is not None and after_id:
            raise ValueError("select either a reflection or a queue page")
        if batch_id is not None:
            row = self._row(context, batch_id)
            return self.reflection.describe(context, row, self.manager.writer.access)
        with self.reflection.runtime.read_snapshot():
            self.manager.writer.access.check(context)
            # The anchor survives completion/linking. Current authority and the
            # original account, role and audience are checked on every page.
            anchor = self._row(context, after_id) if after_id else None
            history_clause = "" if history else (
                "AND state NOT IN ('complete', 'empty', 'abandoned') "
                "AND json_extract(receipts_json, '$.repair_batch') IS NULL "
            )
            rows = self.reflection.runtime.read_all("""SELECT * FROM memory_reflections
                WHERE owner_key = ? AND json_remove(context_json, '$.actor.policy_revision') = json_remove(?, '$.actor.policy_revision')
                """ + history_clause + """AND (created_at, batch_id) > (?, ?)
                ORDER BY created_at, batch_id LIMIT ?""",
                (owner_key(context), encode(context), anchor["created_at"] if anchor else "", after_id, limit + 1))
            return {"items": [self.reflection.describe(context, row, self.manager.writer.access) for row in rows[:limit]],
                    "next_cursor": rows[limit - 1]["batch_id"] if len(rows) > limit else None,
                    "has_more": len(rows) > limit, "scope": "private_memory_reflections",
                    "operator_id": self.manager.operator.subject.subject_id,
                    "view": "history" if history else "pending"}

    @outcome
    def prepare_retry(self, context, *, batch_id, operation_key):
        row = self._row(context, batch_id)
        text(operation_key, "operation_key", 256)
        request_id = "memory-management-repair:" + digest([self.manager.operator.subject, context.key, batch_id, operation_key])
        repair_id = "memory-reflection-" + digest([owner_key(context), request_id])
        existing = self.reflection.runtime.read_one("SELECT 1 FROM memory_reflections WHERE batch_id = ? AND owner_key = ?",
                                                   (repair_id, owner_key(context)))
        if not existing:
            leaf_id = self.reflection._repair_chain(context, row["batch_id"])[-1]
            leaf = row if leaf_id == row["batch_id"] else self._row(context, leaf_id)
            if leaf["state"] in ("selecting", "prepared", "received", "modelled", "complete", "empty"):
                return {"batch_id": leaf_id, "state": leaf["state"]}
        prepared = require(self.reflection.retry(context, row["batch_id"], request_id=request_id))
        return prepared

    async def run(self, context, batch_id):
        self._row(context, batch_id)
        return await self.reflection.run(context, batch_id)

    @outcome
    def discard(self, context, *, batch_id, operation_key):
        """Close a failed/partial batch without deleting receipts or saved facts.

        Repair keeps re-reading the same old manifest; when the model cannot
        complete it, the user needs a durable way to stop seeing the same stuck
        item.  ``abandoned`` is terminal for the queue but the batch remains in
        history with its receipts.
        """
        row = self._row(context, batch_id)
        text(operation_key, "operation_key", 256)
        if row["state"] in ("complete", "empty", "abandoned"):
            return {"batch_id": row["batch_id"], "state": row["state"], "discarded": False}
        if row["state"] not in ("failed", "partial"):
            raise TaskError("memory_reflection_running", "only a failed or partial batch can be discarded")
        with self.reflection.runtime.transaction() as connection:
            result = json.loads(row["result_json"] or "{}")
            result.setdefault("issues", []).append({"code": "memory_reflection_discarded", "path": "$"})
            changed = connection.execute(
                """UPDATE memory_reflections SET state = 'abandoned', result_json = ?, updated_at = ?
                   WHERE batch_id = ? AND owner_key = ? AND state IN ('failed', 'partial')""",
                (encode(result), stamp(self.reflection.tasks.now()), batch_id, owner_key(context)))
            if changed.rowcount != 1:
                raise TaskError("memory_reflection_changed", "reflection changed during discard")
        return {"batch_id": batch_id, "state": "abandoned", "discarded": True}

    @outcome
    def enqueue(self, context, *, batch_id, operation_key):
        with self.reflection.runtime.transaction():
            self._row(context, batch_id)
            text(operation_key, "operation_key", 256)
            request_id = digest([batch_id, operation_key])
            existing = self.continuations.receipt(context, self.manager.operator, request_id)
            if existing is not None:
                return existing
            self.continuations._active()
            prepared = require(self.prepare_retry(context, batch_id=batch_id, operation_key=operation_key))
            return self.continuations.enqueue(context, self.manager.operator, batch_id=prepared["batch_id"],
                request_id=request_id)

    def _failure_token(self, context, row, receipts, manifest):
        return digest([
            "memory-reflection-failure.v1",
            self.manager.operator.subject,
            context.key,
            row["batch_id"],
            row["state"],
            row["updated_at"],
            row["request_hash"],
            receipts.get("repair_batch") or "",
            manifest.get("remaining_sources", 0),
        ])

    @outcome
    def list_failures(self, context, *, limit=20, after_id=""):
        """List failed/partial/unresolved reflection batches without exposing summary or raw text."""
        self.manager.writer.access.check(context)
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("invalid reflection failure limit")
        text(after_id, "after_id", 256, empty=True)
        with self.reflection.runtime.read_snapshot():
            self.manager.writer.access.check(context)
            anchor = self._row(context, after_id) if after_id else None
            rows = self.reflection.runtime.read_all(
                """SELECT * FROM memory_reflections
                   WHERE owner_key = ?
                     AND json_remove(context_json, '$.actor.policy_revision') = json_remove(?, '$.actor.policy_revision')
                     AND state IN ('failed', 'partial', 'running')
                     AND json_extract(receipts_json, '$.repair_batch') IS NULL
                     AND (created_at, batch_id) > (?, ?)
                   ORDER BY created_at, batch_id LIMIT ?""",
                (owner_key(context), encode(context), anchor["created_at"] if anchor else "", after_id, limit + 1),
            )
            items = []
            for row in rows[:limit]:
                manifest = json.loads(row["manifest_json"])
                receipts = json.loads(row["receipts_json"])
                result = json.loads(row["result_json"] or "{}")
                unresolved_attempt = self.reflection.has_unresolved_attempt(row)
                retryable = (
                    row["state"] in ("failed", "partial")
                    and not receipts.get("repair_batch")
                    and not unresolved_attempt
                )
                job = self.reflection.runtime.read_one(
                    "SELECT * FROM memory_reflection_jobs WHERE batch_id = ? ORDER BY created_at DESC, job_id DESC LIMIT 1",
                    (row["batch_id"],),
                )
                issues = [
                    {"code": issue.get("code"), "path": issue.get("path")}
                    for issue in (result.get("issues") or ())
                    if isinstance(issue, dict)
                ]
                items.append({
                    "batch_id": row["batch_id"],
                    "state": row["state"],
                    "state_label": _FAILURE_STATE_LABELS.get(row["state"], "待核对"),
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                    "request_hash": row["request_hash"],
                    "remaining_sources": manifest.get("remaining_sources", 0),
                    "unavailable_sources": manifest.get("unavailable_sources", 0),
                    "issues": issues,
                    "unresolved_count": len(result.get("rejected") or ()),
                    "unresolved_attempt": unresolved_attempt,
                    "repair_batch": receipts.get("repair_batch"),
                    "retry_of": manifest.get("retry_of"),
                    "continuation": describe_job(job) if job else None,
                    "retryable": retryable,
                    "view_token": self._failure_token(context, row, receipts, manifest),
                })
            return {
                "items": items,
                "next_cursor": rows[limit - 1]["batch_id"] if len(rows) > limit else None,
                "has_more": len(rows) > limit,
                "scope": "private_memory_reflections_failures",
                "operator_id": self.manager.operator.subject.subject_id,
            }

    @outcome
    def enqueue_batch(self, context, *, items, operation_key):
        """Explicitly enqueue settled failed/partial reflection batches with version checks and zero unknown replay."""
        self.manager.writer.access.check(context)
        text(operation_key, "operation_key", 256)
        if not isinstance(items, (list, tuple)) or not 1 <= len(items) <= MAX_BATCH_ENQUEUE_ITEMS:
            raise ValueError("select one to twenty reflection failure batches")
        normalized = []
        seen = set()
        for entry in items:
            if type(entry) is not dict or set(entry) != {"batch_id", "view_token"}:
                raise ValueError("each item requires batch_id and view_token")
            bid, tok = entry["batch_id"], entry["view_token"]
            text(bid, "batch_id", 256)
            text(tok, "view_token", 128)
            if bid in seen:
                raise ValueError("duplicate batch_id in batch enqueue")
            seen.add(bid)
            normalized.append((bid, tok))

        results = []
        with self.reflection.runtime.transaction():
            self.manager.writer.access.check(context)
            self.continuations._active()
            for bid, tok in normalized:
                try:
                    row = self._row(context, bid)
                except TaskError as error:
                    results.append({"batch_id": bid, "ok": False, "code": error.code, "job": None})
                    continue
                manifest = json.loads(row["manifest_json"])
                receipts = json.loads(row["receipts_json"])
                if tok != self._failure_token(context, row, receipts, manifest):
                    results.append({"batch_id": bid, "ok": False, "code": "memory_reflection_view_stale", "job": None})
                    continue
                if receipts.get("repair_batch"):
                    results.append({"batch_id": bid, "ok": False, "code": "memory_reflection_already_repaired", "job": None})
                    continue
                if self.reflection.has_unresolved_attempt(row):
                    results.append({"batch_id": bid, "ok": False, "code": "memory_reflection_uncertain", "job": None})
                    continue
                if row["state"] not in ("failed", "partial"):
                    results.append({"batch_id": bid, "ok": False, "code": "memory_reflection_retry_denied", "job": None})
                    continue
                item_op_key = f"{operation_key}:{bid}"
                queued = self.enqueue(context, batch_id=bid, operation_key=item_op_key)
                if queued.is_success:
                    results.append({"batch_id": bid, "ok": True, "code": None, "job": queued.unwrap()})
                else:
                    results.append({"batch_id": bid, "ok": False, "code": queued.failure.code, "job": None})
        enqueued_count = sum(1 for r in results if r["ok"])
        return {
            "operation_key": operation_key,
            "total": len(results),
            "enqueued": enqueued_count,
            "failed": len(results) - enqueued_count,
            "results": results,
        }
