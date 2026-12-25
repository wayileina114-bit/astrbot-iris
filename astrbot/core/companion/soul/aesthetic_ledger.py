"""Sanitised aesthetic genes, provenance, and explicit-style bypass."""

from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata
from collections.abc import Mapping
from typing import Iterable

from .store import SoulStateStore

_CATEGORIES = ("lighting", "palette", "composition", "mood", "texture", "style")
# All tokens are checked at word boundaries: "cat" must not reject "cat ears".
_NSFW_OR_UNWANTED = {
    "nsfw", "sfw", "rating:g", "rating:s", "rating:q", "rating:e",
    "explicit", "suggestive", "porn", "nude", "nudity", "topless", "bottomless",
    "nipples", "penis", "vagina", "sex", "sexual", "intercourse", "masturbation",
    "rape", "nonconsensual", "lolicon", "shotacon", "shota", "loli", "child",
    "minorgirl", "breasts", "cleavage", "pussy", "cum", "anus", "urethra",
    "genitals", "fetish", "bdsm", "bondage", "crotch", "thighhighs", "pantyshot",
    "upskirt", "no panties", "xxx", "hentai", "underwear",
    "watermark", "signature", "artist name", "artist_name", "copyright", "username",
    "text", "english text", "speech bubble", "logo", "twitter", "pixiv id",
    "comic", "4koma", "tagme", "artist request", "bad id", "bad pixiv id",
    "official art", "game cg", "visual novel", "sample", "web address", "dated",
}
_NON_AESTHETIC_NOISE = {
    "female", "male", "original", "original works", "bluearchive", "blue archive",
    "fgo", "fate grand order", "fate/grand order", "azur lane", "genshin impact",
    "honkai", "arknights", "thighs", "greek foot", "feet", "barefoot", "ahoge",
    "peace sign", "soaked", "swimsuit scarf", "virtual youtuber", "vtuber",
    "hololive", "touhou", "pokemon", "vocaloid", "hatsune miku", "honkai star rail",
    "zenless zone zero", "wuthering waves", "nikke", "girls frontline",
}
_NOISE_TAG_RE = re.compile(r"^(?:c\d{2,3}|windows\d+|comiket\s*\d*|pixiv\s*\d+|r-?18g?)$", re.IGNORECASE)
_CATEGORY_HINTS = {
    "lighting": {"lighting", "light", "backlighting", "rim light", "glowing", "sunlight", "moonlight", "shadow", "neon", "cinematic lighting", "soft lighting", "dramatic lighting", "volumetric lighting"},
    "palette": {"pastel", "monochrome", "color", "colour", "warm colors", "cool colors", "colorful", "limited palette", "earth tones", "neon colors"},
    "composition": {"wide shot", "close-up", "close up", "portrait", "landscape", "profile", "silhouette", "from behind", "from above", "from below", "fisheye", "panorama", "isometric", "dynamic angle", "dutch angle", "rule of thirds"},
    "mood": {"dreamy", "melancholic", "serene", "cozy", "ethereal", "moody", "nostalgic", "whimsical", "romantic", "peaceful", "mysterious", "atmospheric"},
    "texture": {"watercolor", "oil painting", "sketch", "pencil", "ink", "charcoal", "grain", "painterly", "flat color", "lineart", "concept art", "digital media", "traditional media"},
    "style": {"minimalism", "art nouveau", "cyberpunk", "steampunk", "retro", "vintage", "surreal", "impressionist", "vaporwave", "fantasy", "sci-fi", "baroque", "ukiyo-e"},
}


