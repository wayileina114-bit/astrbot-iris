"""Original per-window Pixiv rules evaluated in the host source transaction."""

import re
import unicodedata
from collections.abc import Mapping

from sqlmodel import select

from astrbot.core.db.po import Preference

BUILTIN_TERMS = (
    "r18",
    "r-18",
    "r18g",
    "r-18g",
    "nsfw",
    "裸体",
    "全裸",
    "裸露",
    "露出",
    "成人",
    "色情",
    "性交",
    "性爱",
    "性器",
    "乳首",
    "乳房",
    "触手",
    "猎奇",
    "血腥",
    "断肢",
    "肢解",
    "内脏",
    "尸体",
    "腐烂",
    "虐杀",
    "guro",
    "gore",
    "grotesque",
    "グロ",
    "グロテスク",
    "リョナ",
    "猟奇",
    "欠損",
    "切断",
    "内臓",
    "死体",
)


def normalize(value):
    """Apply the original safety term matching normalization."""
    return re.sub(
        r"[\s_\-‐‑‒–—―·・.]+",
        "",
        unicodedata.normalize("NFKC", str(value or "")).casefold(),
    )


def window_policy(config, event):
    """Resolve the original independent window configuration without mutation."""
    content = config.get("content_dedupe")
    content = content if isinstance(content, Mapping) else config
    group = str(event.get_group_id() or "").strip()
    identity = group or str(event.get_sender_id() or "").strip()
    key = "group_id" if group else "user_id"
    name = (
        "group_content_safety_policies" if group else "private_content_safety_policies"
    )
    entries = content.get(name, [])
    if not identity or not isinstance(entries, list):
        return None
    chosen = None
    for item in entries:
        if not isinstance(item, Mapping) or not isinstance(item.get(key), str):
            continue
        if item[key].strip() != identity:
            continue
        if (
            type(item.get("general_only_enabled")) is not bool
            or type(item.get("builtin_terms_enabled")) is not bool
        ):
            continue
        chosen = item
        break
    if chosen is None:
        chosen = {"general_only_enabled": True, "builtin_terms_enabled": True}
    terms, ids = (
        chosen.get("custom_terms", []),
        chosen.get("blacklisted_illust_ids", []),
    )
    terms = terms if isinstance(terms, list) else []
    ids = ids if isinstance(ids, list) else []
    return {
        "general": chosen["general_only_enabled"],
        "builtin": chosen["builtin_terms_enabled"],
        "terms": tuple(
            normalize(x.strip())
            for x in terms
            if isinstance(x, str) and x.strip() and normalize(x)
        ),
        "ids": tuple(
            str(int(x.strip()))
            for x in ids
            if isinstance(x, str) and x.strip().isdigit() and int(x.strip()) > 0
        ),
    }


def permits_artwork(policy, artwork, global_rules=None):
    """Return None for unknown safety state, otherwise apply original detail filters."""
    if policy is None:
        return None
    terms, ids = policy["terms"], policy["ids"]
    if policy["builtin"]:
        if not isinstance(global_rules, Mapping):
            return None
        custom, blacklist = (
            global_rules.get("custom_terms"),
            global_rules.get("blacklisted_illust_ids"),
        )
        if (
            not isinstance(custom, list)
            or not isinstance(blacklist, list)
            or any(not isinstance(x, str) or not normalize(x) for x in custom)
            or any(not isinstance(x, str) or not x for x in blacklist)
        ):
            return None
        terms = tuple(normalize(x) for x in (*BUILTIN_TERMS, *custom))
        ids = tuple(blacklist)
    if artwork is None:
        return True
    if not isinstance(artwork, Mapping):
        return False
    try:
        if policy["general"] and int(artwork.get("x_restrict", 0) or 0) != 0:
            return False
    except (TypeError, ValueError):
        return False
    if any(str(artwork.get(key) or "") in ids for key in ("id", "pid")):
        return False
    values = [
        artwork.get("title") or "",
        artwork.get("caption") or artwork.get("description") or "",
    ]
    tags = artwork.get("tags") or []
    if isinstance(tags, list):
        for tag in tags:
            if isinstance(tag, Mapping):
                values.extend((tag.get("name") or "", tag.get("translated_name") or ""))
    return not any(term in normalize(value) for value in values for term in terms)


class PixivSourcePolicy:
    """Check live rules inside SourceManager's existing source transaction."""

    def __init__(self, service):
        self.service = service

    def __call__(self, event, source, grant):
        """Recheck live configuration after the transaction's complete rule read."""
        return (
            "_pixiv_policy" in grant
            and self.service._live(event, grant)
            and grant["_pixiv_policy"]
            == window_policy(self.service.configuration, event)
        )

    async def in_session(self, session, event, source, grant):
        if not self.service._live(event, grant):
            return False
        policy = window_policy(self.service.configuration, event)
        grant["_pixiv_policy"] = policy
        global_rules = None
        if policy is not None and policy["builtin"]:
            row = (
                await session.execute(
                    select(Preference).where(
                        Preference.scope == "global",
                        Preference.scope_id == "global",
                        Preference.key == "companion_pixiv_safety",
                    )
                )
            ).scalar_one_or_none()
            global_rules = (
                row.value.get("val")
                if row is not None and isinstance(row.value, Mapping)
                else None
            )
        allowed = permits_artwork(
            policy, source.get("payload", {}).get("original"), global_rules
        )
        return (
            bool(allowed)
            and self.service._live(event, grant)
            and policy == window_policy(self.service.configuration, event)
        )
