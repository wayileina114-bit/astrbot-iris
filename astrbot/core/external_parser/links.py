"""Actual native media-source identity, independent of models and transport."""

import re
from dataclasses import dataclass
from html import unescape
from urllib.parse import parse_qs, unquote, urlencode, urlsplit


@dataclass(frozen=True)
class ParserLink:
    """Exact site/part identity; short links remain unresolved until site validation."""

    site: str
    identifier: str
    url: str
    page: int = 1
    short: bool = False
    mode: str = "video"


def parser_card_links(document):
    """Read supported targets from a bounded structured share card."""
    pending = [document]
    links = []
    for _ in range(256):
        if not pending:
            break
        value = pending.pop()
        if isinstance(value, dict):
            targets = ("jumpUrl", "qqdocurl", "url", "shareUrl", "share_url")
            ordered = [value[key] for key in targets if key in value]
            ordered.extend(
                value[key] for key in list(value)[:256] if key not in targets
            )
            pending.extend(reversed(ordered))
        elif isinstance(value, list):
            pending.extend(reversed(value[:256]))
        elif isinstance(value, str) and len(value) <= 8192:
            text = unescape(value)
            if "://" in text:
                links.extend(parser_links(text))
            if text.lower().startswith(("http%3a", "https%3a")):
                links.extend(parser_links(unquote(text)))
    return list(dict.fromkeys(links))