def _valid(token: str) -> bool:
    if not token or len(token) > 100 or token.startswith(("-", "_", "/", "\\")):
        return False
    if re.search(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]", token):
        return False
    if re.search(r"[\x00-\x1f\x7f]", token):
        return False
    # Danbooru-style tags and short English visual phrases only.
    if not re.fullmatch(r"[a-z0-9][a-z0-9 _'()&:!.-]*", token):
        return False
    # Reject malformed/unbalanced parentheses and character-franchise tags like "name (series)".
    if token.count("(") != token.count(")") or "(" in token or ")" in token:
        return False
    # Subject-count/character tags belong to character preservation, not to
    # learned aesthetic genes. Never copy them into the ledger as style DNA.
    if re.search(r"\b\d+(?:girl|boy)s?\b|\b(?:solo|multiple girls|multiple boys)\b", token):
        return False
    if token in _NON_AESTHETIC_NOISE or _NOISE_TAG_RE.match(token):
        return False
    words = token.replace("_", " ").replace(":", " ").split()
    if any(word in _NSFW_OR_UNWANTED for word in words):
        return False
    if token in _NSFW_OR_UNWANTED:
        return False
    if any(token.startswith(prefix) for prefix in ("artist:", "artist ", "by ", "character request", "absolutelyresolute", "official alternate", "alternate language", "translated", "translation request", "commentary request", "source request", "md5 mismatch", "resized")):
        return False
    if token.startswith(("absolutelyresolute", "artist", "character request", "bad_", "bad id", "check translation", "no humans")):
        return False
    return bool(words)


