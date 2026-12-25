"""Finite administrator QR login flow for Bilibili parser credentials."""

import asyncio
import html
import io
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from http.cookiejar import CookieJar, DefaultCookiePolicy
from urllib.parse import parse_qs, urlsplit

import httpx
import qrcode
from aiocqhttp.exceptions import Error as OneBotError

from astrbot.core.bilibili_account import CredentialStoreError
from astrbot.core.companion.command_input import prepare_command_input
from astrbot.core.companion.settings import capability_enabled
from astrbot.core.message.components import Image, Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.astr_message_event import bind_outgoing_send_authority
from astrbot.core.platform_state import PlatformSendBlocked

_QR_GENERATE_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
_QR_POLL_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"


class BilibiliLoginError(ValueError):
    """A bounded technical failure during Bilibili QR login without leaking tokens."""


@dataclass(frozen=True)
class LoginReply:
    """Private protocol material, excluded from accidental string diagnostics."""

    data: dict = field(repr=False)
    cookie_headers: tuple[str, ...] = field(repr=False)


class _LoginRequestRedactor(logging.Filter):
    """Remove login query material from diagnostic records, never wire requests."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                value.copy_with(query=None) if isinstance(value, httpx.URL) else value
                for value in record.args
            )
        return True


async def login_request(client, *, key=None) -> LoginReply:
    """Issue one Bilibili passport QR generate or poll request.

    Raises:
        BilibiliLoginError: A timeout, redirect, rejected or invalid response occurs.
    """
    url = _QR_POLL_URL if key else _QR_GENERATE_URL
    params = {"qrcode_key": key} if key else None
    request_logger = logging.getLogger("httpx")
    redactor = _LoginRequestRedactor()
    request_logger.addFilter(redactor)
    try:
        response = await client.get(
            url,
            params=params,
            headers={
                "User-Agent": "Mozilla/5.0",
                "Referer": "https://www.bilibili.com/",
            },
            timeout=15,
        )
        if response.status_code != 200:
            raise BilibiliLoginError("bilibili_login_http_error")
        document = response.json()
        if (
            not isinstance(document, dict)
            or type(document.get("code")) is not int
            or document["code"] != 0
            or not isinstance(document.get("data"), dict)
        ):
            raise BilibiliLoginError("bilibili_login_invalid_response")
        return LoginReply(
            data=document["data"],
            cookie_headers=tuple(response.headers.get_list("set-cookie")),
        )
    except (httpx.HTTPError, ValueError):
        raise BilibiliLoginError("bilibili_login_request_failed") from None
    finally:
        request_logger.removeFilter(redactor)


def _parse_credentials(reply: LoginReply) -> dict[str, str]:
    credentials: dict[str, str] = {}
    allowed = {"SESSDATA", "bili_jct", "DedeUserID", "ac_time_value"}
    query = html.unescape(str(reply.data.get("url") or "")).partition("?")[2]
    for name, values in parse_qs(query).items():
        if name in allowed and values and values[0]:
            credentials[name] = values[0]
    for header in reply.cookie_headers:
        first = header.split(";", 1)[0]
        if "=" in first:
            name, value = first.split("=", 1)
            name = name.strip()
            if name in allowed and value.strip():
                credentials[name] = value.strip()
    if (
        isinstance(reply.data.get("refresh_token"), str)
        and reply.data["refresh_token"].strip()
    ):
        credentials["ac_time_value"] = reply.data["refresh_token"].strip()
    return credentials


def _render_qr_png(url: str) -> bytes:
    qr = qrcode.QRCode(border=2, box_size=8)
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class BilibiliLogin:
    """Coordinate bounded administrator QR login for native Bilibili parsing."""

    def __init__(self, parser):
        self.parser = parser
        self._lock = asyncio.Lock()

    def _current(self, event, settings) -> bool:
        parser = self.parser
        context = parser.context
        configuration = getattr(context, "companion_configuration", {})
        return (
            not parser._closed
            and parser._active
            and event.is_admin()
            and getattr(context, "companion_parser", None) is parser
            and getattr(context, "companion_hooks", None) is parser.hooks
            and parser.hooks.active
            and isinstance(configuration, Mapping)
            and capability_enabled(configuration, "parser")
            and configuration.get("parser") == settings
        )

    async def _authorized(self, event, prepared, settings) -> bool:
        if not self._current(event, settings):
            return False
        try:
            async with self.parser.context.companion._feedback_transaction(
                event, prepared, [], read_only=True
            ):
                pass
        except ValueError:
            return False
        return self._current(event, settings)

    async def run(self, event):
        """Run one finite Bilibili QR login flow for an explicit admin command.

        Returns:
            Only technical saved/expired/timeout/denied/unknown outcomes; private
            credentials never appear in returned metadata.
        """
        event.stop_event()
        if not event.is_admin():
            return {"state": "permission_denied"}
        prepared = await prepare_command_input(self.parser.context, event)
        if prepared is None:
            return {"state": "permission_denied"}
        configuration = getattr(self.parser.context, "companion_configuration", {})
        if not isinstance(configuration.get("parser"), Mapping):
            return {"state": "permission_denied"}
        settings = dict(configuration["parser"])
        options = next(
            (
                item
                for item in settings.get("parsers_template", [])
                if item.get("__template_key") == "bilibili"
                and item.get("enable", True) is True
            ),
            None,
        )
        if options is None or not await self._authorized(event, prepared, settings):
            return {"state": "permission_denied"}
        if self._lock.locked():
            await event.send(
                MessageChain([Plain("已有进行中的 B 站扫码登录，请稍候。")])
            )
            return {"state": "busy"}
        async with self._lock:
            return await self._run(event, prepared, settings, options)

    async def _run(self, event, prepared, settings, options):
        parser = self.parser

        async def before_send():
            if not await self._authorized(event, prepared, settings):
                raise PlatformSendBlocked("Bilibili login authority changed")
            await parser.sources.before_send(event)

        async def send(component):
            try:
                with bind_outgoing_send_authority(before_send):
                    receipt = await event.send(MessageChain([component]))
            except PlatformSendBlocked:
                return None
            except (OneBotError, OSError):
                return False
            if isinstance(receipt, dict) and isinstance(
                receipt.get("message_id"), (str, int)
            ):
                return True
            return True

        proxy = settings.get("proxy") if options.get("use_proxy") else None
        client_key = ("standard", proxy)
        if client_key not in parser._clients:
            parser._clients[client_key] = httpx.AsyncClient(
                transport=parser._transport,
                proxy=proxy,
                follow_redirects=False,
                trust_env=True,
                cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=())),
            )
        client = parser._clients[client_key]
        try:
            expected = await parser.cookies.bilibili_version()
            challenge = (await login_request(client)).data
            key, url = challenge.get("qrcode_key"), challenge.get("url")
            if (
                not isinstance(key, str)
                or not key
                or not isinstance(url, str)
                or urlsplit(url).scheme != "https"
            ):
                raise BilibiliLoginError("bilibili_login_invalid_qr")
            png = await asyncio.to_thread(_render_qr_png, url)
            sent = await send(Image.fromBytes(png))
            if sent is None:
                return {"state": "permission_denied"}
            if not sent:
                return {"state": "unknown"}
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                await asyncio.sleep(3)
                if not await self._authorized(event, prepared, settings):
                    return {"state": "permission_denied"}
                reply = await login_request(client, key=key)
                status = reply.data.get("code")
                if status in {86101, 86090}:
                    continue
                if status == 86038:
                    await send(Plain("B 站登录二维码已过期，请重新触发登录。"))
                    return {"state": "expired"}
                if status == 0:
                    credentials = _parse_credentials(reply)
                    if not credentials.get("SESSDATA"):
                        raise BilibiliLoginError("bilibili_login_missing_sessdata")
                    saved = await parser.cookies.save_bilibili(
                        credentials,
                        expected=expected,
                        guard=lambda: self._current(event, settings),
                    )
                    if not saved:
                        await send(
                            Plain("B 站账号状态已变化，本次扫码未覆盖当前账号。")
                        )
                        return {"state": "permission_denied"}
                    await send(Plain("B 站登录成功，视频解析和音乐功能已同步。"))
                    return {"state": "saved"}
                raise BilibiliLoginError("bilibili_login_unexpected_status")
            await send(Plain("B 站扫码登录超时。"))
            return {"state": "timeout"}
        except PlatformSendBlocked:
            return {"state": "permission_denied"}
        except CredentialStoreError:
            await send(Plain("无法读取或保存 B 站账号，请检查账号存储。"))
            return {"state": "failed"}
        except (BilibiliLoginError, OSError, ValueError):
            await send(Plain("B 站扫码登录失败，请稍后重试。"))
            return {"state": "failed"}
