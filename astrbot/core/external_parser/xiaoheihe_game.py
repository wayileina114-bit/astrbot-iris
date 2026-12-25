"""Pure Xiaoheihe game-topic HTML/Nuxt projection."""

from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
import json
from urllib.parse import urlsplit

from .xiaoheihe_content import _BodyFragment, _normalize_media_uri


class _GamePageReader(HTMLParser):
    """Extract __NUXT_DATA__ JSON payload and scoped game media from HTML."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.media: list[tuple[str, str, str | None]] = []
        self.nuxt_raw: list[str] = []
        self._in_nuxt = False

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        classes = set((values.get("class") or "").split())
        bound = values.get("data-appid") or values.get("data-game-id")
        if tag == "a" and isinstance(values.get("href"), str):
            return
        if tag == "script" and values.get("id") == "__NUXT_DATA__":
            self._in_nuxt = True
            return
        if tag in {"img", "video"} and "avatar" not in classes:
            uri = values.get("data-original") or values.get("src")
            if isinstance(uri, str) and uri.strip():
                self.media.append(("image" if tag == "img" else "video", uri.strip(), bound))

    def handle_endtag(self, tag):
        if tag == "script" and self._in_nuxt:
            self._in_nuxt = False

    def handle_data(self, data):
        if self._in_nuxt:
            self.nuxt_raw.append(data)


def _deref_nuxt(table, node, depth=0):
    if depth > 12:
        return None
    if isinstance(node, int) and 0 <= node < len(table):
        return _deref_nuxt(table, table[node], depth + 1)
    if isinstance(node, list):
        return [_deref_nuxt(table, item, depth + 1) for item in node]
    if isinstance(node, dict):
        return {k: _deref_nuxt(table, v, depth + 1) for k, v in node.items()}
    return node


def extract_game_page(html_text: str, identity: str, game_type: str):
    """Extract the matching game dictionary and fallback media from Nuxt HTML."""
    reader = _GamePageReader()
    reader.feed(html_text or "")
    reader.close()
    raw = "".join(reader.nuxt_raw).strip()
    game = None
    if raw:
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = None
        if isinstance(payload, list):
            for entry in payload:
                if not isinstance(entry, dict):
                    continue
                value = _deref_nuxt(payload, entry, depth=8)
                if not isinstance(value, dict):
                    continue
                if (value.get("name") or value.get("name_en")) and (
                    value.get("appid") is not None or value.get("steam_appid") is not None
                ):
                    if str(value.get("appid")) == identity:
                        game = value
                        break
                    elif game_type == "pc" and str(value.get("steam_appid")) == identity:
                        game = value
                        break
    fallback_media = [
        (kind, uri)
        for kind, uri, bound in reader.media
        if bound is None or str(bound) == str(identity)
    ]
    return game, fallback_media


def project_game_post(
    game: dict,
    identity: str,
    game_type: str,
    *,
    intro_response: dict | None = None,
    page: str | None = None,
    fallback_media: list[tuple[str, str]] | None = None,
):
    """Project a Xiaoheihe game page into a canonical parsed_post record.

    Args:
        game: Structured game object extracted from __NUXT_DATA__.
        identity: Target game identifier.
        game_type: Game platform category (e.g. pc, switch, ps).
        intro_response: Optional game intro API JSON.
        page: Complete original HTML, retained outside the normal model projection.
        fallback_media: Optional HTML-extracted media tuples.
    """
    if not isinstance(game, dict):
        raise ValueError("xiaoheihe_game_unavailable")
    name, english = game.get("name"), game.get("name_en")
    title = str(name or english or f"小黑盒游戏 {identity}")
    if name and english and english != name:
        title = f"{name}（{english}）"
    intro = (
        intro_response.get("result", {})
        if isinstance(intro_response, dict) and intro_response.get("status") == "ok"
        else {}
    )
    fragment = _BodyFragment()
    raw_intro = intro.get("about_the_game") or game.get("about_the_game") or ""
    if isinstance(raw_intro, str) and raw_intro:
        fragment.feed(raw_intro)
        fragment.close()
        fragment.flush()
    lines = ["\n\n".join(value for kind, value in fragment.segments if kind == "text")]
    score = game.get("score")
    count = (game.get("comment_stats") or {}).get("score_comment")
    if score is not None:
        score_line = f"评分：{score}"
        if count:
            score_line += f"（{count} 评价）"
        lines.append(score_line)
    release = intro.get("release_date") or game.get("release_date")
    if isinstance(release, str) and release.strip():
        lines.append(f"发售日期：{release.strip()}")
    for key, label in (("developers", "开发商"), ("publishers", "发行商")):
        companies = intro.get(key, [])
        if isinstance(companies, list):
            names = [
                item["value"].strip()
                for item in companies
                if isinstance(item, dict)
                and isinstance(item.get("value"), str)
                and item["value"].strip()
            ]
            if names:
                lines.append(f"{label}：{'、'.join(names)}")
    prices = game.get("price") or {}
    if isinstance(prices, dict):
        base_price = (
            prices.get("initial")
            if prices.get("initial") is not None
            else prices.get("current")
        )
        price_items = [
            (prices.get("current"), "当前价格"),
            (base_price, "原价"),
            (prices.get("lowest_price"), "史低价格"),
        ]
        rendered_prices = []
        for val, label in price_items:
            if val is not None:
                try:
                    rendered_prices.append(f"{label} ¥{Decimal(str(val)):.2f}")
                except (InvalidOperation, ValueError):
                    continue
        if rendered_prices:
            lines.append(" / ".join(rendered_prices))
    coins = (game.get("heybox_price") or {}).get("cost_coin")
    if coins is not None:
        try:
            lines.append(f"黑盒价格：{Decimal(str(coins))} 盒币")
        except (InvalidOperation, ValueError):
            pass
    candidates: list[tuple[str, str, str]] = []
    for key in ("screenshots", "pics", "images"):
        values = game.get(key, [])
        if isinstance(values, list):
            for value in values:
                if isinstance(value, str):
                    candidates.append(("image", value, key))
                elif isinstance(value, dict):
                    for field in ("url", "image", "src"):
                        if value.get(field):
                            candidates.append(("image", value[field], key))
                            break
    for key in ("image", "cover", "head_image"):
        if game.get(key):
            candidates.insert(0, ("image", game[key], key))
    if game.get("video_url"):
        candidates.append(("video", game["video_url"], "trailer"))
    for kind, uri in fragment.segments:
        if kind == "image":
            candidates.append(("image", uri, "intro"))
    for kind, uri in fallback_media or ():
        candidates.append((kind, uri, "html"))
    assets: list[dict] = []
    seen_uris: set[str] = set()
    for kind, raw_uri, _origin in candidates:
        uri = _normalize_media_uri(raw_uri)
        if uri and uri not in seen_uris:
            parsed = urlsplit(uri)
            if parsed.scheme in {"http", "https"} and parsed.hostname:
                seen_uris.add(uri)
                assets.append({"kind": kind, "uri": uri})
    steam = game.get("steam_appid", identity if game_type == "pc" else None)
    body_text = "\n".join(line for line in lines if line and line.strip())
    return {
        "source_id": f"xiaoheihe:game:{game_type}:{identity}",
        "repost_id": None,
        "payload": {
            "source_kind": "parsed_post",
            "site": "xiaoheihe",
            "url": f"https://www.xiaoheihe.cn/app/topic/game/{game_type}/{identity}",
            "title": title,
            "text": body_text,
            "entity": {
                "kind": "game",
                "game_type": game_type,
                "appid": str(identity),
                "steam_appid": str(steam) if steam is not None else None,
            },
            "author": {
                "platform": "xiaoheihe",
                "user_id": None,
                "name": "小黑盒游戏",
                "identity_state": "unavailable",
            },
            "occurred_at": None,
            "assets": assets,
            "original": {"game": game, "intro": intro_response, "page_len": len(page or "")},
        },
    }
