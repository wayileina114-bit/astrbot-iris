"""Selected native image generation/edit over the original pooled resource client."""

import asyncio
import base64
import copy
import json
import re
from contextlib import aclosing
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from astrbot import logger
from astrbot.core.drawing_settings import ImageRoute
from astrbot.core.utils.image_multipart import ImageForm

_CONTENT_BLOCK_CODES = {
    "content_policy_violation",
    "content_filter",
    "moderation_blocked",
}
# Providers may echo credentials or user data in any field. Log known labels only.
_PUBLIC_ERROR_LABELS = _CONTENT_BLOCK_CODES | {
    "account_deactivated",
    "authentication_error",
    "billing_hard_limit_reached",
    "forbidden",
    "insufficient_quota",
    "insufficient_user_quota",
    "invalid_api_key",
    "invalid_request",
    "invalid_request_error",
    "model_not_found",
    "permission_denied",
    "permission_error",
    "rate_limit_exceeded",
    "server_error",
    "upstream_error",
}


# Only failures proven to precede paid generation may fail over. Timeouts and
# ambiguous gateway/server failures can happen after the upstream accepted POST.
_TRANSIENT_HTTP_STATUSES = {429, 502, 503}
_UPSTREAM_ERROR_DETAIL_MAX_CHARS = 512
_URL_PATTERN = re.compile(r"https?://[^\s\"'<>()\[\]{},;\\]+", re.IGNORECASE)
_BEARER_PATTERN = re.compile(r"(?i)(\bBearer\s+)[^\s\"',;{}\\]+")
_API_KEY_PATTERN = re.compile(
    r"(?i)([\"']?(?:api[_ -]?key|access[_ -]?token|token|secret)[\"']?\s*[:=]\s*[\"']?)"
    r"[^\s\"',;{}\\]+"
)
_SECRET_TOKEN_PATTERN = re.compile(r"(?i)\bsk-[a-z0-9_-]{8,}\b")


def _redact_url(match):
    url = match.group(0)
    try:
        parsed = urlsplit(url)
        if parsed.hostname:
            return f"{parsed.scheme}://{parsed.hostname}/[URL_REDACTED]"
    except ValueError:
        pass
    return "[URL_REDACTED]"


def _scrub_error_text(text):
    if not isinstance(text, str):
        return None
    text = _URL_PATTERN.sub(_redact_url, text)
    text = _BEARER_PATTERN.sub(r"\1[REDACTED]", text)
    text = _API_KEY_PATTERN.sub(r"\1[REDACTED]", text)
    text = _SECRET_TOKEN_PATTERN.sub("[REDACTED]", text)
    return text[:_UPSTREAM_ERROR_DETAIL_MAX_CHARS]


def _upstream_error_detail(raw):
    """Extract a bounded, credential-scrubbed private diagnostic."""
    try:
        data = json.loads(raw)
        upstream = data.get("error") if isinstance(data, dict) else None
        if isinstance(upstream, dict):
            data = upstream.get("message") or upstream.get("detail") or upstream
        text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    except (ValueError, TypeError, UnicodeError):
        try:
            text = bytes(raw).decode("utf-8", errors="replace")
        except Exception:
            return None
    return _scrub_error_text(text)


class DrawingError(RuntimeError):
    """Sanitized original request outcome; usage remains a private actual snapshot."""

    def __init__(self, reason, *, usage=None, http_status=None, detail=None):
        super().__init__(reason)
        self.reason, self.usage = reason, copy.deepcopy(usage)
        self.http_status = http_status
        self.detail = detail
        self.transient = (
            reason == "image_service_unavailable"
            or http_status in _TRANSIENT_HTTP_STATUSES
        )


class DrawingRequestInvalid(ValueError):
    """A proven local preflight rejection before any provider request started."""


