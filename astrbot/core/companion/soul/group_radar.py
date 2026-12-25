"""Dual-track public group gossip radar with an owner-private firewall."""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Iterable

from .store import SoulStateStore

_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d[\d ()-]{7,}\d)(?!\d)")
_TOKEN_RE = re.compile(r"(?i)\b(?:bearer\s+\S+|sk-[a-z0-9]{8,}|(?:api[_-]?key|access[_-]?token|token|password|secret)\s*[:=]\s*\S+)")
_URL_RE = re.compile(r"(?i)\b(?:https?://|www\.)\S+")
_VIBE_PATTERNS = (
    ("funny", re.compile(r"(?:哈哈|笑死|草|离谱|抽象|绷不住|逆天|爆笑|lmao|haha|lol)", re.IGNORECASE)),
    ("excited", re.compile(r"(?:好耶|太棒|牛逼|绝了|卧槽|激动|恭喜|赢了|出货|欧皇|中了|开心)", re.IGNORECASE)),
    ("curious", re.compile(r"(?:为什么|怎么回事|求问|好奇|居然|真的假的|请问|研究|发现|[？?]{1,})", re.IGNORECASE)),
    ("cozy", re.compile(r"(?:晚安|早安|好吃|暖和|奶茶|做饭|猫猫|可爱|贴贴|听歌|散步|下雨)", re.IGNORECASE)),
)


