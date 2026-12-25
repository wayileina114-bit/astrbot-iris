"""Complete embedded page data for native HTML-based parser protocols."""

import json
import re
from html.parser import HTMLParser
from urllib.parse import urljoin

import httpx


class PageStateError(ValueError):
    """A bounded technical failure without script content or private locators."""


class EmbeddedPageState(HTMLParser):
    """Read one program-selected state assignment without executing JavaScript."""

    def __init__(self, assignment):
        super().__init__(convert_charrefs=False)
        self.assignment = re.compile(
            r"\s*" + re.escape(assignment) + r"\s*=\s*(.*?)\s*", re.DOTALL
        )
        self.script, self.parts, self.states = False, [], []

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self.script, self.parts = not dict(attrs).get("src"), []

    def handle_data(self, data):
        if self.script:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.script:
            matched = self.assignment.fullmatch("".join(self.parts))
            if matched:
                self.states.append(matched[1])
            self.script, self.parts = False, []

    def document(self):
        """Decode complete structured data while preserving quoted words.

        Returns:
            The sole complete page-state object, retaining original fields.

        Raises:
            PageStateError: State is absent, ambiguous, executable or malformed.
        """
        if len(self.states) != 1:
            raise PageStateError("page_state_unavailable")
        raw = self.states[0].rstrip().removesuffix(";").rstrip()
        raw = re.sub(
            r'"(?:\\.|[^"\\])*"|\bundefined\b',
            lambda match: "null" if match[0] == "undefined" else match[0],
            raw,
        )
        try:
            document = json.loads(raw)
            json.dumps(document, allow_nan=False)
        except (ValueError, TypeError, RecursionError):
            raise PageStateError("page_state_invalid") from None
        if not isinstance(document, dict):
            raise PageStateError("page_state_invalid")
        return document


async def read_page_state(
    client, url, *, target, assignment, headers, credentials, timeout
):
    """Borrow one site client for bounded redirects and complete structured data.

    Args:
        client: Existing parser-owned HTTP client; never closed by this reader.
        url: Private original URL, including required source query parameters.
        target: Program-owned validator returning URL, source ID and cookie scope.
        assignment: Fixed inline data variable selected by the site protocol.
        headers: Explicit site headers; unrelated client credentials are excluded.
        credentials: Immutable current ParserCookies snapshot or None.
        timeout: Retained source HTTP timeout.

    Returns:
        Complete page state and actual final source ID, without public sending.

    Raises:
        PageStateError: Source, redirects, transport or complete data is invalid.
        CancelledError: Cancellation after the borrowed response is closed.
    """
    current, visited, expected = url, set(), None
    for _attempt in range(6):
        try:
            current, identity, use_cookie = target(current)
        except (ValueError, TypeError, AttributeError):
            raise PageStateError("page_target_invalid") from None
        if (
            current in visited
            or expected is not None
            and identity is not None
            and expected != identity
        ):
            raise PageStateError("page_source_identity_changed")
        if identity is not None:
            expected = identity
        visited.add(current)
        actual_headers = httpx.Headers(headers)
        cookie = actual_headers.pop("cookie", None)
        actual_headers.pop("authorization", None)
        if use_cookie and credentials is not None:
            cookie = credentials.header(current)
        request = client.build_request(
            "GET", current, headers=actual_headers, timeout=timeout
        )
        request.headers.pop("cookie", None)
        request.headers.pop("authorization", None)
        if use_cookie and cookie:
            request.headers["Cookie"] = cookie
        try:
            response = await client.send(
                request, stream=True, follow_redirects=False, auth=None
            )
            try:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location:
                        raise PageStateError("page_redirect_invalid")
                    current = urljoin(current, location)
                    continue
                if response.status_code != 200 or identity is None:
                    raise PageStateError("page_unavailable")
                if not any(
                    kind in response.headers.get("content-type", "").lower()
                    for kind in ("text/html", "application/xhtml+xml")
                ):
                    raise PageStateError("page_not_html")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > 16 * 1024 * 1024:
                        raise PageStateError("page_too_large")
                page = body.decode(response.encoding or "utf-8")
            finally:
                await response.aclose()
        except (httpx.HTTPError, UnicodeError, LookupError):
            raise PageStateError("page_transport_error") from None
        state = EmbeddedPageState(assignment)
        try:
            state.feed(page)
            state.close()
        except (ValueError, RecursionError):
            raise PageStateError("page_state_invalid") from None
        return state.document(), identity
    raise PageStateError("page_redirect_limit")










