"""Source-bound participant projection for the current companion evidence tail."""

from collections.abc import Mapping

from .configured_actions import ConfiguredActionInput
from .settings import capability_enabled


def participant_context(event, prepared, *, configuration=None):
    """Describe actual involved accounts without using display names as identity.

    Args:
        event: Current original AstrBot message or technical wake.
        prepared: Immutable source evidence admitted for this request.
        configuration: Original current functional settings; optional identity
            annotations are omitted when unavailable or explicitly disabled.

    Returns:
        A compact attribution object safe for temporary model context.

    Raises:
        ValueError: A current message or prepared source has no actual sender identity.
    """
    self_id = str(event.get_self_id() or "")
    current = next(
        (
            source
            for source in prepared.sources
            if source.message_id == prepared.current_id
        ),
        None,
    )
    configured = current is not None and current.source_kind == "configured_intention"
    if configured:
        grant = event.get_extra("_companion_configured_action")
        if (
            not isinstance(grant, ConfiguredActionInput)
            or not grant.owner.is_current(event, grant)
            or current.message_id != grant.source_id
            or grant.owner.context.companion.domain(event) != prepared.domain
        ):
            raise ValueError("Configured intention participant owner is unavailable")
    technical = prepared.execution is not None or configured
    if not technical and current is None:
        raise ValueError("Current participant source is unavailable")
    sender_id = None if technical else current.sender_id
    mentions = () if technical else current.mentions
    actors = {self_id} if self_id else set()
    if sender_id:
        actors.add(sender_id)
    actors.update(mention for source in prepared.sources for mention in source.mentions)
    actors.update(
        target for source in prepared.sources for target in source.action_targets
    )
    aliases, source_ids = {}, {}
    for source in prepared.sources:
        if not source.sender_id:
            raise ValueError("Prepared participant has no source-bound sender")
        actors.add(source.sender_id)
        source_ids.setdefault(source.sender_id, []).append(source.message_id)
        for target in source.action_targets:
            source_ids.setdefault(target, []).append(source.message_id)
        if source.sender_name:
            aliases.setdefault(source.sender_name, set()).add(source.sender_id)
    view = {
        "self_id": self_id,
        "sender_id": sender_id or None,
        "trigger_kind": "configured_intention"
        if configured
        else "scheduled_intention"
        if technical
        else "platform_action"
        if current.action_targets
        else "source_message",
        "mentions": list(dict.fromkeys(mentions)),
        "actors": {
            identity: {
                "role": "self" if identity == self_id else "account",
                "source_ids": list(dict.fromkeys(source_ids.get(identity, []))),
            }
            for identity in sorted(actors)
            if identity
        },
        "ambiguous_names": {
            name: sorted(ids) for name, ids in aliases.items() if len(ids) > 1
        },
        "identity_basis": "protocol sender IDs, explicit mentions and authorized source IDs"
        + (
            " and authenticated action targets"
            if any(source.action_targets for source in prepared.sources)
            else ""
        ),
    }
    if (
        event.get_platform_name() == "aiocqhttp"
        and isinstance(configuration, Mapping)
        and capability_enabled(configuration, "identity")
    ):
        settings = configuration.get("identity")
        if isinstance(settings, Mapping):
            values = settings.get("owner_ids", [])
            owners = (
                {
                    str(value).strip()
                    for value in values
                    if not isinstance(value, bool)
                    and isinstance(value, (str, int))
                    and str(value).strip().isascii()
                    and str(value).strip().isdigit()
                    and int(str(value).strip()) > 0
                }
                if isinstance(values, list)
                else set()
            )
            if owners:
                for identity, actor in view["actors"].items():
                    actor["configured_owner"] = identity in owners
            if current is not None and not technical and current.group_role is not None:
                view["actors"][current.sender_id]["group_role"] = current.group_role
    return view
