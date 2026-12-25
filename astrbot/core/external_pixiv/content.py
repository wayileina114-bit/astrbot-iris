"""Complete attributed Pixiv artwork records; no download or source owner."""

import copy
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

from .protocol import PixivError


class _Caption(HTMLParser):
    """Retain visible full caption text without executing source markup."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1
        if self.hidden:
            return
        if (
            tag in {"br", "p", "div"}
            and self.parts
            and not self.parts[-1].endswith("\n")
        ):
            self.parts.append("\n")
        if tag == "img":
            self.parts.append(dict(attrs).get("alt") or "")

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.hidden = max(0, self.hidden - 1)
        elif (
            tag in {"p", "div"}
            and not self.hidden
            and self.parts
            and not self.parts[-1].endswith("\n")
        ):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def artwork_record(illust, *, allow_reference=False):
    """Project attributed metadata and ordered original or labeled reference pages.

    Args:
        illust: Original App API artwork object from a detail or search read.
        allow_reference: Permit labeled available variants when originals are absent.

    Returns:
        A host-style source record with stable artwork and author identities, full
        caption text and detached raw metadata. References are labeled and missing
        originals are explicit when allowed. URLs remain private source evidence.

    Raises:
        PixivError: Required identity, caption or image references are absent.
    """
    if not isinstance(illust, dict):
        raise PixivError("pixiv_artwork_invalid")
    user = illust.get("user")
    if not isinstance(user, dict):
        raise PixivError("pixiv_author_missing")
    identity, author_id = illust.get("id"), user.get("id")
    for value in (identity, author_id):
        if (
            type(value) not in {int, str}
            or re.fullmatch(r"[0-9]+", str(value)) is None
            or int(value) <= 0
        ):
            raise PixivError("pixiv_source_identity_missing")
    title, caption, name = illust.get("title"), illust.get("caption"), user.get("name")
    if any(not isinstance(x, str) for x in (title, caption, name)):
        raise PixivError("pixiv_source_text_missing")
    count = illust.get("page_count")
    if type(count) is not int or count <= 0:
        raise PixivError("pixiv_page_count_missing")
    pages = illust.get("meta_pages") or []
    if not isinstance(pages, list):
        raise PixivError("pixiv_pages_missing")
    if count == 1 and not pages:
        single = illust.get("meta_single_page") or {}
        urls = illust.get("image_urls") or {}
        if not isinstance(single, dict) or not isinstance(urls, dict):
            raise PixivError("pixiv_image_reference_missing")
        pages = [
            {
                "image_urls": {
                    **urls,
                    "original": single.get("original_image_url")
                    or urls.get("original"),
                }
            }
        ]
    if len(pages) > count or (len(pages) != count and not allow_reference):
        raise PixivError("pixiv_pages_incomplete")
    original_complete = len(pages) == count
    if allow_reference and not pages:
        urls = illust.get("image_urls")
        pages = [{"image_urls": urls if isinstance(urls, dict) else {}}]
    assets = []
    for index, page in enumerate(pages):
        urls = page.get("image_urls") if isinstance(page, dict) else None
        uri = urls.get("original") if isinstance(urls, dict) else None
        quality = None
        if not uri and allow_reference and isinstance(urls, dict):
            for quality in ("large", "medium"):
                uri = urls.get(quality)
                if uri:
                    break
            original_complete = False
        if not isinstance(uri, str) or not uri:
            if allow_reference:
                original_complete = False
                continue
            raise PixivError("pixiv_image_reference_missing")
        try:
            parsed = urlsplit(uri)
            valid = (
                parsed.scheme in {"https", "http"}
                and parsed.hostname
                and not parsed.username
                and not parsed.password
            )
        except ValueError:
            valid = False
        if not valid:
            raise PixivError("pixiv_image_reference_invalid")
        asset = {"kind": "image", "uri": uri, "page": index}
        if quality:
            asset.update(quality=quality, understanding="reference_not_original")
        assets.append(asset)
    if not assets:
        raise PixivError("pixiv_image_reference_missing")
    text = _Caption()
    text.feed(caption)
    text.close()
    record = {
        "source_id": "pixiv:" + str(identity),
        "repost_id": None,
        "payload": {
            "source_kind": "parsed_post",
            "site": "pixiv",
            "url": "https://www.pixiv.net/artworks/" + str(identity),
            "author": {"platform": "pixiv", "user_id": str(author_id), "name": name},
            "title": title,
            "text": "".join(text.parts).strip(),
            "occurred_at": illust.get("create_date"),
            "assets": assets,
            "original": copy.deepcopy(illust),
        },
    }
    if not original_complete:
        record["payload"]["original_complete"] = False
    return record
