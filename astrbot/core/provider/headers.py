from astrbot import __version__

DEFAULT_USER_AGENT = f"astrbot/{__version__}"
CONVERSATION_ID_HEADER = "x-astrbot-conversation-id"
MAGPIE_SESSION_HEADER = "x-magpie-session"


def build_provider_headers(custom_headers: object = None) -> dict[str, str]:
    """Build provider headers with an overridable AstrBot user agent.

    Args:
        custom_headers: Optional header mapping from provider configuration.

    Returns:
        A new header dictionary with string values and one User-Agent header.
    """
    headers = {"User-Agent": DEFAULT_USER_AGENT}
    if isinstance(custom_headers, dict):
        for name, value in custom_headers.items():
            name, value = str(name), str(value)
            if name.lower() == "user-agent":
                if value.strip():
                    headers["User-Agent"] = value
            else:
                headers[name] = value
    return headers


def build_conversation_headers(
    conversation_id: str | None,
    *,
    authoritative_agy: bool = False,
    authoritative_epoch: str | None = None,
    authoritative_run_id: str | None = None,
) -> dict[str, str]:
    """Expose the conversation ID to diagnostics and session-aware relays.

    Args:
        conversation_id: AstrBot conversation ID to associate with the request.
        authoritative_agy: Use a relay session that honors the submitted history.
        authoritative_epoch: Cross-turn authority epoch token for v2 session caching.
        authoritative_run_id: Per-run isolation token for one-shot v1 runs.

    Returns:
        A header mapping containing the conversation ID, or an empty mapping when
        no conversation ID is available.
    """
    if not conversation_id:
        return {}
    session = str(conversation_id)
    if authoritative_agy and authoritative_epoch:
        magpie_session = f"astrbot-authoritative-v2:{session}:{authoritative_epoch}"
    elif authoritative_agy and authoritative_run_id:
        magpie_session = f"astrbot-authoritative-v1:{session}:{authoritative_run_id}"
    elif authoritative_agy:
        magpie_session = f"astrbot-authoritative-v1:{session}"
    else:
        magpie_session = session
    return {
        CONVERSATION_ID_HEADER: session,
        "x-session-id": session,
        MAGPIE_SESSION_HEADER: magpie_session,
    }
