"""Monotonic timings for group work before core reply admission."""

import asyncio
from contextlib import asynccontextmanager, contextmanager
import logging
from time import monotonic
from uuid import UUID, uuid4


logger = logging.getLogger(__name__)
_REF = "_companion_group_preflight_ref"


def group_event_ref(event):
    """Share a local correlation ID with the later admission line, never a platform ID."""
    try:
        ref = event.get_extra(_REF)
        if isinstance(ref, str) and len(ref) == 32 and UUID(hex=ref).version == 4:
            return ref
        ref = uuid4().hex
        event.set_extra(_REF, ref)
        return ref
    except Exception:
        # Old event adapters may have absent or read-only extras.
        return uuid4().hex


@contextmanager
def group_phase(event, name, *, threshold=1.0):
    """Emit at most one breakdown per slow phase, including interrupted waits."""
    started = monotonic()
    checkpoints = []

    def mark(label):
        checkpoints.append((label, monotonic()))

    outcome = "finished"
    try:
        yield mark
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    except Exception:
        outcome = "error"
        raise
    finally:
        finished = monotonic()
        if finished - started >= threshold:
            fields = []
            end = finished
            for label, begin in reversed(checkpoints):
                fields.append(f"{label}_ms={(end - begin) * 1000:.0f}")
                end = begin
            logger.info(
                "[CompanionV2] 群聊准入前耗时 event_ref=%s phase=%s outcome=%s elapsed_ms=%.0f %s",
                group_event_ref(event), name, outcome, (finished - started) * 1000, " ".join(reversed(fields)),
            )


@asynccontextmanager
async def group_intake(event, lock, *, candidate):
    """Measure queueing separately and publish only after releasing the intake lock."""
    with group_phase(event, "candidate" if candidate else "early") as mark:
        mark("lock")
        async with lock:
            mark("capture")
            yield mark
