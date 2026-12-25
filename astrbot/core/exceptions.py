from __future__ import annotations

import os
import re
import traceback
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from astrbot.core.provider.entities import TokenUsage


class AstrBotError(Exception):
    """Base exception for all AstrBot errors."""


class ProviderNotFoundError(AstrBotError):
    """Raised when a specified provider is not found."""


class EmptyModelOutputError(AstrBotError):
    """Report a model response with no usable assistant output.

    Args:
        message: Diagnostic details about the empty response.
        usage: Provider-reported token counters, if available.
    """

    def __init__(self, message: str, *, usage: TokenUsage | None = None) -> None:
        super().__init__(message)
        self.usage = usage


class SourceAttachmentUnavailable(ValueError):
    """An authorized source does not hold the requested original attachment."""


class NativeInputRecalled(ValueError):
    """A platform source was recalled before the prepared request could be sent."""


class CompanionPreparationError(ValueError):
    """A companion request failed before its evidence and reply channel were ready."""


class NumericPreparationPermissionChanged(RuntimeError):
    """The host rejected numeric preparation under current source permissions."""


_CREDENTIAL_RE = re.compile(
    r"\b(?:api_key|token|secret|password|authorization)\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
    r"|\bBearer\s+[A-Za-z0-9._~+/=-]+"
    r"|\bsk-[A-Za-z0-9_-]+"
    r"|\bghp_[A-Za-z0-9]+"
    r"|\bAIza[A-Za-z0-9_-]+",
    re.IGNORECASE,
)


def format_safe_exception(
    exc: BaseException, *, max_msg_len: int = 160, max_frames: int = 5
) -> str:
    """Format an exception chain without source text, locals or credentials.

    Args:
        exc: Exception to describe, following cause or context to the root.
        max_msg_len: Maximum number of characters retained from the root message.
        max_frames: Maximum number of root traceback frames to retain.

    Returns:
        A compact chain, root location and redacted root message summary.
    """
    chain = []
    root = exc
    seen = set()
    while id(root) not in seen:
        seen.add(id(root))
        chain.append(type(root).__name__)
        next_exc = root.__cause__ or root.__context__
        if next_exc is None or id(next_exc) in seen:
            break
        root = next_exc
    frames = traceback.extract_tb(root.__traceback__)[-max(0, max_frames) :]
    root_at = [
        f"{os.path.basename(frame.filename)}:{frame.lineno}:{frame.name}"
        for frame in frames
    ]
    message = re.sub(r"\s+", " ", str(root)).strip()
    message = _CREDENTIAL_RE.sub("[REDACTED]", message)[: max(0, max_msg_len)]
    return f"chain=[{' <- '.join(chain)}] root_at=[{', '.join(root_at)}] msg='{message}'"


class ProviderContentBlockedError(AstrBotError):
    """Report an upstream content rejection without retrying other providers.

    Args:
        message: Content-free diagnostic details returned by the provider adapter.
        usage: Actual counters supplied for the rejected request, when available.
    """

    def __init__(self, message: str, *, usage: TokenUsage | None = None) -> None:
        super().__init__(message)
        self.usage = usage


class KnowledgeBaseUploadError(AstrBotError):
    """Raised when knowledge base upload fails with a user-facing message."""

    def __init__(
        self,
        *,
        stage: str,
        user_message: str,
        details: dict | None = None,
    ) -> None:
        super().__init__(user_message)
        self.stage = stage
        self.user_message = user_message
        self.details = details or {}

    def __str__(self) -> str:
        return self.user_message
