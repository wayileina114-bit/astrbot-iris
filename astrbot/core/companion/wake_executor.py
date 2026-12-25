"""Queue one claimed technical wake through the existing AstrBot pipeline."""

import asyncio

from astrbot.core.agent.message import TextPart
from astrbot.core.astr_main_agent import _get_session_conv
from astrbot.core.message.message_event_result import ResponseSendReceipt
from astrbot.core.provider.entities import ProviderRequest


class HostWakeExecutor:
    """Use the original event queue, model selection, runner and delivery ownership."""

    def __init__(self, context):
        self.context = context

    async def __call__(self, event, grant):
        """Dispatch one verified intention without another runtime or provider client.

        Args:
            event: Verified actual target event explicitly marked as a technical wake.
            grant: Durable intention claim with exact original-source authority.

        Returns:
            Completed or unknown execution status for the native intention ledger.

        Raises:
            ValueError: The same-host companion filter/authority is unavailable.
            asyncio.CancelledError: Original lifecycle or explicit cancellation stops work.
        """
        owner = getattr(self.context, "companion_hooks", None)
        if owner is None or not owner.active:
            raise ValueError("Native companion response owner is unavailable")
        prepared = await self.context.companion.prepare_wake(
            event, grant, review_memory=True
        )
        conversation = await _get_session_conv(event, self.context)
        request = ProviderRequest(
            prompt=None,
            conversation=conversation,
            extra_user_content_parts=[
                TextPart(
                    text="[Technical wake]\nThis is a previously chosen intention reaching its due time, not a new user message. Decide whether to speak, wait or end using the authorized current context."
                ).mark_as_temp()
            ],
        )
        event.set_extra("provider_request", request)
        event.set_extra("_companion_wake_prepared", prepared)
        event.set_extra(
            "_source_origin_refs",
            tuple(
                {"message_id": item.message_id, "revision": item.revision}
                for item in prepared.sources
            ),
        )
        event.is_at_or_wake_command = True
        event.is_wake = True
        completion = asyncio.get_running_loop().create_future()
        event.set_extra("_host_execution_completion", completion)
        try:
            await self.context.get_event_queue().put(event)
            try:
                result = await asyncio.wait_for(
                    asyncio.shield(completion), timeout=300.0
                )
            except TimeoutError:
                event.stop_event()
                event.set_extra("agent_stop_requested", True)
                return "unknown"
            pending = [
                event.get_extra("_companion_commit_task"),
                *(event.get_extra("_companion_interruption_tasks") or []),
            ]
            writes = [task for task in pending if isinstance(task, asyncio.Future)]
            if writes:
                try:
                    await asyncio.wait_for(
                        asyncio.shield(
                            asyncio.gather(*writes, return_exceptions=True)
                        ),
                        timeout=30.0,
                    )
                except TimeoutError:
                    return "unknown"
            send_receipt = event.get_extra("_host_response_send_receipt")
            if (
                isinstance(result, dict)
                and result.get("state") == "completed"
                and event.get_extra("companion_terminal") == "completed"
                and not event.get_extra("llm_reply_failure_reason")
                and not event.get_extra("_companion_interruption_tasks")
                and not (
                    isinstance(send_receipt, ResponseSendReceipt)
                    and send_receipt.incomplete
                )
            ):
                return "completed"
            return "unknown"
        except asyncio.CancelledError:
            event.stop_event()
            event.set_extra("agent_stop_requested", True)
            raise
