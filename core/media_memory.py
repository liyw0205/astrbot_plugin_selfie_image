"""Backpressure for decoding, independent of upstream request concurrency."""

import asyncio
import threading

from .async_compat import to_thread_complete


MEDIA_DECODE_CONCURRENCY = 2
MEDIA_DECODE_SLOTS = threading.BoundedSemaphore(MEDIA_DECODE_CONCURRENCY)


def _bounded_call(func, args, kwargs):
    with MEDIA_DECODE_SLOTS:
        return func(*args, **kwargs)


async def media_to_thread(func, /, *args, **kwargs):
    loop = asyncio.get_running_loop()
    slots = getattr(loop, "_selfie_media_decode_slots", None)
    if slots is None:
        slots = asyncio.Semaphore(MEDIA_DECODE_CONCURRENCY)
        loop._selfie_media_decode_slots = slots
    async with slots:
        # Cancellation must not release the slot while the native worker lives.
        return await to_thread_complete(_bounded_call, func, args, kwargs)
