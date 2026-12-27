"""Keep deadline-bound local desk reads out of the general executor queue."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from functools import partial

# Shared by the process, not by identity. Threads start on first use. No handles,
# snapshots, grants or results are stored here. Workers never wait on this pool.
_READERS = ThreadPoolExecutor(max_workers=2, thread_name_prefix="desk-read")


async def desk_read(fn, /, *args, **kwargs):
    """Offload one read with the caller's context and normal future cancellation."""
    call = partial(fn, *args, **kwargs)
    return await asyncio.get_running_loop().run_in_executor(
        _READERS, copy_context().run, call
    )
