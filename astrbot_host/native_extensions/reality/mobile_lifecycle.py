"""Cancellation boundaries shared by the mobile HTTP and event endpoints."""

import asyncio


async def finish_before_cancel(operation):
    """Keep a started write or teardown owned until it settles, then propagate cancellation."""
    task = asyncio.ensure_future(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


async def request_lifecycle(request, handler):
    if request.method in {'GET', 'HEAD', 'OPTIONS'}:
        return await handler(request)
    # Losing the response connection must not interrupt a committed action
    # before its receipt is recorded.
    return await finish_before_cancel(handler(request))