class ImageProtocol:
    """Make one actual request without provider/key fallback or separate clients."""

    def __init__(self, images):
        self.images = images

    async def generate(
        self,
        route,
        prompt,
        *,
        count=1,
        seed=None,
        parameters=None,
        references=(),
        authorize=None,
    ):
        """Submit the exact selected image request with complete separate references.

        Args:
            route: Detached original configured image node/model/size and credentials.
            prompt: Complete final image prompt, unchanged by protocol handling.
            count: Explicit requested positive image count.
            seed: Optional actual selected reproducible nonnegative seed.
            parameters: Explicit advanced request fields; cannot replace identity.
            references: Original source-authorized OwnedImage objects, never model paths.
            authorize: Optional trusted final permission after reference preparation.

        Returns:
            Private acknowledged resource descriptors and raw known/unknown usage.
            No complete image or delivery claim is made until resource validation.

        Raises:
            ValueError: Invalid request or changed reference before submission.
            DrawingError: Sanitized charged-request or transport outcome, never retried.
            CancelledError: Original request cancelled after file operations drain.
        """
        if self.images._closed:
            raise RuntimeError("Original image resource owner is closed")
        if (
            not isinstance(route, ImageRoute)
            or route.api_type != "openai_image"
            or not isinstance(prompt, str)
            or not prompt.strip()
            or type(count) is not int
            or count < 1
        ):
            raise DrawingRequestInvalid(
                "An actual selected image route and complete prompt are required"
            )
        if seed is not None and (type(seed) is not int or seed < 0):
            raise DrawingRequestInvalid("Drawing seed is invalid")
        if parameters is not None and not isinstance(parameters, dict):
            raise DrawingRequestInvalid("Drawing parameters are invalid")
        payload = {**copy.deepcopy(route.extra_body), **copy.deepcopy(parameters or {})}
        if set(payload) & {
            "model",
            "prompt",
            "n",
            "size",
            "seed",
            "image",
            "images",
            "image_url",
            "messages",
            "stream",
        } or any(re.fullmatch(r"image_?\d+", key) for key in payload):
            raise DrawingRequestInvalid(
                "Drawing parameters cannot replace identity or reference fields"
            )
        payload.pop("raw", None)
        payload.pop("use_optimizer", None)
        payload.update(model=route.model, prompt=prompt, n=count, size=route.size)
        if route.square_lock:
            payload["aspect_ratio"] = "1:1"
            for key in ("width", "height", "resolution"):
                payload.pop(key, None)
        if seed is not None:
            payload["seed"] = seed
        try:
            json.dumps(payload, allow_nan=False)
        except (ValueError, TypeError) as error:
            raise DrawingRequestInvalid(
                "Drawing parameters are not finite JSON"
            ) from error
        parsed = urlsplit(route.base_url)
        path = parsed.path.rstrip("/")
        explicit_generation = path.endswith("/images/generations")
        if not references and path.endswith("/images/edits"):
            path = path.removesuffix("/images/edits") + "/images/generations"
        elif not path.endswith(("/images/generations", "/images/edits")):
            path += "/images/edits" if references else "/images/generations"
        url = urlunsplit(parsed._replace(path=path))
        headers = httpx.Headers(route.headers)
        headers.setdefault("Authorization", "Bearer " + route.credentials[0])
        references = tuple(references)
        for index, reference in enumerate(references):
            try:
                body, kind, dimensions = await self.images._disk(
                    self.images._read, reference.path, reference.sha256
                )
            except (ValueError, OSError) as error:
                raise DrawingRequestInvalid(
                    "Original reference is unavailable"
                ) from error
            if kind != reference.media_type or dimensions != {
                "width": reference.width,
                "height": reference.height,
            }:
                raise DrawingRequestInvalid("Original reference metadata changed")
            if explicit_generation:
                payload["image" if index == 0 else "image" + str(index + 1)] = (
                    f"data:{kind};base64," + base64.b64encode(body).decode("ascii")
                )
        form = None
        if references and not explicit_generation:
            try:
                form = await self.images._disk(
                    ImageForm, references, payload, self.images._disk
                )
            except (ValueError, OSError) as error:
                raise DrawingRequestInvalid(
                    "Original multipart references are unavailable"
                ) from error
            headers.pop("Content-Type", None)
            headers.update(form.headers)
            kwargs = {"content": form}
        else:
            kwargs = {"json": payload}
        usage = status = None
        diagnostics = {}
        try:
            if authorize is not None and not await authorize():
                raise DrawingRequestInvalid(
                    "Enclosing drawing task changed before submission"
                )
            raw = bytearray()
            async with (
                asyncio.timeout(route.timeout),
                self.images.client.stream(
                    "POST",
                    url,
                    headers=headers,
                    timeout=route.timeout,
                    follow_redirects=False,
                    **kwargs,
                ) as response,
            ):
                status = response.status_code
                async for chunk in response.aiter_bytes():
                    raw.extend(chunk)
                    if len(raw) > 64 * 1024 * 1024:
                        raise DrawingError("image_response_exceeds_budget")
            if status in _TRANSIENT_HTTP_STATUSES:
                # A gateway failure is not a paid/content rejection. Preserve its
                # bounded detail privately and allow failover on the same job.
                raise DrawingError(
                    "image_service_unavailable",
                    http_status=status,
                    detail=_upstream_error_detail(raw),
                )
            try:
                data = json.loads(raw)
            except (ValueError, UnicodeError) as error:
                raise DrawingError("image_response_invalid", http_status=status) from error
            if not isinstance(data, dict):
                raise DrawingError("image_response_invalid", http_status=status)
            usage = data.get("usage") if isinstance(data.get("usage"), dict) else None
            if data.get("error"):
                upstream = data["error"]
                if isinstance(upstream, dict):
                    for field in ("code", "type"):
                        value = upstream.get(field)
                        if value is not None:
                            diagnostics[field] = (
                                value
                                if isinstance(value, str)
                                and value in _PUBLIC_ERROR_LABELS
                                else "unrecognized"
                            )
                raise DrawingError(
                    "content_blocked"
                    if diagnostics.get("code") in _CONTENT_BLOCK_CODES
                    else "image_request_rejected",
                    usage=usage,
                    http_status=status,
                    detail=_upstream_error_detail(raw),
                )
            if not 200 <= status < 300:
                raise DrawingError(
                    "image_request_rejected",
                    usage=usage,
                    http_status=status,
                    detail=_upstream_error_detail(raw),
                )
            resources = data.get("data")
            if not isinstance(resources, list) or not resources:
                raise DrawingError("image_result_unavailable", usage=usage)
            normalized = []
            root = urlunsplit(
                parsed._replace(
                    path=path.rsplit("/images/", 1)[0].removesuffix("/v1") + "/",
                    query="",
                    fragment="",
                )
            )
            for resource in resources:
                if not isinstance(resource, dict):
                    raise DrawingError("image_resource_invalid", usage=usage)
                if isinstance(resource.get("b64_json"), str) and resource["b64_json"]:
                    try:
                        content = base64.b64decode(resource["b64_json"], validate=True)
                    except ValueError as error:
                        raise DrawingError("image_data_invalid", usage=usage) from error
                    if not content:
                        raise DrawingError("image_data_empty", usage=usage)
                    normalized.append({"b64_json": resource["b64_json"]})
                elif isinstance(resource.get("url"), str) and resource["url"]:
                    target = urljoin(root, resource["url"])
                    split = urlsplit(target)
                    if (
                        split.scheme not in {"http", "https"}
                        or not split.hostname
                        or split.username
                        or split.password
                    ):
                        raise DrawingError("image_resource_invalid", usage=usage)
                    normalized.append({"url": target})
                else:
                    raise DrawingError("image_resource_invalid", usage=usage)
            return {"resources": normalized, "usage": copy.deepcopy(usage)}
        except (DrawingError, httpx.HTTPError, TimeoutError) as error:
            reason = (
                error.reason
                if isinstance(error, DrawingError)
                else "image_transport_unknown"
            )
            raw_detail = getattr(error, "detail", None)
            detail = (
                _scrub_error_text(raw_detail)
                if isinstance(raw_detail, str)
                else _upstream_error_detail(raw)
            )
            logger.warning(
                "Image API failure node_id=%s model=%s http_status=%s "
                "error_code=%s error_type=%s summary=%s detail=%s",
                route.node_id,
                route.model,
                status,
                diagnostics.get("code", "none"),
                diagnostics.get("type", "none"),
                reason,
                detail,
            )
            if isinstance(error, DrawingError):
                error.http_status = status
                if error.detail is None:
                    error.detail = detail
                error.transient = error.transient or status in _TRANSIENT_HTTP_STATUSES
                raise
            raise DrawingError(
                reason,
                usage=usage,
                http_status=status,
                detail=detail,
            ) from None
        finally:
            if form is not None:
                async with aclosing(form):
                    pass