def parser_links(text):
    """Recognize complete supported links while retaining exact requested parts.

    Args:
        text: Actual input text or an explicit card target, never a display name.

    Returns:
        Ordered unique source identities. Tracking parameters do not create a new
        source, and ambiguous part parameters never silently select a different part.
    """
    bare = re.fullmatch(
        r"\s*(?:(bm)(BV[A-Za-z0-9]{10})|(BV[A-Za-z0-9]{10}|av[1-9][0-9]*))(?:\s+([1-9][0-9]*))?\s*",
        text,
    )
    # Douyin aweme IDs are 19 digits; wider numeric ranges match orders/IDs.
    douyin = re.fullmatch(r"\s*(?:aweme_id[=:/\s]+|aweme/)?([0-9]{19})\s*", text)
    candidates = (
        [f"https://www.bilibili.com/video/{bare[2] or bare[3]}?p={bare[4] or '1'}"]
        if bare
        else re.findall(r"(?<![\w/])https?://[^\s<>\"'，。；！？、）】」』]+", text)
    )
    if not bare and douyin:
        candidates = [f"https://www.douyin.com/video/{douyin[1]}"]
    result, seen = [], set()
    for candidate in candidates:
        candidate = candidate.rstrip(".,!?;)]}，。；！？、）】」』")
        try:
            parsed = urlsplit(candidate)
            if parsed.username or parsed.password or parsed.port not in {None, 80, 443}:
                continue
            host = (parsed.hostname or "").lower()
            site, identifier, page, short, canonical, mode = (
                None,
                None,
                1,
                False,
                None,
                "video",
            )
            if bare and candidate.startswith("https://www.bilibili.com/video/"):
                mode = "audio" if bare[1] else "video"
            if host in {"b23.tv", "bili2233.cn"}:
                if not re.fullmatch(r"/[A-Za-z0-9_.-]+/?", parsed.path):
                    continue
                site, identifier, short = "bilibili", parsed.path.strip("/"), True
                canonical = f"https://{host}/{identifier}"
                if parsed.query:
                    canonical += "?" + parsed.query
            elif host in {"bilibili.com", "www.bilibili.com", "m.bilibili.com"}:
                series = re.fullmatch(
                    r"/bangumi/play/((?:ep|ss)[1-9][0-9]*)/?", parsed.path
                )
                opus = re.fullmatch(
                    r"/(?:opus|dynamic)/([1-9][0-9]*)/?", parsed.path
                )
                if series:
                    site, identifier, mode = "bilibili", series[1], "bangumi"
                    canonical = "https://www.bilibili.com/bangumi/play/" + identifier
                elif opus:
                    site, identifier, mode = "bilibili", opus[1], "dynamic"
                    canonical = "https://www.bilibili.com/opus/" + identifier
                else:
                    matched = re.fullmatch(
                        r"/(?:video/)?(BV[A-Za-z0-9]{10}|av[1-9][0-9]*)/?", parsed.path
                    )
                    parts = parse_qs(parsed.query, keep_blank_values=True).get(
                        "p", ["1"]
                    )
                    if (
                        not matched
                        or len(parts) != 1
                        or re.fullmatch(r"[1-9][0-9]*", parts[0]) is None
                    ):
                        continue
                    site, identifier, page = "bilibili", matched[1], int(parts[0])
                    canonical = f"https://www.bilibili.com/video/{identifier}" + (
                        f"?p={page}" if page != 1 else ""
                    )
            elif host == "t.bilibili.com":
                opus = re.fullmatch(r"/([1-9][0-9]*)/?", parsed.path)
                if not opus:
                    continue
                site, identifier, mode = "bilibili", opus[1], "dynamic"
                canonical = "https://www.bilibili.com/opus/" + identifier
            elif host in {"weibo.com", "www.weibo.com", "m.weibo.cn", "weibo.cn"}:
                pattern = (
                    r"/[0-9]+/([A-Za-z0-9]+)/?"
                    if host.endswith("weibo.com")
                    else r"/(?:status|detail)/([A-Za-z0-9]+)/?"
                )
                matched = re.fullmatch(pattern, parsed.path)
                if not matched:
                    continue
                site, identifier = "weibo", matched[1]
                canonical = "https://m.weibo.cn/detail/" + identifier
            elif host in {"xiaohongshu.com", "www.xiaohongshu.com"}:
                matched = re.fullmatch(
                    r"/(explore|discovery/item)/([A-Za-z0-9]+)/?", parsed.path
                )
                query = parse_qs(parsed.query, keep_blank_values=True)
                if not matched or any(
                    len(query.get(key, [])) > 1 for key in ("xsec_token", "xsec_source")
                ):
                    continue
                site, identifier = "xhs", matched[2]
                canonical = f"https://www.xiaohongshu.com/{matched[1]}/{identifier}"
                required = [
                    (key, query[key][0])
                    for key in ("xsec_token", "xsec_source")
                    if key in query
                ]
                if required:
                    canonical += "?" + urlencode(required)
            elif host in {
                "xhslink.com",
                "www.xhslink.com",
                "xhslink.cn",
                "www.xhslink.cn",
            }:
                if (
                    re.fullmatch(
                        r"/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*/?", parsed.path
                    )
                    is None
                ):
                    continue
                site, identifier, short = "xhs", parsed.path.strip("/"), True
                canonical = f"https://{host}/{identifier}"
                if parsed.query:
                    canonical += "?" + parsed.query
            elif (
                host
                in {
                "www.kuaishou.com",
                "kuaishou.com",
                "v.m.chenzhongtech.com",
                "chenzhongtech.com",
                }
                or re.fullmatch(r"[a-z0-9-]+\.m\.chenzhongtech\.com", host) is not None
            ):
                pattern = (
                    r"/short-video/([A-Za-z0-9_-]+)/?"
                    if host.endswith("kuaishou.com")
                    else r"/fw/(?:photo|long-video)/([A-Za-z0-9_-]+)/?"
                )
                matched = re.fullmatch(pattern, parsed.path)
                if not matched:
                    continue
                site, identifier = "kuaishou", matched[1]
                canonical = (
                    f"https://{host}"
                    + (
                        "/short-video/"
                        if host.endswith("kuaishou.com")
                        else "/fw/photo/"
                    )
                    + identifier
                )
                if parsed.query:
                    canonical += "?" + parsed.query
            elif host == "v.kuaishou.com":
                if re.fullmatch(r"/[A-Za-z0-9_.-]+/?", parsed.path) is None:
                    continue
                site, identifier, short = "kuaishou", parsed.path.strip("/"), True
                canonical = f"https://{host}/{identifier}"
                if parsed.query:
                    canonical += "?" + parsed.query
            elif host in {"v.douyin.com", "jx.douyin.com"}:
                if re.fullmatch(r"/[A-Za-z0-9_-]+/?", parsed.path) is None:
                    continue
                site, identifier, short = "douyin", parsed.path.strip("/"), True
                canonical = f"https://{host}/{identifier}/"
            elif host in {
                "douyin.com",
                "www.douyin.com",
                "m.douyin.com",
                "iesdouyin.com",
                "www.iesdouyin.com",
                "jingxuan.douyin.com",
            }:
                if host in {"douyin.com", "www.douyin.com"}:
                    pattern = r"/(video|note)/([0-9]+)/?"
                elif host == "jingxuan.douyin.com":
                    pattern = r"/m/(video|note|slides)/([0-9]+)/?"
                else:
                    pattern = r"/share/(video|note|slides)/([0-9]+)/?"
                matched = re.fullmatch(pattern, parsed.path)
                if matched is None:
                    continue
                site, identifier = "douyin", matched[2]
                canonical = (
                    f"https://www.iesdouyin.com/share/{matched[1]}/{identifier}/"
                )
            elif host in {"www.xiaoheihe.cn", "xiaoheihe.cn", "api.xiaoheihe.cn"}:
                query = parse_qs(parsed.query, keep_blank_values=True)
                post = (
                    re.fullmatch(r"/app/bbs/link/([0-9a-z]+)/?", parsed.path)
                    if host != "api.xiaoheihe.cn"
                    else None
                )
                game = (
                    re.fullmatch(r"/app/topic/game/([a-z]+)/([0-9a-z]+)/?", parsed.path)
                    if host != "api.xiaoheihe.cn"
                    else None
                )
                if post:
                    source_id = post[1]
                    identifier = "bbs:" + source_id
                    canonical = "https://www.xiaoheihe.cn/app/bbs/link/" + source_id
                elif game:
                    identifier = f"game:{game[1]}:{game[2]}"
                    canonical = (
                        f"https://www.xiaoheihe.cn/app/topic/game/{game[1]}/{game[2]}"
                    )
                elif (
                    host == "api.xiaoheihe.cn"
                    and parsed.path.rstrip("/") == "/v3/bbs/app/api/web/share"
                ):
                    ids = query.get("link_id", [])
                    if len(ids) != 1 or not re.fullmatch(r"[0-9a-z]+", ids[0]):
                        continue
                    identifier = "bbs:" + ids[0]
                    canonical = "https://www.xiaoheihe.cn/app/bbs/link/" + ids[0]
                elif (
                    host == "api.xiaoheihe.cn"
                    and parsed.path.rstrip("/") == "/game/share_game_detail"
                ):
                    ids, kinds = query.get("appid", []), query.get("game_type", [])
                    if (
                        len(ids) != 1
                        or len(kinds) != 1
                        or not re.fullmatch(r"[0-9a-z]+", ids[0])
                        or not re.fullmatch(r"[a-z]+", kinds[0])
                    ):
                        continue
                    identifier = f"game:{kinds[0]}:{ids[0]}"
                    canonical = (
                        f"https://www.xiaoheihe.cn/app/topic/game/{kinds[0]}/{ids[0]}"
                    )
                else:
                    continue
                site = "xiaoheihe"
            if identifier is not None and canonical not in seen:
                seen.add(canonical)
                result.append(
                    ParserLink(site, identifier, canonical, page, short, mode)
                )
        except ValueError:
            continue
    return result
