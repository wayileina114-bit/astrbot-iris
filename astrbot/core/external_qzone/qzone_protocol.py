"""Account-bound QQ-space reads without daemon state or implicit cookie authority."""

import asyncio
import base64
import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from urllib.parse import parse_qs, quote, urlsplit

import httpx

from astrbot.core import logger
from astrbot.core.utils.source_image import inspect_image

from .qzone_content import h5_detail_post

DETAIL_COMMENT_PAGE_SIZE = 20


def _valid_upload_token(value) -> bool:
    """Return True when an upload receipt field is a safe non-empty identifier."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return False
    text = str(value).strip()
    return (
        bool(text)
        and text != "0"
        and not any(ch in text for ch in (",", "\t", "\r", "\n"))
    )


def _read_bounded_upload_bytes(path, *, max_bytes: int, expected_sha256=None) -> bytes:
    """Read at most max_bytes + 1 from a regular file and verify stability and digest."""
    before = path.stat()
    if not path.is_file():
        raise ValueError("QQ-space original image is not a regular file")
    if before.st_size > max_bytes:
        raise ValueError("QQ-space original image exceeds upload budget")
    with path.open("rb") as stream:
        body = stream.read(max_bytes + 1)
    if not body:
        raise ValueError("QQ-space original image is empty")
    if len(body) > max_bytes:
        raise ValueError("QQ-space original image exceeds upload budget")
    after = path.stat()
    if (before.st_ino, before.st_size, before.st_mtime_ns) != (
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
    ):
        raise ValueError("QQ-space original image changed while reading")
    if (
        expected_sha256 is not None
        and hashlib.sha256(body).hexdigest() != expected_sha256
    ):
        raise ValueError("QQ-space original image changed before upload")
    return body


class QzoneError(Exception):
    """A sanitized protocol outcome with optional bounded diagnostics."""

    def __init__(self, reason, *, uncertain=False, code=None, diagnostic=None):
        super().__init__(reason)
        self.uncertain = uncertain
        self.code = code
        self.diagnostic = diagnostic


_PRIMARY_RESPONSE_CODES = ("code", "ret", "retcode")
_ERROR_RESPONSE_CODES = ("err", "error")
_RESPONSE_CODES = (*_PRIMARY_RESPONSE_CODES, *_ERROR_RESPONSE_CODES)
_AUTH_ERROR_CODES = frozenset(
    {-3000, "-3000", -10000, "-10000", -4001, "-4001", -3001, "-3001"}
)
_READ_RESPONSE_FIELDS = {"data", "feedpage", "vFeeds", "msglist", "tid", "fid"}
_HTML_CALLBACK = re.compile(
    r"(?:(?:<!doctype\s+html[^>]*>|<html\b[^>]*>)\s*)*"
    r"(?:<head\s*>\s*(?:(?:<meta\b[^>]*>|<title\b[^>]*>[^<]*</title\s*>)\s*)*</head\s*>\s*)?"
    r"(?:<body\b[^>]*>\s*)?"
    r"<script(?:\s+(?:type|charset|language)\s*=\s*(?:'[^']*'|\"[^\"]*\"))*\s*>"
    r"(?P<script>.*?)</script\s*>\s*(?:</body\s*>\s*)?(?:</html\s*>)?",
    re.IGNORECASE | re.DOTALL,
)
# The frame transport binds its callback across one or two document-domain fallbacks.
_HTML_FS_DOMAIN = r"(?:(?:(?:user|h5)\.)?qzone\.)?qq\.com"
_HTML_DOMAIN_STMT = (
    rf"""document\s*\.\s*domain\s*=\s*(?:"{_HTML_FS_DOMAIN}"|'{_HTML_FS_DOMAIN}')\s*;"""
)
_HTML_DOMAIN_PREAMBLE = re.compile(
    rf"^(?:\s*try\s*{{\s*{_HTML_DOMAIN_STMT}\s*}}\s*catch\s*\(\s*[A-Za-z_$][\w$]*\s*\)\s*{{\s*}}\s*;?|\s*{_HTML_DOMAIN_STMT})+",
    re.IGNORECASE,
)
_HTML_FS_BINDING = rf"{_HTML_DOMAIN_STMT}\s*cb\s*=\s*(?:window\s*\.\s*)?frameElement\s*\.\s*callback\s*;"
_HTML_FS_TRY = rf"try\s*{{\s*{_HTML_FS_BINDING}\s*}}\s*catch\s*\(\s*[A-Za-z_$][\w$]*\s*\)\s*{{\s*"
_HTML_FS_PREAMBLE = re.compile(
    rf"var\s+cb\s*;\s*(?:{_HTML_FS_TRY}{_HTML_FS_TRY}{_HTML_FS_BINDING}\s*}}\s*}}|{_HTML_FS_TRY}{_HTML_FS_BINDING}\s*}})",
    re.IGNORECASE,
)
_HTML_FS_CALLBACK = re.compile(
    r"(?:(?:window\s*\.\s*)?frameElement\s*\.\s*callback|cb)\s*\((.*)\)"
    r"|if\s*\(\s*cb\s*\)\s*\{\s*cb\s*\((.*)\)\s*;?\s*\}"
    r"|(?:if\s*\(\s*cb\s*\)|cb\s*&&)\s*cb\s*\((.*)\)"
    r"|try\s*\{\s*cb\s*\((.*)\)\s*;?\s*\}\s*catch\s*\(\s*[A-Za-z_$][\w$]*\s*\)\s*\{\s*\}",
    re.DOTALL,
)
_CALLBACK = re.compile(
    r"(?:[A-Za-z_$][\w$]*\s*\.\s*)*[A-Za-z_$][\w$]*\s*\((.*)\)",
    re.DOTALL,
)
_JS_OBJECT_TOKENS = re.compile(
    r'(?P<double>"(?:[^"\\]|\\.)*")'
    r"|(?P<single>'(?:[^'\\]|\\.)*')"
    r"|(?P<key>[A-Za-z_$][\w$]*)(?=\s*:)"
    r"|(?P<comma>,)(?=\s*[}\]])"
)
_SECRET_MARKER = re.compile(
    r"(?i)\b(?:cookie|set-cookie|authorization|p_skey|skey\d*|pskey|pt4_token|"
    r"p_uin|uin|g_tk\d*|ptcz|p_luin|superkey|[\w-]*"
    r"(?:token|secret|password|session|ticket|api[_-]?key)[\w-]*)\b"
)


def _decode_qzone_response(raw):
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("gb18030")


def _json_token(match):
    token = match[0]
    if match.group("key"):
        return json.dumps(token)
    if match.group("double"):
        return re.sub(
            r"\\x([0-9A-Fa-f]{2})|\\.",
            lambda item: f"\\u00{item[1]}" if item[1] else item[0],
            token,
        )
    if match.group("single"):

        def escape(item):
            if item[1]:
                return f"\\u00{item[1]}"
            if item[0] == r"\'":
                return "'"
            return r"\"" if item[0] == '"' else item[0]

        return '"' + re.sub(r'\\x([0-9A-Fa-f]{2})|\\.|"', escape, token[1:-1]) + '"'
    return "" if match.group("comma") else token


def _invalid_json_constant(_value):
    raise ValueError("Non-JSON QQ-space response value")


def _parse_qzone_response(text):
    padding = "\ufeff \t\r\n;"
    text = text.strip(padding)
    if text.startswith("<!--") or text.endswith("-->"):
        text = re.sub(
            r"^(?:<!--(?:(?!-->).)*-->[\s;]*)+"
            r"|(?:<!--(?:(?!-->).)*-->[\s;]*)+$",
            "",
            text,
            flags=re.DOTALL,
        ).strip(padding)
    if text.startswith("<"):
        wrapper = _HTML_CALLBACK.fullmatch(text)
        if (
            wrapper is None
            or re.search(r"\brefresh\b", text[: wrapper.start("script")], re.IGNORECASE)
            or re.search(r"</script\b", wrapper["script"], re.IGNORECASE)
        ):
            raise ValueError("Invalid QQ-space HTML response")
        script_body = wrapper["script"].strip().removeprefix("<!--")
        script_body = re.sub(r"(?://\s*)?-->$", "", script_body.rstrip())
        text = _HTML_DOMAIN_PREAMBLE.sub("", script_body).strip(padding)
        preamble = _HTML_FS_PREAMBLE.match(text)
        if preamble is not None:
            callback = _HTML_FS_CALLBACK.fullmatch(
                text[preamble.end() :].strip(padding)
            )
            if callback is None:
                raise ValueError("Invalid QQ-space frame callback")
            text = next(payload for payload in callback.groups() if payload is not None)
            text = text.strip()
            if not text.startswith("{"):
                raise ValueError("Missing QQ-space frame response object")
        elif not re.match(
            r"(?:(?:window\.)?(?:frameElement|parent|top)\.|window\.)?_?callback\s*\(",
            text,
            re.I,
        ):
            raise ValueError("Missing QQ-space HTML callback")
    for _ in range(8):
        callback = _CALLBACK.fullmatch(text)
        if callback is None:
            break
        text = callback[1].strip(padding)
    if not text.startswith("{"):
        raise ValueError("Missing QQ-space response object")
    try:
        return json.loads(text, parse_constant=_invalid_json_constant)
    except json.JSONDecodeError:
        return json.loads(
            _JS_OBJECT_TOKENS.sub(_json_token, text),
            parse_constant=_invalid_json_constant,
        )


@dataclass(frozen=True, slots=True)
class QzoneAccount:
    bot_id: str
    cookie: str = field(repr=False)
    token: int = field(repr=False)
    timeout: float = 35
    user_agent: str = "Mozilla/5.0"

    @classmethod
    def bind(
        cls,
        bot_id,
        cookie_text,
        *,
        timeout=35,
        user_agent="Mozilla/5.0",
        authenticated=False,
    ):
        """Bind credentials to their declared account or an authenticated connection.

        Args:
            bot_id: Actual bot account from the owning protocol connection.
            cookie_text: Private cookie object or textual cookie header.
            timeout: Preserved configured request timeout.
            user_agent: Preserved configured client identity.
            authenticated: Cookie was obtained from this account's protocol session.

        Returns:
            An immutable account carrying explicit credentials for each request.

        Raises:
            ValueError: Credentials, account ownership or request settings are invalid.
        """
        bot_id = str(bot_id)
        if not re.fullmatch(r"[1-9][0-9]*", bot_id):
            raise ValueError("QQ-space requires a concrete account")
        if isinstance(cookie_text, str):
            text = cookie_text.strip()
            if text.startswith("{"):
                try:
                    values = json.loads(text)
                except ValueError as error:
                    raise ValueError("Invalid QQ-space credentials") from error
            else:
                text = re.sub(r"^Cookie:\s*", "", text, flags=re.IGNORECASE)
                values = {}
                for item in re.split(r"[;\r\n]+", text):
                    if not item.strip():
                        continue
                    key, separator, value = item.strip().partition("=")
                    if not separator:
                        raise ValueError("Invalid QQ-space credentials")
                    values[key.strip()] = value.strip()
        else:
            values = cookie_text
        if not isinstance(values, dict) or not values:
            raise ValueError("QQ-space credentials are unavailable")
        values = {str(key): str(value) for key, value in values.items()}
        for key, value in values.items():
            if not re.fullmatch(r"[A-Za-z0-9!#$%&'*+\-.^_`|~]+", key) or any(
                ord(char) < 32 or ord(char) > 126 or char == ";" for char in value
            ):
                raise ValueError("Invalid QQ-space credentials")
        owners = []
        for key in ("uin", "p_uin"):
            if key in values:
                raw_owner = values[key].strip()
                if not raw_owner:
                    continue
                value = raw_owner.removeprefix("o")
                if not value.isdecimal() or not int(value):
                    raise ValueError("Invalid QQ-space account binding")
                owners.append(str(int(value)))
        if any(owner != bot_id for owner in owners) or (
            not owners and not authenticated
        ):
            raise ValueError("QQ-space credentials belong to an unverified account")
        secret = next(
            (
                values[key]
                for key in ("p_skey", "skey", "pskey", "skey2")
                if values.get(key)
            ),
            None,
        )
        if secret:
            token = 5381
            for char in secret:
                token += (token << 5) + ord(char)
            token &= 0x7FFFFFFF
        else:
            candidate = next(
                (
                    values[key]
                    for key in ("g_tk", "gtk", "bkn", "csrf_token")
                    if values.get(key)
                ),
                "",
            )
            if not candidate.isdecimal() or int(candidate) > 0x7FFFFFFF:
                raise ValueError("QQ-space session token is unavailable")
            token = int(candidate)
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
            or not isinstance(user_agent, str)
            or not user_agent.strip()
            or any(ord(char) < 32 for char in user_agent)
        ):
            raise ValueError("Invalid QQ-space request settings")
        return cls(
            bot_id,
            "; ".join(f"{key}={value}" for key, value in values.items()),
            token,
            timeout,
            user_agent,
        )


class QzoneProtocol:
    """Read only explicit authors and posts through the account's shared HTTP client."""

    def __init__(self, client, account):
        self.client = client
        self.account = account

    async def detail(self, author_id, fid, *, authorize_fallback=None):
        if (
            not isinstance(fid, str)
            or not fid
            or len(fid) > 256
            or any(ord(char) < 33 for char in fid)
        ):
            raise ValueError("QQ-space requires a concrete post identifier")
        referer = f"https://user.qzone.qq.com/{author_id}/mood/{quote(fid, safe='')}"
        try:
            return await self._request(
                "GET",
                "https://h5.qzone.qq.com/proxy/domain/taotao.qq.com/cgi-bin/emotion_cgi_msgdetail_v6",
                author_id,
                params={
                    "uin": str(author_id),
                    "tid": fid,
                    "num": DETAIL_COMMENT_PAGE_SIZE,
                    "pos": 0,
                    "not_trunc_con": 1,
                    "format": "json",
                },
                referer=referer,
                warn_on_failure=False,
            )
        except QzoneError as error:
            status = (error.diagnostic or {}).get("http_status")
            if authorize_fallback is None or not 500 <= (status or 0) < 600:
                logger.warning(
                    "QQ-space detail GET emotion_cgi_msgdetail_v6 failed: %s (status=%s)",
                    error,
                    status,
                )
                raise
            if not await authorize_fallback():
                raise QzoneError("permission_denied") from None
        fallback_request = {
            "cellid": fid,
            "uin": str(author_id),
            "appid": 311,
            "busi_param": "",
            "format": "json",
            "count": DETAIL_COMMENT_PAGE_SIZE,
            "refresh_type": 31,
            "subid": "",
        }
        for attempt in range(2):
            try:
                response = await self._request(
                    "GET",
                    "https://h5.qzone.qq.com/webapp/json/mqzone_detail/shuoshuo",
                    author_id,
                    params=fallback_request,
                    referer=referer,
                    warn_on_failure=False,
                )
                break
            except QzoneError as error:
                fallback_status = (error.diagnostic or {}).get("http_status")
                if attempt or not 500 <= (fallback_status or 0) < 600:
                    logger.warning(
                        "QQ-space detail GET failed after fallback: %s "
                        "(primary_status=%s, fallback_status=%s)",
                        error,
                        status,
                        fallback_status,
                    )
                    raise
                await asyncio.sleep(0.2)
                if not await authorize_fallback():
                    raise QzoneError("permission_denied") from None
        try:
            return {
                **response,
                "data": h5_detail_post(response, author_id=author_id, fid=fid),
            }
        except ValueError as error:
            body = response.get("data", response) if isinstance(response, dict) else {}
            safe_keys = (
                sorted(
                    str(key)
                    for key in body.keys()
                    if not _SECRET_MARKER.search(str(key))
                )[:20]
                if isinstance(body, dict)
                else []
            )
            logger.warning(
                "QQ-space detail GET fallback returned unusable data: %s (keys=%s)",
                error,
                safe_keys,
            )
            raise

    async def profile(self, author_id, *, offset=0, count=20):
        if (
            type(offset) is not int
            or offset < 0
            or type(count) is not int
            or not 1 <= count <= 100
        ):
            raise ValueError("Invalid QQ-space page bounds")
        return await self._read(
            "https://user.qzone.qq.com/proxy/domain/taotao.qq.com/cgi-bin/emotion_cgi_msglist_v6",
            author_id,
            {
                "uin": str(author_id),
                "hostUin": str(author_id),
                "pos": offset,
                "num": count,
                "replynum": 100,
                "callback": "_preloadCallback",
                "code_version": 1,
                "format": "json",
                "need_comment": 1,
                "need_private_comment": 1,
            },
        )

    async def _read(self, url, author_id, params):
        return await self._request("GET", url, author_id, params=params)

    async def feed_page(self, scope, *, author_id=None, cursor=""):
        """Read one original friend or author feed page without replay or fallback.

        Args:
            scope: Explicit active, self or profile feed route.
            author_id: Actual author for profile, or this bound account for self.
            cursor: Private upstream continuation selected by the source owner.

        Returns:
            The complete original protocol response for source normalization.

        Raises:
            ValueError: The route, account or continuation is invalid.
            QzoneError: The original endpoint cannot supply an authenticated page.
        """
        if (
            scope not in {"active", "self", "profile"}
            or not isinstance(cursor, str)
            or len(cursor) > 65536
            or any(ord(char) < 32 for char in cursor)
        ):
            raise ValueError("Invalid QQ-space feed route or continuation")
        if scope in {"active", "self"}:
            if author_id is not None and str(author_id) != self.account.bot_id:
                raise ValueError("QQ-space account feed cannot select another author")
            author_id = self.account.bot_id
        if scope == "active":
            return await self._read(
                "https://h5.qzone.qq.com/webapp/json/mqzone_feeds/getActiveFeeds",
                author_id,
                {"attach_info": cursor},
            )
        return await self._read(
            "https://mobile.qzone.qq.com/get_feeds",
            author_id,
            {
                "hostuin": str(author_id),
                "res_attach": cursor,
                "res_type": 2,
                "refresh_type": 2,
                "format": "json",
            },
        )

    async def publish(self, text, *, photos=(), sync_weibo=False):
        if (
            not isinstance(text, str)
            or not text.strip()
            and not photos
            or not isinstance(photos, (list, tuple))
            or len(photos) > 9
            or type(sync_weibo) is not bool
        ):
            raise ValueError("QQ-space publishing content is invalid")
        if any(
            not isinstance(photo, dict)
            or not isinstance(photo.get("richval"), str)
            or not photo["richval"]
            for photo in photos
        ):
            raise ValueError("QQ-space photos require complete upload receipts")
        fields = {
            "syn_tweet_verson": "1",
            "paramstr": "1",
            "who": "1",
            "con": text,
            "feedversion": "1",
            "ver": "1",
            "ugc_right": 1,
            "to_sign": 0,
            "hostuin": self.account.bot_id,
            "code_version": "1",
            "richval": "\t".join(photo["richval"] for photo in photos),
            "issyncweibo": int(sync_weibo),
            "format": "json",
            "qzreferrer": f"https://user.qzone.qq.com/{self.account.bot_id}",
        }
        if photos:
            fields.update(
                richtype="1",
                subrichtype="1",
                pic_bo=",".join(str(photo.get("pic_bo", "")) for photo in photos),
                pic_template="",
            )
        return await self._request(
            "POST",
            "https://user.qzone.qq.com/proxy/domain/taotao.qzone.qq.com/cgi-bin/emotion_cgi_publish_v6",
            self.account.bot_id,
            data=fields,
        )

    async def comment(self, author_id, post_id, text, *, private=False):
        if (
            not isinstance(text, str)
            or not text.strip()
            or not isinstance(post_id, str)
            or not post_id
            or type(private) is not bool
        ):
            raise ValueError("QQ-space comment content or target is invalid")
        return await self._request(
            "POST",
            "https://user.qzone.qq.com/proxy/domain/taotao.qzone.qq.com/cgi-bin/emotion_cgi_re_feeds",
            author_id,
            data={
                "topicId": f"{author_id}_{post_id}__1",
                "uin": self.account.bot_id,
                "hostUin": str(author_id),
                "feedsType": 100,
                "inCharset": "utf-8",
                "outCharset": "utf-8",
                "plat": "qzone",
                "source": "ic",
                "platformid": 50,
                "format": "fs",
                "ref": "feeds",
                "content": text,
                "private": int(private),
                "paramstr": "1",
                "isSignIn": "0",
                "richval": "",
                "richtype": "",
                "appid": 311,
                "busi_param": "{}",
                "qzreferrer": f"https://user.qzone.qq.com/{author_id}/mood/{quote(post_id, safe='')}",
            },
        )

    async def reply_comment(
        self, author_id, post_id, comment_id, comment_author_id, content
    ):
        """Reply to an exact root comment through the original H5 endpoint.

        Args:
            author_id: Actual publisher account.
            post_id: Actual published post identity.
            comment_id: Actual selected root comment identity.
            comment_author_id: Author of the selected root comment.
            content: Complete reply text from the explicitly configured generator.

        Returns:
            Original protocol acknowledgment data.
        """
        if (
            not all(
                isinstance(value, str) and value
                for value in (post_id, comment_id, comment_author_id)
            )
            or not comment_author_id.isascii()
            or not comment_author_id.isdigit()
            or not isinstance(content, str)
            or not content.strip()
        ):
            raise ValueError("QQ-space reply content or target is invalid")
        return await self._request(
            "POST",
            "https://h5.qzone.qq.com/proxy/domain/taotao.qzone.qq.com/cgi-bin/emotion_cgi_re_feeds",
            author_id,
            data={
                "topicId": f"{author_id}_{post_id}__1",
                "uin": self.account.bot_id,
                "hostUin": str(author_id),
                "feedsType": 100,
                "inCharset": "utf-8",
                "outCharset": "utf-8",
                "plat": "qzone",
                "source": "ic",
                "platformid": 50,
                "format": "fs",
                "ref": "feeds",
                "content": content,
                "commentId": comment_id,
                "commentUin": comment_author_id,
                "private": 0,
                "paramstr": "1",
                "isSignIn": "0",
                "appid": 311,
                "richval": "",
                "richtype": "",
                "qzreferrer": f"https://user.qzone.qq.com/{author_id}/mood/{quote(post_id, safe='')}",
            },
        )

    async def delete_comment(self, author_id, post_id, comment_id, *, reply_id=""):
        """Submit the original exact comment/reply protocol without retries.

        Args:
            author_id: Actual post owner, not the commenter or current sender.
            post_id: Exact original post ID.
            comment_id: Actual root comment ID.
            reply_id: Optional actual child reply under that root.

        Returns:
            Original API acknowledgment, with transport uncertainty preserved.

        Raises:
            ValueError: A required original target is absent.
            QzoneError: The API rejects or cannot confirm the actual operation.
        """
        if (
            not all(isinstance(value, str) for value in (post_id, comment_id, reply_id))
            or not post_id.strip()
            or not comment_id.strip()
        ):
            raise ValueError("QQ-space comment deletion requires actual identifiers")
        referer = (
            f"https://user.qzone.qq.com/{author_id}/mood/{quote(post_id, safe='')}"
        )
        return await self._request(
            "POST",
            "https://user.qzone.qq.com/proxy/domain/taotao.qzone.qq.com/cgi-bin/"
            + (
                "emotion_cgi_delreply_ugc" if reply_id else "emotion_cgi_delcomment_ugc"
            ),
            author_id,
            referer=referer,
            data={
                "uin": self.account.bot_id,
                "hostUin": str(author_id),
                "topicId": f"{author_id}_{post_id}__1",
                "commentId": comment_id,
                **({"replyId": reply_id} if reply_id else {}),
                "inCharset": "utf-8",
                "outCharset": "utf-8",
                "plat": "qzone",
                "source": "ic",
                "platformid": 50,
                "format": "fs",
                "ref": "feeds",
                "qzreferrer": referer,
            },
        )

    async def delete(self, post_id, *, created_at):
        if (
            not isinstance(post_id, str)
            or not post_id
            or not isinstance(created_at, (int, float))
            or isinstance(created_at, bool)
            or not math.isfinite(created_at)
            or created_at < 0
        ):
            raise ValueError("QQ-space delete target or time is invalid")
        return await self._request(
            "POST",
            "https://h5.qzone.qq.com/proxy/domain/taotao.qzone.qq.com/cgi-bin/emotion_cgi_delete_v6",
            self.account.bot_id,
            data={
                "uin": self.account.bot_id,
                "topicId": f"{self.account.bot_id}_{post_id}__1",
                "feedsType": 0,
                "feedsFlag": 0,
                "feedsKey": post_id,
                "feedsAppid": 311,
                "feedsTime": int(created_at),
                "fupdate": 1,
                "ref": "feeds",
                "format": "json",
                "qzreferrer": f"https://user.qzone.qq.com/{self.account.bot_id}",
            },
        )

    async def like(self, author_id, post_id, *, liked=True):
        if not isinstance(post_id, str) or not post_id or type(liked) is not bool:
            raise ValueError("QQ-space like target is invalid")
        key = f"http://user.qzone.qq.com/{author_id}/mood/{post_id}"
        endpoint = "internal_dolike_app" if liked else "internal_unlike_app"
        return await self._request(
            "POST",
            "https://user.qzone.qq.com/proxy/domain/w.qzone.qq.com/cgi-bin/likes/"
            + endpoint,
            author_id,
            data={
                "unikey": key,
                "curkey": key,
                "appid": 311,
                "opuin": self.account.bot_id,
                "uin": self.account.bot_id,
                "hostuin": str(author_id),
                "fid": post_id,
                "from": 1,
                "typeid": 0,
                "abstime": 0,
                "active": 0,
                "fupdate": 1,
                "opr_type": "like" if liked else "unlike",
                "format": "purejson",
                "qzreferrer": key.replace("http:", "https:"),
            },
        )

    async def upload(self, path, *, expected_sha256=None, authorize=None):
        """Upload one full validated original under its current consumer permission.

        Args:
            path: Complete original selected by the trusted native resource owner.
            expected_sha256: Exact content identity checked before upload.
            authorize: Optional trusted async admission check after file preparation.

        Returns:
            The actual complete private upload acknowledgement.

        Raises:
            ValueError: Original bytes or current consumer permission is unavailable.
            QzoneError: The actual remote upload failed or its outcome is unknown.
        """

        def prepare():
            body = _read_bounded_upload_bytes(
                path,
                max_bytes=32 * 1024 * 1024,
                expected_sha256=expected_sha256,
            )
            media_type, dimensions = inspect_image(body)
            if min(dimensions.values()) < 10:
                raise ValueError("QQ-space original image is too small")
            return base64.b64encode(body).decode("ascii"), media_type, dimensions

        encoded, media_type, dimensions = await asyncio.to_thread(prepare)
        if authorize is not None and not await authorize():
            raise ValueError("QQ-space upload authority changed before submission")
        cookies = dict(
            item.strip().split("=", 1)
            for item in self.account.cookie.split(";")
            if "=" in item
        )
        secret = cookies.get("skey") or cookies.get("p_skey", "")
        data = await self._request(
            "POST",
            "https://up.qzone.qq.com/cgi-bin/upload/cgi_upload_image",
            self.account.bot_id,
            data={
                "filename": path.name,
                "uin": self.account.bot_id,
                "skey": secret,
                "zzpaneluin": self.account.bot_id,
                "p_uin": self.account.bot_id,
                "p_skey": cookies.get("p_skey") or secret,
                "uploadtype": "1",
                "albumtype": "7",
                "exttype": "0",
                "refer": "shuoshuo",
                "output_type": "json",
                "charset": "utf-8",
                "output_charset": "utf-8",
                "upload_hd": "1",
                "hd_width": "2048",
                "hd_height": "10000",
                "hd_quality": "96",
                "base64": "1",
                "picfile": encoded,
                "qzreferrer": f"https://user.qzone.qq.com/{self.account.bot_id}",
            },
        )
        value = data.get("data", data)
        if not isinstance(value, dict) or any(
            not _valid_upload_token(value.get(key))
            for key in ("albumid", "lloc", "sloc")
        ):
            raise QzoneError("qzone_upload_acknowledgement_incomplete", uncertain=True)
        width, height = dimensions["width"], dimensions["height"]
        kind = str(value.get("type") or (1001 if media_type == "image/jpeg" else 1000))
        url = str(value.get("url") or value.get("origin_url") or "")
        albumid = str(value["albumid"]).strip()
        lloc = str(value["lloc"]).strip()
        sloc = str(value["sloc"]).strip()
        return {
            "richval": f",{albumid},{lloc},{sloc},{kind},{height},{width},,{height},{width}",
            "pic_bo": str(
                value.get("pic_bo") or parse_qs(urlsplit(url).query).get("bo", [""])[0]
            ),
            "width": width,
            "height": height,
        }

    async def _request(
        self,
        method,
        url,
        author_id,
        *,
        params=None,
        data=None,
        referer=None,
        origin="https://user.qzone.qq.com",
        csrf=None,
        json_body=None,
        content=None,
        content_type=None,
        timeout=None,
        warn_on_failure=True,
    ):
        author_id = str(author_id)
        if not re.fullmatch(r"[1-9][0-9]*", author_id):
            raise ValueError("QQ-space requires a concrete author account")
        headers = {
            "Cookie": self.account.cookie,
            "User-Agent": self.account.user_agent,
            "Referer": referer or f"https://user.qzone.qq.com/{author_id}",
            "Origin": origin,
        }
        if content_type is not None:
            headers["Content-Type"] = content_type
        raw = bytearray()
        try:
            async with self.client.stream(
                method,
                url,
                params={
                    **(params or {}),
                    "g_tk": self.account.token if csrf is None else csrf,
                },
                data=data,
                json=json_body,
                content=content,
                headers=headers,
                follow_redirects=False,
                timeout=self.account.timeout if timeout is None else timeout,
            ) as response:
                status = response.status_code
                media_type = response.headers.get("content-type", "")
                if not 300 <= status < 400:
                    async for chunk in response.aiter_bytes():
                        if status != 200:
                            raw.extend(chunk[: 2048 - len(raw)])
                            if len(raw) == 2048:
                                break
                        else:
                            raw.extend(chunk)
                            if len(raw) > 8 * 1024 * 1024:
                                raise QzoneError(
                                    "qzone_response_exceeds_budget",
                                    uncertain=method != "GET",
                                )
        except httpx.HTTPError as error:
            raise QzoneError(
                "qzone_transport_error", uncertain=method != "GET"
            ) from error

        def invalid(reason, preview):
            def redact(value, limit):
                for credential in self.account.cookie.split(";"):
                    cookie_key, _, secret = credential.partition("=")
                    secret = secret.strip()
                    if secret and (
                        len(secret) >= 4
                        or _SECRET_MARKER.search(cookie_key.strip())
                    ):
                        value = value.replace(secret, "[redacted]")
                for token in (self.account.token, csrf):
                    if token is not None and len(str(token)) >= 6:
                        value = re.sub(
                            rf"\b{re.escape(str(token))}\b", "[redacted]", value
                        )
                marker = _SECRET_MARKER.search(value)
                if marker:
                    value = value[: marker.start()] + "[redacted]"
                return " ".join(value.split())[:limit]

            diagnostic = {
                "http_status": status,
                "content_type": redact(media_type, 100),
                "preview": redact(preview, 300),
            }
            log = logger.warning if warn_on_failure else logger.debug
            log(
                "QQ-space response error %s for %s %s "
                "(status=%s, content_type=%r, preview=%r)",
                reason,
                method,
                httpx.URL(url).path.rsplit("/", 1)[-1],
                diagnostic["http_status"],
                diagnostic["content_type"],
                diagnostic["preview"],
            )
            return QzoneError(reason, uncertain=method != "GET", diagnostic=diagnostic)

        if 300 <= status < 400:
            raise QzoneError("qzone_authentication_required", uncertain=method != "GET")
        if status != 200:
            try:
                preview = _decode_qzone_response(raw)
            except UnicodeDecodeError:
                preview = raw.decode("gb18030", errors="replace")
            raise invalid("qzone_http_error", preview)

        try:
            text = _decode_qzone_response(raw)
        except UnicodeDecodeError:
            raise invalid(
                "qzone_response_invalid", raw[:2048].decode("gb18030", errors="replace")
            ) from None
        try:
            data = _parse_qzone_response(text)
        except (ValueError, RecursionError):
            raise invalid("qzone_response_invalid", text[:2048]) from None

        def _normalized_code(value):
            if type(value) is int:
                return value
            if isinstance(value, str) and re.fullmatch(r"-?\d{1,12}", value):
                return value
            return None

        primary_codes = [data[key] for key in _PRIMARY_RESPONSE_CODES if key in data]
        if any(
            value is not None and (type(value) not in {int, str} or value == "")
            for value in primary_codes
        ):
            raise invalid("qzone_response_invalid", text[:2048])
        has_zero_primary = any(
            type(value) in {int, str} and value in (0, "0") for value in primary_codes
        )
        error_codes = []
        for key in _ERROR_RESPONSE_CODES:
            if key not in data:
                continue
            value = data[key]
            if value is None:
                error_codes.append(None)
                continue
            if value == "" or value is False or value == {}:
                if has_zero_primary:
                    continue
                raise invalid("qzone_response_invalid", text[:2048])
            if isinstance(value, dict):
                nested = next(
                    (
                        value[nested_key]
                        for nested_key in ("code", "ret", "retcode", "type")
                        if nested_key in value
                        and type(value[nested_key]) in {int, str}
                        and value[nested_key] not in ("", 0, "0")
                    ),
                    None,
                )
                error_codes.append(nested if nested is not None else "error_object")
                continue
            if type(value) not in {int, str}:
                raise invalid("qzone_response_invalid", text[:2048])
            error_codes.append(value)

        codes = [*primary_codes, *error_codes]
        code = next(
            (value for value in codes if value is not None and value not in (0, "0")),
            0,
        )
        subcode = data.get("subcode") if "subcode" in data else None
        if subcode is not None:
            if isinstance(subcode, bool) or type(subcode) not in {int, str}:
                raise invalid("qzone_response_invalid", text[:2048])
            if code == 0 and subcode not in (0, "0", ""):
                code = subcode
        if code == 0 and isinstance(data.get("data"), dict):
            inner = data["data"]
            for nested_key in ("ret", "code", "retcode", "subcode"):
                if nested_key not in inner:
                    continue
                nested_val = inner[nested_key]
                if nested_val in (None, 0, "0", "") or isinstance(nested_val, bool):
                    continue
                if type(nested_val) is int or (
                    isinstance(nested_val, str)
                    and re.fullmatch(r"-?\d{1,12}", nested_val)
                ):
                    code = nested_val
                    break
        if code != 0:
            reason = (
                "qzone_authentication_required"
                if code in _AUTH_ERROR_CODES
                else "qzone_request_rejected"
            )
            normalized_code = _normalized_code(code)
            normalized_subcode = (
                _normalized_code(subcode) if subcode not in (None, 0, "0", "") else None
            )
            diagnostic = {
                "http_status": status,
                **({"code": normalized_code} if normalized_code is not None else {}),
                **(
                    {"subcode": normalized_subcode}
                    if normalized_subcode is not None
                    else {}
                ),
            }
            log = logger.warning if warn_on_failure else logger.debug
            log(
                "QQ-space API rejection %s for %s %s (code=%s, subcode=%s)",
                reason,
                method,
                httpx.URL(url).path.rsplit("/", 1)[-1],
                normalized_code,
                normalized_subcode,
            )
            raise QzoneError(reason, code=normalized_code, diagnostic=diagnostic)
        if any(type(value) in {int, str} and value in (0, "0") for value in codes):
            return data
        if method != "GET" and not codes:
            raise invalid("qzone_acknowledgement_missing", text[:2048])
        if codes or not _READ_RESPONSE_FIELDS.intersection(data):
            raise invalid("qzone_response_invalid", text[:2048])
        return data
