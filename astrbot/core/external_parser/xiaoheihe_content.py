"""Pure Xiaoheihe source projection, separate from transport and presentation."""

from html.parser import HTMLParser
import json
from urllib.parse import urlsplit, urlunsplit


class _BodyFragment(HTMLParser):
    """Extract ordered text and image segments from Xiaoheihe HTML blocks."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.segments: list[tuple[str, str]] = []
        self._buf: list[str] = []

    def flush(self):
        text = "".join(self._buf).strip()
        self._buf.clear()
        if text:
            self.segments.append(("text", text))

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "br":
            self._buf.append("\n")
        elif tag == "img":
            self.flush()
            uri = values.get("data-original") or values.get("src")
            if isinstance(uri, str) and uri.strip():
                self.segments.append(("image", uri.strip()))

    def handle_endtag(self, tag):
        if tag in {"p", "div", "li"}:
            self._buf.append("\n")

    def handle_data(self, data):
        self._buf.append(data)


def _normalize_media_uri(uri: str, *, use_original_image: bool = False) -> str | None:
    if not isinstance(uri, str) or not uri.strip():
        return None
    cleaned = uri.strip()
    if cleaned.startswith("//"):
        cleaned = "https:" + cleaned
    parsed = urlsplit(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    if use_original_image and parsed.query and "imageMogr2" in parsed.query:
        cleaned = urlunsplit(parsed._replace(query=""))
    return cleaned


def project_link_post(link, *, original=None, use_original_image: bool = False):
    """Project a Xiaoheihe BBS link object into a canonical parsed_post record."""
    if not isinstance(link, dict):
        raise ValueError("xiaoheihe_link_invalid")
    identity = None
    for key in ("linkid", "link_id", "id"):
        if link.get(key) is not None:
            identity = str(link[key])
            break
    if not identity:
        raise ValueError("xiaoheihe_identity_unavailable")
    author = link.get("user") or {}
    author_id = None
    for key in ("userid", "user_id", "id"):
        value = author.get(key)
        if value is not None and not isinstance(value, bool) and str(value):
            author_id = str(value)
            break
    name = author.get("username") or author.get("nickname") or None
    if not isinstance(name, str) or not name:
        name = "小黑盒用户"
    title = link.get("title")
    text = link.get("text", "")
    raw_segments: list[tuple[str, str]] = []
    parsed_blocks = None
    if isinstance(text, str) and text.lstrip().startswith("["):
        try:
            loaded = json.loads(text)
            if isinstance(loaded, list):
                parsed_blocks = loaded
        except ValueError:
            parsed_blocks = None
    if parsed_blocks is not None:
        for block in parsed_blocks:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "img":
                raw_segments.append(("image", block.get("url")))
            elif isinstance(block.get("text"), str):
                fragment = _BodyFragment()
                fragment.feed(block["text"])
                fragment.close()
                fragment.flush()
                raw_segments.extend(fragment.segments)
    elif isinstance(text, str) and text:
        fragment = _BodyFragment()
        fragment.feed(text)
        fragment.close()
        fragment.flush()
        raw_segments.extend(fragment.segments)
    if link.get("has_video"):
        raw_segments.append(("video", link.get("video_url")))
    assets: list[dict] = []
    segments: list[dict] = []
    text_parts: list[str] = []
    for kind, value in raw_segments:
        if kind == "text":
            if isinstance(value, str) and value.strip():
                segments.append({"kind": "text", "text": value.strip()})
                text_parts.append(value.strip())
        elif kind == "image":
            uri = _normalize_media_uri(value, use_original_image=use_original_image)
            if uri:
                pos = len(assets)
                assets.append({"kind": "image", "uri": uri})
                segments.append({"kind": "image", "position": pos})
        elif kind == "video":
            uri = _normalize_media_uri(value, use_original_image=False)
            if uri:
                assets.append({"kind": "video", "uri": uri})
    if not assets and isinstance(link.get("imgs"), list):
        for img_uri in link["imgs"]:
            uri = _normalize_media_uri(img_uri, use_original_image=use_original_image)
            if uri:
                pos = len(assets)
                assets.append({"kind": "image", "uri": uri})
                segments.append({"kind": "image", "position": pos})
    timestamp = link.get("create_at", link.get("create_time"))
    occurred_at = (
        int(timestamp)
        if isinstance(timestamp, int) and not isinstance(timestamp, bool)
        else None
    )
    return {
        "source_id": f"xiaoheihe:{identity}",
        "repost_id": None,
        "payload": {
            "source_kind": "parsed_post",
            "site": "xiaoheihe",
            "url": f"https://www.xiaoheihe.cn/app/bbs/link/{identity}",
            "title": title if isinstance(title, str) and title else None,
            "text": "\n\n".join(text_parts),
            "segments": segments,
            "author": {
                "platform": "xiaoheihe",
                "user_id": author_id,
                "name": name,
                "identity_state": "known" if author_id is not None else "unavailable",
            },
            "occurred_at": occurred_at,
            "assets": assets,
            "original": original if original is not None else link,
        },
    }
