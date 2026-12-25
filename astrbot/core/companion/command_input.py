"""Explicit capability commands use the original selection and source owners."""


async def prepare_command_input(context, event):
    """Resolve current host persona and freeze actual command-source authority.

    Args:
        context: Original AstrBot context and active companion hook owner.
        event: Actual event selected by original command and permission filters.

    Returns:
        Current immutable source, or None for a missing/foreign conversation.
        This performs no memory recall or model/provider request.
    """
    identity = await context.conversation_manager.get_curr_conversation_id(
        event.unified_msg_origin
    )
    conversation = (
        await context.conversation_manager.get_conversation(
            event.unified_msg_origin, identity, include_history=False
        )
        if identity
        else None
    )
    if identity and (
        conversation is None or conversation.user_id != event.unified_msg_origin
    ):
        return None
    (
        persona,
        _definition,
        _forced,
        _special,
    ) = await context.persona_manager.resolve_selected_persona(
        umo=event.unified_msg_origin,
        conversation_persona_id=conversation.persona_id if conversation else None,
        platform_name=event.get_platform_name(),
        provider_settings=context.get_config(event.unified_msg_origin).get(
            "provider_settings", {}
        ),
    )
    event.set_extra("_trace_persona_id", persona)
    prepared = await context.companion_hooks.prepare_action(event)
    return next(
        (
            source
            for source in prepared.sources
            if source.message_id == prepared.current_id
        ),
        None,
    )
