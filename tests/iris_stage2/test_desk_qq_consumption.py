"""Validate authorized desk changes against the final QQ projection."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.agent.message import Message, TextPart
from astrbot.core.companion.history import StaleInjectedEvidenceError
from astrbot.core.provider.entities import ProviderRequest
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi
from tests.iris_stage2.test_detail_contract import call_real_page
from tests.iris_stage2.test_qq_turn import (
    FRIEND_DM,
    FRIEND_SAME_NAME_ID,
    GROUP_WIN,
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    _make_qq_event,
    build_real_qq_runtime,
    seed_real_source,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["B", "C", "D"])
async def test_desk_choice_reaches_only_owner_and_expires(
    tmp_path, monkeypatch, choice
):
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    from tests.iris_stage2.test_autonomy_pipeline import OfflineOneBot

    bot = OfflineOneBot(tmp_path)
    scheduler = bot.attach(companion, time.time, sharing=False)
    monkeypatch.setattr(desk_mri_api, "_desk_directory", lambda: tmp_path / "desk")
    plugin = SimpleNamespace(
        context=companion.context, services=SimpleNamespace(hooks=hooks)
    )
    page = plugin.page_api = CompanionPageApi(plugin)
    monkeypatch.setattr(page, "_life_overview", AsyncMock(return_value={"entries": []}))
    marker = "FINAL_SELECTION_" + choice
    question = "上回最后用的是哪张画来着？"

    async def ask(mid, domain=OWNER_DM, sender=OWNER_ID, account=None):
        ev = _make_qq_event(
            companion.context, domain, message_id=mid, sender_id=sender, text=question
        )
        if account:
            ev.get_self_id = lambda: account
            ev.message_obj.raw_message["self_id"] = account
        await seed_real_source(
            db,
            sources,
            ev,
            mid,
            sender_id=sender,
            text=question,
            occurred_at=time.time(),
        )
        req = ProviderRequest(
            conversation=SimpleNamespace(history="[]", persona_id=PERSONA)
        )
        await hooks.prepare(ev, req)
        ev.set_extra("_companion_conversation_id", domain)
        msgs = [
            Message(
                role="user",
                content=[
                    TextPart(text=question),
                    *[p.model_copy(deep=True) for p in req.extra_user_content_parts],
                ],
            )
        ]
        return ev, msgs

    try:
        code, data = await call_real_page(
            page.page_desk_drop,
            body={
                "kind": "note",
                "title": "画稿改选",
                "text": "书桌改选画" + choice + " " + marker,
                "experience_key": "artwork-night",
            },
        )
        assert code == 201
        oid = data["item"]["id"]
        event, msgs = await ask("first")
        history = companion.history
        first = await history.provider_view(event, msgs)
        assert marker in str(first)
        assert str(first).count(marker) == 1
        reply = Message(
            role="assistant", content=[TextPart(text="DERIVED_CHOICE_" + choice)]
        )
        history.bind_tail(event, [*first, reply], prefix_length=len(first))
        assert reply._source_binding is not None
        assert any(
            ref.namespace == "companion_desk_note"
            for ref in reply._source_binding.external_refs
        )
        other_account, foreign = await ask("different-account", account="102")
        assert marker not in str(await history.provider_view(other_account, foreign))
        for mid, domain, actor in (
            ("group", GROUP_WIN, OWNER_ID),
            ("friend", FRIEND_DM, FRIEND_SAME_NAME_ID),
        ):
            other, body = await ask(mid, domain, actor)
            assert marker not in str(await history.provider_view(other, body))
        if choice == "B":
            from astrbot.core.source_manager import SourceObservation

            await sources.record(
                SourceObservation(sources._scope(event), "first", "revoke")
            )
            event, msgs = await ask("second")
            assert marker in str(await history.provider_view(event, msgs))
        if choice == "D":
            from astrbot.core.db.po import ExternalSourceHead

            # No public switch exposes this grant. Change just the QQ grant
            # at its authority boundary and leave the owner's desk untouched.
            async with db.get_db() as session:
                head = await session.get(
                    ExternalSourceHead,
                    (sources._scope(event), "companion_desk_note", oid),
                )
                assert head is not None and head.allowed
                head.allowed = False
                await session.commit()
            status, visible = await call_real_page(
                page.page_experience_detail, query={"item_id": oid}
            )
            assert status == 200 and marker in str(visible)
        else:
            code, _ = await call_real_page(
                page.page_desk_item_action, body={"id": oid, "action": "dismiss"}
            )
            assert code == 200
        try:
            after = await history.provider_view(event, msgs)
        except StaleInjectedEvidenceError:
            assert await hooks.refresh_stale_injected_context(event)
            after = await history.provider_view(event, msgs)
        assert marker not in str(after)
        assert question in str(after)
        again, fresh = await ask("again")
        replay = await history.provider_view(again, [reply, *fresh])
        assert marker not in str(replay)
        assert "DERIVED_CHOICE_" not in str(replay)
        assert question in str(replay)
        if choice == "D":
            from astrbot.core.companion_hooks import CompanionHooks

            await hooks.close()
            hooks = companion.context.companion_hooks = CompanionHooks(
                companion.context
            )
            restored, context = await ask("reopened")
            assert marker not in str(await history.provider_view(restored, context))
            async with db.get_db() as session:
                denied = await session.get(
                    ExternalSourceHead,
                    (sources._scope(event), "companion_desk_note", oid),
                )
                assert not denied.allowed
    finally:
        await scheduler.close()
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()
