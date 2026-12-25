"""Keep archive I/O off the Core event loop."""

import asyncio


async def run_zip_worker(operation, *args, **kwargs):
    """Finish archive work before a cancelled caller can close its ZIP handle.

    Args:
        operation: Synchronous archive read or write.
        *args: Positional arguments to the operation.
        **kwargs: Keyword arguments to the operation.

    Returns:
        The completed operation result.

    Raises:
        asyncio.CancelledError: The caller cancelled while the worker was active.
    """
    worker = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    cancelled = False
    while not worker.done():
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError:
            cancelled = True
    result = worker.result()
    if cancelled:
        raise asyncio.CancelledError
    return result
