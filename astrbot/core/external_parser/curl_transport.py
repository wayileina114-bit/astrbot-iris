"""Browser-impersonated httpx AsyncBaseTransport backed by curl_cffi."""

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass

import httpx
from curl_cffi import AsyncCurl, CurlOpt
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException


@dataclass
class _Transfer:
    curl: object = None
    request_task: object = None
    response: object = None
    cleanup: object = None
    timeout: object = None


class _ScopedCurl(AsyncCurl):
    """Track active curl handles per transfer so cancellations cleanly release."""

    def __init__(self, current: ContextVar):
        super().__init__()
        self.current = current
        self.owners = {}

    def add_handle(self, curl):
        future = super().add_handle(curl)
        owner = self.current.get()
        if owner is not None:
            owner.curl = curl
            self.owners[curl] = owner
        return future

    async def pop_curl(self):
        curl = await super().pop_curl()
        owner = self.current.get()
        if owner is not None:
            owner.curl = curl
            self.owners[curl] = owner
        return curl

    def release_curl(self, curl):
        owner = self.owners.pop(curl, None)
        if owner is None or owner.curl is curl:
            super().release_curl(curl)


class _ResponseStream(httpx.AsyncByteStream):
    """Stream curl_cffi chunks through httpx with per-read timeout enforcement."""

    def __init__(self, response, transfer: _Transfer):
        self._response = response
        self.transfer = transfer
        self._closed = False

    async def __aiter__(self):
        iterator = self._response.aiter_content()
        try:
            while True:
                try:
                    chunk = await asyncio.wait_for(
                        iterator.__anext__(), self.transfer.timeout
                    )
                except StopAsyncIteration:
                    break
                if chunk:
                    yield chunk
        except TimeoutError:
            raise httpx.ReadTimeout("Site response timed out") from None
        except RequestException:
            raise httpx.ReadError("Site response was incomplete") from None
        finally:
            await self.aclose()

    async def aclose(self):
        if self._closed:
            return
        self._closed = True
        try:
            await self._response.aclose()
        except Exception:
            pass


class CurlTransport(httpx.AsyncBaseTransport):
    """httpx AsyncBaseTransport delegating to curl_cffi Chrome impersonation."""

    def __init__(self, *, proxy=None, impersonate: str = "chrome131", trust_env=True):
        self._current = ContextVar("parser_curl_request", default=None)
        self._closed = False
        self._closing = None
        self._session = AsyncSession(
            impersonate=impersonate,
            proxy=proxy,
            trust_env=trust_env,
            # An empty libcurl proxy explicitly disables environment proxy lookup.
            curl_options=None if trust_env else {CurlOpt.PROXY: ""},
            async_curl=_ScopedCurl(self._current),
            allow_redirects=False,
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Execute one explicit httpx request without implicit redirects.

        Args:
            request: Actual host source request with explicit site headers and timeout.

        Raises:
            ReadTimeout: The configured source read is inactive past its timeout.
            ReadError: Transport closed or curl_cffi request failed.
        """
        if self._closed:
            raise httpx.ReadError("Site transport is closed")
        transfer = _Transfer(timeout=request.extensions.get("timeout", {}).get("read"))
        token = self._current.set(transfer)
        try:
            body = await request.aread()
            headers = dict(request.headers.items())
            transfer.request_task = asyncio.create_task(
                self._session.request(
                    method=request.method,
                    url=str(request.url),
                    headers=headers,
                    data=body if body else None,
                    stream=True,
                    allow_redirects=False,
                    timeout=transfer.timeout,
                )
            )
            response = await asyncio.wait_for(
                asyncio.shield(transfer.request_task), transfer.timeout
            )
            transfer.response = response
            return httpx.Response(
                status_code=response.status_code,
                headers=list(response.headers.multi_items())
                if hasattr(response.headers, "multi_items")
                else dict(response.headers.items()),
                stream=_ResponseStream(response, transfer),
                request=request,
            )
        except BaseException as error:
            if transfer.request_task is not None and not transfer.request_task.done():
                transfer.request_task.cancel()
                await asyncio.gather(transfer.request_task, return_exceptions=True)
            if isinstance(error, TimeoutError):
                raise httpx.ReadTimeout("Site response headers timed out") from None
            if isinstance(error, RequestException):
                raise httpx.ReadError("Site request failed") from None
            raise
        finally:
            self._current.reset(token)

    async def aclose(self):
        self._closed = True
        if self._closing is None:

            async def close():
                try:
                    await self._session.close()
                except Exception:
                    pass

            self._closing = asyncio.create_task(close())
        await asyncio.shield(self._closing)
