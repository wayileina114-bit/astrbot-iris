"""Desk replay must observe withdrawals even without a file metadata change."""

import json
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import text

from astrbot.core.companion import diary
from astrbot.core.companion.desk_sources import DeskSources, desk_card_version
from astrbot.core.companion.soul.sleep_memory import scope_domain_hash
from astrbot.core.db.po import SourceHead
from astrbot.core.db.sqlite import SQLiteDatabase


@pytest.mark.asyncio
async def test_recheck_hub_ancestry_scope_and_sql_on_every_delivery(
    tmp_path, monkeypatch
):
    domain = '["aiocqhttp","adapter","1","persona","FriendMessage","2"]'
    data = {
        "persona_id": "persona",
        "domain_hash": scope_domain_hash(domain),
        "visibility": "owner_private",
    }
    parent = {
        **data,
        "id": "a",
        "payload": {"text": "synthetic-private"},
        "source_refs": [{"namespace": "qq", "source_id": "msg", "revision": "r1"}],
    }
    child = {
        **data,
        "id": "b",
        "payload": {
            "reply_to": "a",
            "reply_to_version": desk_card_version(parent),
            "text": "reply",
        },
    }
    path = tmp_path / "hub.json"
    path.write_text(
        json.dumps(
            {
                "items": [parent, child],
                "revoked_ids": [{"id": "z"}],
            }
        ),
        encoding="utf-8",
    )
    db = SQLiteDatabase(str(tmp_path / "delivery.db"))
    ctx = SimpleNamespace(
        companion_soul=SimpleNamespace(store=SimpleNamespace(desk_snapshot_path=path))
    )
    checker = DeskSources(ctx)
    reader = Mock(return_value=domain)
    monkeypatch.setattr(checker, "_read_domain", reader)
    parse = Mock(wraps=diary._parse_desk_hub_state)
    monkeypatch.setattr(diary, "_parse_desk_hub_state", parse)
    identity = {"_trace_persona_id": "persona"}
    event = SimpleNamespace(get_extra=identity.get)
    items = {("b", desk_card_version(child))}
    try:
        async with db.get_db() as session:
            session.add(
                SourceHead(
                    scope=diary._domain_scope(domain),
                    source_id="msg",
                    revision="r1",
                )
            )
            await session.commit()
            await session.execute(text("BEGIN"))

            async def visible():
                return await checker.delivery_still_visible(session, event, items)

            assert await visible()
            assert await visible()
            assert parse.call_count == 1
            entry = checker._transaction_cache(session)["delivery_snapshot"]
            assert "synthetic-private" not in repr(entry)
            assert "reply" not in repr(entry)
            assert not await checker.delivery_still_visible(
                session, event, {("b", "wrong-revision")}
            )
            await session.execute(text("UPDATE source_heads SET allowed=0"))
            assert not await visible()
            await session.execute(text("UPDATE source_heads SET allowed=1"))
            assert await visible()
            assert parse.call_count == 1
            await session.rollback()
            await session.execute(text("BEGIN"))
            assert await visible()
            assert parse.call_count == 2
            identity["_trace_persona_id"] = "other"
            assert not await visible()
            identity["_trace_persona_id"] = "persona"
            reader.return_value = domain.replace('"2"', '"3"')
            assert not await visible()
            reader.return_value = domain
            assert await visible()
            original = path.read_bytes()
            stat = path.stat()
            changed = original.replace(b'"z"', b'"a"')
            assert changed != original
            path.write_bytes(changed)
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            assert checker._hub_version(path) == (
                stat.st_dev,
                stat.st_ino,
                stat.st_size,
                stat.st_mtime_ns,
            )
            assert not await visible()
            path.write_bytes(original)
            assert await visible()
            path.write_bytes(b"{")
            assert not await visible()
            path.unlink()
            assert not await visible()
    finally:
        await db.close()
