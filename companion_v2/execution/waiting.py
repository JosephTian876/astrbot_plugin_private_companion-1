"""Fair, live waiting for original background tasks; SQLite owns every slot.

Only callers still holding their original input may wait here. The queue never
reconstructs jobs, renews deadlines or retries an attempt after it has started.
"""

import asyncio
from contextvars import copy_context
from functools import partial
from time import monotonic

from companion_v2.foundation.outcome import Outcome
from .models import Lane, QUEUED, require, stamp


async def _run_db(fn, *args, **kwargs):
    loop = asyncio.get_running_loop()
    ctx = copy_context()
    fut = loop.run_in_executor(None, partial(ctx.run, fn, *args, **kwargs))
    try:
        return await asyncio.shield(fut)
    except asyncio.CancelledError:
        try:
            await fut
        except BaseException:
            pass
        raise


class BackgroundTaskQueue:
    def __init__(self, supervisor, *, interval=0.05):
        self.supervisor = supervisor
        self.interval = interval
        self._pending = {}
        self._next_poll = 0.0
        self._kinds = set()
        self._advance_task: asyncio.Task | None = None
        self._retired_by_advance: set[str] = set()

    def register(self, kinds):
        if any(self.supervisor.registrations[kind].definition.lane is not Lane.BACKGROUND for kind in kinds):
            raise ValueError("only background owners may register for waiting")
        self._kinds.update(kinds)

    def recover(self, *, limit=32):
        """Retire never-started background jobs orphaned by a previous generation or expired deadline.

        Sweeps all background ``created`` tasks with ``attempt_no = 0`` regardless of
        whether their kind registered with this waiter (for example ``memory.reflect``
        or ``proactive.judge``), while preserving foreground tasks and unexpired
        durable ``background_deliveries`` that the delivery coordinator resumes
        across restarts.
        """
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("recovery requires a bounded page")
        generation = require(self.supervisor.check_generation())
        now_stamp = stamp(self.supervisor._now())
        with self.supervisor.runtime.transaction() as connection:
            has_deliveries = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'background_deliveries'"
            ).fetchone() is not None
            if has_deliveries:
                rows = connection.execute(
                    """SELECT t.task_id, t.deadline_at FROM execution_tasks t
                       WHERE t.lane = ? AND t.state = 'created' AND t.attempt_no = 0
                         AND (t.generation < ? OR t.deadline_at <= ?)
                         AND NOT (
                             t.deadline_at > ?
                             AND EXISTS (
                                 SELECT 1 FROM background_deliveries d
                                 WHERE d.task_id = t.task_id AND d.state = 'pending'
                             )
                         )
                       ORDER BY t.task_id LIMIT ?""",
                    (Lane.BACKGROUND.value, generation, now_stamp, now_stamp, limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    """SELECT t.task_id, t.deadline_at FROM execution_tasks t
                       WHERE t.lane = ? AND t.state = 'created' AND t.attempt_no = 0
                         AND (t.generation < ? OR t.deadline_at <= ?)
                       ORDER BY t.task_id LIMIT ?""",
                    (Lane.BACKGROUND.value, generation, now_stamp, limit),
                ).fetchall()
            for row in rows:
                reason = "owner_expired" if row["deadline_at"] <= now_stamp else "owner_unavailable"
                require(self.supervisor.discard_queued(row["task_id"], reason=reason))
        return tuple(row["task_id"] for row in rows)

    def _probe_one(self, context, task_id, claimed_box):
        result = self.supervisor.claim_task(context, task_id)
        if result.is_success and result.unwrap().claim is not None:
            claimed_box.append(result.unwrap().claim)
        if result.failure or result.unwrap().claim is not None:
            return result, True
        current = self.supervisor.read(context, task_id)
        if current.failure:
            return current, True
        if current.unwrap().state not in QUEUED:
            return result, True
        return None, False

    async def _advance_once(self):
        if monotonic() < self._next_poll:
            return
        self._next_poll = monotonic() + self.interval
        # Insertion order gives older eligible work first refusal. A blocked
        # kind/scope does not prevent other eligible kinds from using a slot.
        for task_id, (context, future) in tuple(self._pending.items()):
            if future.done() or task_id not in self._pending:
                continue
            claimed_box = []
            try:
                outcome, resolved = await asyncio.to_thread(self._probe_one, context, task_id, claimed_box)
            except BaseException:
                if claimed_box:
                    await asyncio.to_thread(self.supervisor.abandon, claimed_box[0], reason="runner_cancelled")
                    self._retired_by_advance.add(task_id)
                raise
            if not resolved:
                continue
            current_entry = self._pending.get(task_id)
            if current_entry is None or current_entry[1] is not future or future.done():
                claim = (
                    outcome.unwrap().claim
                    if outcome.is_success and hasattr(outcome.unwrap(), "claim")
                    else None
                )
                if claim is not None:
                    await asyncio.to_thread(self.supervisor.abandon, claim, reason="runner_cancelled")
                    self._retired_by_advance.add(task_id)
                continue
            future.set_result(outcome)

    async def _ensure_advance(self):
        if self._advance_task is None or self._advance_task.done():
            if monotonic() < self._next_poll:
                return
            self._advance_task = asyncio.create_task(self._advance_once())
        task = self._advance_task
        try:
            await asyncio.shield(task)
        finally:
            if self._advance_task is task and task.done():
                self._advance_task = None

    @staticmethod
    def _settled(future):
        return future.result() if future.done() and not future.cancelled() else None

    def _retire_db(self, task_id, settled, *, interrupted):
        claim = (
            settled.unwrap().claim
            if settled is not None and settled.is_success and hasattr(settled.unwrap(), "claim")
            else None
        )
        if claim is not None:
            # Another waiter allocated our claim before our runner could begin it.
            self.supervisor.abandon(claim, reason="runner_cancelled")
            return
        code = interrupted or (
            settled.failure.code if settled is not None and settled.failure is not None else None)
        self.supervisor.discard_queued(task_id, reason="owner_unavailable", code=code)

    async def _retire_async(self, task_id, future, *, interrupted):
        """Release a queue reservation this waiter will never honour.

        The caller's prepared inputs die with the invocation that submitted them,
        so the reservation cannot be served later. Keep the actual cause: a
        resolved refusal keeps its own code, and an interrupted wait names its own
        condition, instead of relabelling every case as a generic owner shutdown.
        """
        self._pending.pop(task_id, None)
        advance_task = self._advance_task
        if advance_task is not None and not advance_task.done():
            try:
                await asyncio.shield(advance_task)
            except BaseException:
                pass
        if task_id in self._retired_by_advance:
            self._retired_by_advance.discard(task_id)
            return
        settled = self._settled(future)
        await _run_db(self._retire_db, task_id, settled, interrupted=interrupted)

    async def claim(self, context, task_id):
        current = await _run_db(self.supervisor.read, context, task_id)
        if current.failure:
            return current
        if self.supervisor.registrations[current.unwrap().spec.kind].definition.lane is not Lane.BACKGROUND:
            return Outcome.failed("task_lane_mismatch", "only background tasks may wait in this queue")
        if task_id in self._pending:
            return Outcome.failed("task_already_waiting", "the original task already has a live waiter")
        future = asyncio.get_running_loop().create_future()
        self._pending[task_id] = (context, future)
        self._retired_by_advance.discard(task_id)
        self._next_poll = 0.0
        try:
            while not future.done():
                await self._ensure_advance()
                if not future.done():
                    await asyncio.wait((future,), timeout=self.interval)
        except asyncio.CancelledError:
            await self._retire_async(task_id, future, interrupted="owner_unavailable")
            raise
        except BaseException:
            await self._retire_async(task_id, future, interrupted="task_claim_interrupted")
            raise
        finally:
            self._pending.pop(task_id, None)
            self._next_poll = 0.0
        result = future.result()
        if not (result.is_success and hasattr(result.unwrap(), "claim") and result.unwrap().claim is not None):
            await self._retire_async(task_id, future, interrupted=None)
        return result