def infer_group_vibe(text: str) -> str:
    """Classify a public group snippet into a coarse vibe label without LLM calls."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return "casual"
    for label, pattern in _VIBE_PATTERNS:
        if pattern.search(cleaned):
            return label
    return "casual"


def is_substantive_group_moment(text: str) -> bool:
    """Filter out ultra-short filler replies while preserving meaningful group moments."""
    cleaned = " ".join(str(text or "").split()).strip()
    if not cleaned or cleaned.startswith("/"):
        return False
    core = re.sub(r"[\W_]+", "", cleaned)
    return len(core) >= 6


def scrub_secrets_and_pii(summary: str) -> str:
    text = _TOKEN_RE.sub("[redacted]", _EMAIL_RE.sub("[email redacted]", _PHONE_RE.sub("[phone redacted]", _URL_RE.sub("[link redacted]", str(summary)))))
    return " ".join(text.split())


class GroupRadarFirewall:
    MAX_SUMMARY_CHARS = 200
    MAX_ACTIVE_ITEMS = 5
    TTL_SECONDS = 24 * 3600

    def __init__(self, store: SoulStateStore):
        self.store = store

    async def ingest_group_moment(
        self,
        *,
        persona_id: str,
        is_owner_private: bool,
        scope_kind: str,
        group_id: str,
        group_name: str,
        raw_summary: str,
        vibe_tag: str = "casual",
        source_event_id: str = "",
        source_scope: str = "",
        source_revision: str = "",
        now: float | None = None,
    ) -> bool:
        if is_owner_private or scope_kind != "group" or not group_id or not persona_id:
            return False
        if not isinstance(raw_summary, str):
            return False
        full_clean = scrub_secrets_and_pii(raw_summary).strip()
        if len(full_clean) > self.MAX_SUMMARY_CHARS:
            from ..temporal import extract_salient_excerpt

            clean = extract_salient_excerpt(full_clean, self.MAX_SUMMARY_CHARS).strip()
        else:
            clean = full_clean
        if not clean:
            return False
        now = time.time() if now is None else now
        src_id = str(source_event_id or "").strip()
        src_scope = str(source_scope or "").strip()
        src_rev = str(source_revision or "").strip()
        if src_id:
            # Stable per-event identity so same-ID revisions update in place while distinct IDs never collide.
            hash_key = f"{persona_id}\0{group_id}\0{src_scope}\0{src_id}"
        else:
            hash_key = f"{persona_id}\0{group_id}\0{full_clean}"
        event_hash = hashlib.sha256(hash_key.encode("utf-8")).hexdigest()
        row = (event_hash, persona_id, str(group_id), str(group_name)[:80], clean, str(vibe_tag)[:40], "public_group", 0, now, now + self.TTL_SECONDS)
        def write(conn):
            conn.execute(
                """INSERT INTO group_radar VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(event_hash) DO UPDATE SET
                       source_group_name=excluded.source_group_name,
                       summary_text=excluded.summary_text,
                       vibe_tag=excluded.vibe_tag,
                       consumed_in_dm=0,
                       created_at=excluded.created_at,
                       expires_at=excluded.expires_at""",
                row,
            )
            if src_id and src_scope:
                conn.execute(
                    """INSERT INTO group_radar_sources (
                           event_hash, persona_id, source_scope, source_id, source_revision, created_at
                       ) VALUES (?,?,?,?,?,?)
                       ON CONFLICT(event_hash, source_scope, source_id) DO UPDATE SET
                           source_revision=excluded.source_revision,
                           created_at=excluded.created_at""",
                    (event_hash, persona_id, src_scope, src_id, src_rev, now),
                )
            # Max 5 active fresh rows per persona; global TTL remains 24h.
            conn.execute("DELETE FROM group_radar WHERE rowid IN (SELECT rowid FROM group_radar WHERE persona_id=? AND scope_tag='public_group' AND expires_at>? ORDER BY created_at DESC LIMIT -1 OFFSET ?)", (persona_id, now, self.MAX_ACTIVE_ITEMS))
            from .store import SoulStateStore
            SoulStateStore.prune_expired(conn, now)
            conn.execute(
                "DELETE FROM group_radar_sources WHERE event_hash NOT IN (SELECT event_hash FROM group_radar)"
            )
        await self.store.run(write)
        return True

    async def get_sources_for_hashes(self, event_hashes: Iterable[str]) -> dict[str, list[dict[str, str]]]:
        hashes = [str(h).strip() for h in event_hashes if isinstance(h, str) and h.strip()]
        if not hashes:
            return {}
        placeholders = ",".join("?" for _ in hashes)
        def _read(conn):
            rows = conn.execute(
                f"""SELECT event_hash, source_scope, source_id, source_revision
                    FROM group_radar_sources
                    WHERE event_hash IN ({placeholders})""",
                tuple(hashes),
            ).fetchall()
            out: dict[str, list[dict[str, str]]] = {}
            for r in rows:
                out.setdefault(str(r[0]), []).append(
                    {
                        "scope": str(r[1]),
                        "source_id": str(r[2]),
                        "revision": str(r[3] or ""),
                    }
                )
            return out
        return await self.store.run_readonly(_read)

    async def read_for_dm(self, *, persona_id: str, viewer_is_owner_private: bool, source_group_id: str | None = None, now: float | None = None) -> list[dict]:
        rows = await self.read_for_dm_entries(
            persona_id=persona_id,
            viewer_is_owner_private=viewer_is_owner_private,
            source_group_id=source_group_id,
            now=now,
        )
        for row in rows:
            row.pop("event_hash", None)
        return rows

    async def read_for_dm_entries(
        self,
        *,
        persona_id: str,
        viewer_is_owner_private: bool,
        source_group_id: str | None = None,
        excluded_group_ids: Iterable[str] | None = None,
        limit: int | None = None,
        now: float | None = None,
    ) -> list[dict]:
        if not viewer_is_owner_private or not persona_id:
            return []
        now = time.time() if now is None else now
        excluded = {
            str(gid).strip()
            for gid in (excluded_group_ids or ())
            if str(gid).strip()
        }
        cap = self.MAX_ACTIVE_ITEMS if limit is None else max(1, min(int(limit), self.MAX_ACTIVE_ITEMS))
        fetch_cap = max(cap, self.MAX_ACTIVE_ITEMS)
        rows = await self.store._get(
            "SELECT * FROM group_radar WHERE persona_id=? AND consumed_in_dm=0 AND scope_tag='public_group' AND expires_at>? AND source_group_id<>? ORDER BY created_at DESC LIMIT ?",
            (persona_id, now, source_group_id or "", fetch_cap),
            scope="public_group",
        )
        result = []
        for row in rows:
            if excluded and str(row.get("source_group_id") or "").strip() in excluded:
                continue
            row["summary_text"] = scrub_secrets_and_pii(row["summary_text"])[: self.MAX_SUMMARY_CHARS].strip()
            result.append(row)
            if len(result) >= cap:
                break
        return result

    async def mark_consumed(self, *, persona_id: str, event_hash: str) -> bool:
        return await self.store.run(lambda conn: conn.execute("UPDATE group_radar SET consumed_in_dm=1 WHERE event_hash=? AND persona_id=? AND scope_tag='public_group'", (event_hash, persona_id)).rowcount > 0)

    async def mark_consumed_many(self, *, persona_id: str, event_hashes: Iterable[str]) -> int:
        hashes = [str(item).strip() for item in event_hashes if isinstance(item, str) and item.strip()]
        if not persona_id or not hashes:
            return 0
        placeholders = ",".join("?" for _ in hashes)
        return await self.store.run(
            lambda conn: conn.execute(
                f"UPDATE group_radar SET consumed_in_dm=1 WHERE persona_id=? AND scope_tag='public_group' AND event_hash IN ({placeholders})",
                (persona_id, *hashes),
            ).rowcount
        )
