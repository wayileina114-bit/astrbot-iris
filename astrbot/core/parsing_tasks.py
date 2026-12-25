"""Bounded owner registry for deduplicated parser delivery tasks."""

import asyncio


class ParseTaskRegistry:
    """Own deduplicated parser tasks without leaking or cancelling shared work."""

    def __init__(self):
        self.tasks: dict[tuple[str, str], asyncio.Task] = {}
        self._closed = False
        self._close_task: asyncio.Task | None = None

    def submit(self, scope: str, identity: str, producer):
        """Run or join one keyed parser task and return an independent waiter.

        Args:
            scope: Current conversation/account scope.
            identity: Canonical parser target identity.
            producer: Zero-argument coroutine factory for the parser task.

        Returns:
            An awaitable shielded from individual waiter cancellation.

        Raises:
            RuntimeError: The task registry is closed.
        """
        if self._closed:
            raise RuntimeError("Parser task registry is closed")
        key = (scope, identity)
        task = self.tasks.get(key)
        if task is None or task.done():
            task = asyncio.create_task(producer())
            self.tasks[key] = task

            def _cleanup(finished: asyncio.Task, task_key=key) -> None:
                if self.tasks.get(task_key) is finished:
                    self.tasks.pop(task_key, None)

            task.add_done_callback(_cleanup)
        return asyncio.shield(task)

    async def close(self):
        """Cancel and join only parser owners, including late cleanup."""
        self._closed = True
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._drain())
        await asyncio.shield(self._close_task)

    async def _drain(self):
        while self.tasks:
            pending = list(self.tasks.values())
            for task in pending:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for key, task in list(self.tasks.items()):
                if task.done():
                    self.tasks.pop(key, None)