def normalize_tag(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    tag = unicodedata.normalize("NFKC", value).casefold().replace("_", " ").strip()
    tag = re.sub(r"\s+", " ", tag).strip(" .,;|[]{}()")
    if not _valid(tag):
        return None
    return tag


def sanitize_tags(values: Iterable[object] | None) -> list[str]:
    if isinstance(values, str):
        values = re.split(r"[,;\n]+", values)
    result = []
    seen = set()
    for value in values or []:
        # Reject raw wrappers instead of stripping them into apparently safe tags.
        if isinstance(value, str) and re.search(r"[\[\]{}<>]|<[^>]+>|\bby\s+[^\s]+", value, re.I):
            continue
        tag = normalize_tag(value)
        if tag and tag not in seen:
            seen.add(tag)
            result.append(tag)
    return result


def classify_tag(tag: str) -> str:
    normalized = tag.replace("_", " ")
    for category in _CATEGORIES:
        if normalized in _CATEGORY_HINTS[category]:
            return category
    if "light" in normalized or "shadow" in normalized:
        return "lighting"
    if "color" in normalized or "palette" in normalized:
        return "palette"
    if any(word in normalized for word in ("shot", "angle", "portrait", "close")):
        return "composition"
    if any(word in normalized for word in ("painting", "sketch", "lineart", "texture", "grain")):
        return "texture"
    if any(word in normalized for word in ("dream", "mood", "calm", "cozy", "sad", "peace")):
        return "mood"
    return "style"


class AestheticLedgerEngine:
    def __init__(self, store: SoulStateStore):
        self.store = store

    async def candidate_genes(self, *, persona_id: str, source_tags: Iterable[object], source_pid: str = "", now_ts: float | None = None) -> list[str]:
        now = time.time() if now_ts is None else now_ts
        tags = sanitize_tags(source_tags)
        if not tags:
            return []
        def write(conn):
            for tag in tags:
                conn.execute(
                    """INSERT INTO aesthetic_ledger VALUES (?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(persona_id,tag) DO UPDATE SET weight=min(4.0, weight + 0.05 * hit_count),
                    hit_count=min(1000, hit_count + 1), source_pids_json=excluded.source_pids_json,
                    last_seen_ts=excluded.last_seen_ts, suppressed=0""",
                    (persona_id, tag, classify_tag(tag), 1.0, 1, json.dumps([source_pid] if source_pid else []), now, 0, 0, "public_life"),
                )
                row = conn.execute("SELECT source_pids_json FROM aesthetic_ledger WHERE persona_id=? AND tag=?", (persona_id, tag)).fetchone()
                pids = set(json.loads(row[0]))
                if source_pid:
                    pids.add(str(source_pid))
                conn.execute("UPDATE aesthetic_ledger SET source_pids_json=? WHERE persona_id=? AND tag=?", (json.dumps(sorted(pids)[:40]), persona_id, tag))
            from .store import SoulStateStore
            SoulStateStore.prune_expired(conn, now)
        await self.store.run(write)
        return tags

    async def harvest_from_pixiv(self, *, persona_id: str, tags: Iterable[object] = (), now_ts: float | None = None) -> list[str]:
        """Compatibility spelling for harvesting visual tags into candidate genes."""
        return await self.candidate_genes(
            persona_id=persona_id, source_tags=tags, now_ts=now_ts,
        )

    async def evolve_genes(self, *, persona_id: str, generated_sha256: str, injected_tags: Iterable[object], verdict: str = "neutral", note: str = "", job_id: str = "", now_ts: float | None = None, persist_reflection: bool = True) -> dict:
        if verdict not in {"keep", "boost", "dampen", "neutral"}:
            raise ValueError("Invalid aesthetic verdict")
        now = time.time() if now_ts is None else now_ts
        injected = sanitize_tags(injected_tags)
        digest = str(generated_sha256 or "")
        if not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            digest = hashlib.sha256(digest.encode("utf-8")).hexdigest()
        job_id = job_id or f"reflection:{persona_id}:{digest}:{int(now * 1000)}"
        changes = {}
        def write(conn):
            if persist_reflection:
                conn.execute("INSERT INTO aesthetic_reflections VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(job_id) DO NOTHING", (job_id, persona_id, json.dumps(injected), digest, verdict, note[:240], "public_life", now))
            for tag in injected:
                row = conn.execute("SELECT weight FROM aesthetic_ledger WHERE persona_id=? AND tag=? AND scope_tag='public_life'", (persona_id, tag)).fetchone()
                old = float(row[0]) if row else 1.0
                delta = {"boost": 0.20, "keep": 0.05, "dampen": -0.35, "neutral": 0.0}[verdict]
                if old + delta <= 0.15:
                    delta = 0.15 - old
                new = max(0.0, min(4.0, old + delta))
                conn.execute(
                    """INSERT INTO aesthetic_ledger VALUES (?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(persona_id,tag) DO UPDATE SET weight=excluded.weight,
                    last_used_ts=excluded.last_used_ts, suppressed=excluded.suppressed""",
                    (persona_id, tag, classify_tag(tag), new, 1, json.dumps([job_id]), now, now, int(verdict == "dampen" and new <= 0.15), "public_life"),
                )
                changes[tag] = {"before": old, "after": new}
            return changes
        changes = await self.store.run(write)
        return {"job_id": job_id, "verdict": verdict, "generated_sha256": digest, "changes": changes, "persisted": persist_reflection}

    async def prompt_genes(self, *, persona_id: str, scope_tag: str = "public_life", limit: int = 6, owner_pin: str = "", banned_tags: Iterable[object] = ()) -> list[str]:
        if scope_tag != "public_life":
            return []  # never inject into owner-private DMs
        rows = await self.store.list_aesthetic_genes(persona_id)
        now = time.time()
        banned = set(sanitize_tags(banned_tags))
        selected = []
        categories = set()
        # Decay suppresses stale fads even if the retention prune has not run.
        ranked = sorted(rows, key=lambda row: float(row["weight"]) * max(0.0, 1.0 - max(0.0, now - row["last_seen_ts"]) / (120 * 86400)), reverse=True)
        for row in ranked:
            tag = row["tag"]
            if tag in banned or row["category"] in categories:
                continue
            selected.append(tag)
            categories.add(row["category"])
            if len(selected) >= max(1, min(int(limit), 6)):
                break
        pinned = [tag for tag in sanitize_tags([owner_pin]) if tag not in banned]
        return list(dict.fromkeys([*pinned, *selected]))[:6]
