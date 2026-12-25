"""Cross-channel checks against durable desk and QQ evidence, including reloads."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from astrbot.core.agent.message import Message, TextPart
from astrbot.core.companion.desk_sources import NAMESPACE
from astrbot.core.companion_hooks import CompanionHooks
from astrbot.core.db.po import ExternalSourceHead
from astrbot.core.provider.entities import ProviderRequest
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api as desk
from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi
from tests.iris_stage2.test_autonomy_pipeline import OfflineOneBot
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

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def channels(tmp_path, monkeypatch):
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    loop = OfflineOneBot(tmp_path).attach(companion, time.time, sharing=False)
    monkeypatch.setattr(desk, "_desk_directory", lambda: tmp_path / "desk")
    ctx = companion.context
    plugin = SimpleNamespace(context=ctx, services=SimpleNamespace(hooks=hooks))
    page = plugin.page_api = CompanionPageApi(plugin)
    monkeypatch.setattr(page, "_life_overview", AsyncMock(return_value={"entries": []}))
    generate = AsyncMock(return_value="回条旧版_桂花雨_耳朵")
    ctx.get_using_provider = lambda: SimpleNamespace(text_chat=generate)

    async def drop(text, token=None):
        code, obj = await call_real_page(
            page.page_desk_drop,
            body={
                "kind": "note",
                "title": "桂花画册",
                "text": text,
                "experience_key": "flower",
                "client_receipt_id": token or text.encode().hex()[:70],
            },
        )
        assert code in (200, 201), obj
        return obj["item"]["id"]

    async def ask(
        mid, domain=OWNER_DM, text="那次桂花画册的书桌回条写了什么？后来我改成哪幅了？"
    ):
        sender = FRIEND_SAME_NAME_ID if domain == FRIEND_DM else OWNER_ID
        event = _make_qq_event(
            ctx,
            domain,
            message_id=mid,
            sender_id=sender,
            text=text,
            sender_name="小太阳",
        )
        await seed_real_source(
            db,
            sources,
            event,
            mid,
            sender_id=sender,
            text=text,
            sender_name="小太阳",
            occurred_at=time.time(),
        )
        req = ProviderRequest(
            conversation=SimpleNamespace(history="[]", persona_id=PERSONA)
        )
        await ctx.companion_hooks.prepare(event, req)
        event.set_extra("_companion_conversation_id", domain)
        messages = [
            Message(
                role="user",
                content=[TextPart(text=text), *req.extra_user_content_parts],
            )
        ]
        view = await companion.history.provider_view(event, messages)
        return event, view

    async def deny(event, key):
        async with db.get_db() as session:
            head = await session.get(
                ExternalSourceHead, (sources._scope(event), NAMESPACE, key)
            )
            assert head and head.allowed
            head.allowed = False
            await session.commit()

    try:
        yield SimpleNamespace(
            db=db,
            source=sources,
            companion=companion,
            soul=soul,
            hooks=hooks,
            ctx=ctx,
            page=page,
            generate=generate,
            ask=ask,
            drop=drop,
            deny=deny,
        )
    finally:
        if ctx.companion_hooks is not hooks:
            await ctx.companion_hooks.close()
        await hooks.close()
        await loop.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


async def test_full_pin_capacity_is_not_a_successful_invisible_write(
    channels, monkeypatch
):
    c = channels
    monkeypatch.setattr(desk, "MAX_ITEMS", 2)
    keys = []
    for text in ("座位甲", "座位乙"):
        key = await c.drop(text)
        keys.append(key)
        assert (
            await call_real_page(
                c.page.page_desk_item_action, body={"action": "pin", "id": key}
            )
        )[0] == 200
    before = await c.soul.store.list_desk_inbox(PERSONA)
    for kind in ("note", "photo"):
        code, body = await call_real_page(
            c.page.page_desk_drop,
            body={
                "kind": kind,
                "text": "GHOST",
                "data_base64": "iVBORw0KGgoBAQ==",
                "client_receipt_id": "retry-id",
            },
        )
        assert code == 409 and body["error"] == "desk_full"
    assert await c.soul.store.list_desk_inbox(PERSONA) == before
    assert not list((c.page._hub_paths()[2].directory / "desk_media").glob("*"))
    code, reply = await call_real_page(
        c.page.page_desk_cat_reply, body={"note_id": keys[0]}
    )
    assert code == 409 and reply["error"] == "desk_full"
    assert not c.generate.await_count
    await call_real_page(
        c.page.page_desk_item_action, body={"id": keys[0], "action": "unpin"}
    )
    third = await c.drop("普通项", "retry-id")
    for i in range(4):
        third = await c.drop(f"普通项-{i}")
    assert {item["id"] for item in c.page._hub_paths()[2].load_readonly()["items"]} == {
        third,
        keys[1],
    }


async def test_overlapping_plugin_reload_preserves_one_live_policy(channels):
    c = channels
    await c.drop("换代_蓝")
    old = c.hooks
    newer = c.ctx.companion_hooks = CompanionHooks(c.ctx)
    await old.close()
    assert c.source.external_source_policies.get(NAMESPACE) is newer.desk_sources
    assert "换代_蓝" in str((await c.ask("reload"))[1])
    assert not (await old.desk_sources.issue((await c.ask("old"))[0]))[0]


async def test_single_grant_denial_applies_to_planner_and_new_qq_turns(channels):
    c = channels
    key = await c.drop("保留在桌上")
    other = await c.drop("独立的颜色")
    ev, view = await c.ask("plan-grant")
    assert "保留在桌上" in str(view) and "独立的颜色" in str(view)
    policy = c.hooks.desk_sources
    assert key in await policy.for_planning(OWNER_DM, PERSONA)
    await c.deny(ev, key)
    assert set(await policy.for_planning(OWNER_DM, PERSONA)) == {other}
    assert "保留在桌上" not in str((await c.ask("new"))[1])
    assert "保留在桌上" in str((await call_real_page(c.page.page_desk_state))[1])


@pytest.mark.parametrize("withdraw", ["note", "reply", "grant"])
async def test_desk_reply_keeps_original_target_separate_from_new_version(
    channels, withdraw
):
    c = channels
    first = await c.drop("最初_桂花画册选红色")
    code, saved = await call_real_page(
        c.page.page_desk_cat_reply,
        body={
            "note_id": first,
            "client_request_id": "desk-letter",
        },
    )
    assert code == 201, saved
    letter = saved["item"]["id"]
    second = await c.drop("现在_桂花画册改用米色")
    event, view = await c.ask("v1v2")
    body = str(view)
    assert "现在_桂花画册改用米色" in body
    assert "回条旧版_桂花雨_耳朵" in body and "最初_桂花画册选红色" in body
    assert "desk_reply" in body and first in body and second in body and letter in body
    for d in (FRIEND_DM, GROUP_WIN):
        foreign = str((await c.ask("other", d))[1])
        assert not any(
            s in foreign for s in (first, second, letter, "回条旧版_", "最初_", "现在_")
        )
    if withdraw == "grant":
        await c.deny(event, first)
    else:
        status, _ = await call_real_page(
            c.page.page_desk_item_action,
            body={
                "id": first if withdraw == "note" else letter,
                "action": "dismiss",
            },
        )
        assert status == 200
    await c.hooks.close()
    c.ctx.companion_hooks = CompanionHooks(c.ctx)
    after = str((await c.ask("question-after"))[1])
    assert "回条旧版_" not in after
    assert "现在_桂花画册改用米色" in after
    assert ("最初_桂花画册选红色" in after) == (withdraw == "reply")


async def test_real_timeout_retry_and_coalesced_requests_do_not_duplicate_mood(
    channels, monkeypatch
):
    c = channels
    key = await c.drop("收到了我的便签吗")
    original = c.soul.on_owner_message
    count = AsyncMock(wraps=original)
    monkeypatch.setattr(c.soul, "on_owner_message", count)
    started = asyncio.Event()

    async def hang(**kwargs):
        started.set()
        await asyncio.Event().wait()

    c.generate.side_effect = hang
    monkeypatch.setattr(desk, "DESK_REPLY_TIMEOUT", 0.1)

    async def submit(i):
        return await call_real_page(
            c.page.page_desk_cat_reply,
            body={
                "note_id": key,
                "client_request_id": str(i),
            },
        )

    a = asyncio.create_task(submit(1))
    await asyncio.wait_for(started.wait(), 3)
    b = asyncio.create_task(submit(2))
    for status, body in await asyncio.gather(a, b):
        assert status == 503 and body["retryable"] and body["note_saved"]
    assert c.generate.await_count == 1
    assert count.await_count == 1
    assert [x["id"] for x in c.page._hub_paths()[2].load_readonly()["items"]] == [key]
    c.generate.side_effect = None
    assert (await submit(1))[0] == 201
    assert (await submit(1))[0] == 200
    assert c.generate.await_count == 2 and count.await_count == 1


@pytest.mark.parametrize("phase",["generating","sealed","opened"])
async def test_capsule_cannot_resurrect_a_withdrawn_note(channels,phase):
    c=channels
    from dataclasses import asdict

    from astrbot.core.companion.soul.vitality_events import VitalityEventStore
    from data.plugins.astrbot_plugin_cat_companion.desk_capsules import (
        DeskCapsuleService,
    )
    key=await c.drop("曾经的一封信")
    cache=c.page._hub_paths()[2]
    note=cache.load_readonly()["items"][0]
    scope=note["owner_scope"]
    service=DeskCapsuleService(cache.directory/"desk_capsules.db")
    facts=VitalityEventStore(c.soul.store.db_path).list_facts_in_window(
        PERSONA,start_ts=note["created_at"]-1,end_ts=time.time()+1)
    facts=[asdict(f) for f in facts]
    assert [f["source_ref"] for f in facts]==[key]
    async def revoke():
        code,_=await call_real_page(c.page.page_desk_item_action,body={"id":key,"action":"dismiss"})
        assert code==200
    async def generate(inputs):
        assert inputs[0]["source_id"]=="desk_note:"+key
        if phase=="generating":
            await revoke()
        return "CAPSULE_ORIGINAL_SECRET"
    status,detail=await service.seal_capsule(scope,PERSONA,"letter",eligible_facts=facts,generate_fn=generate)
    assert status==200
    if phase=="generating":
        assert detail["state"]!="sealed" and not service.list_capsules(scope,PERSONA)["envelopes"]
        return
    cid=detail["capsule_id"]
    before=service.list_capsules(scope,PERSONA)
    assert before["sealed_count"]==1 and "CAPSULE_ORIGINAL_SECRET" not in str(before)
    if phase=="opened":
        first=service.open_capsule(scope,PERSONA,cid)
        assert "CAPSULE_ORIGINAL_SECRET" in str(first)
        assert first==service.open_capsule(scope,PERSONA,cid,now_ts=time.time()-3600)
    await revoke()
    service=DeskCapsuleService(service.db_path)
    assert service.open_capsule(scope,PERSONA,cid)[0]==404
    assert not service.list_capsules(scope,PERSONA)["envelopes"]
    assert not c.page._read_experience_capsules_readonly(service.db_path,scope,PERSONA,time.time())


async def test_desk_sources_multi_hop_reply_chain_and_cycle_guard(channels):
    """Multi-hop cat_reply -> cat_reply chains resolve cleanly while cycles are blocked safely."""
    from astrbot.core.companion.desk_sources import desk_audience, desk_card_version

    c = channels
    root_id = await c.drop("多跳书桌测试_星图原稿")
    code, saved = await call_real_page(
        c.page.page_desk_cat_reply,
        body={"note_id": root_id, "client_request_id": "hop-1"},
    )
    assert code == 201, saved
    hop1_id = saved["item"]["id"]

    cache = c.page._hub_paths()[2]
    state = cache.load()
    hop1_card = next(it for it in state["items"] if it["id"] == hop1_id)
    owner_scope = hop1_card["owner_scope"]
    domain_hash = hop1_card["domain_hash"]
    audience = desk_audience(c.ctx)

    hop2_id = "aa11bb22cc33dd44ee55ff66"
    hop2_payload = {
        "title": "猫猫的二次回条",
        "text": "HOP2_MULTIHOP_REPLY_OK",
        "reply_source": "llm",
        "reply_to": hop1_id,
        "reply_to_version": desk_card_version(hop1_card),
    }
    hop2_card = {
        "id": hop2_id,
        "persona_id": PERSONA,
        "owner_scope": owner_scope,
        "domain_hash": domain_hash,
        "visibility": "owner_private",
        "kind": "cat_reply",
        "sender": "companion",
        "reply_source": "llm",
        "payload": hop2_payload,
        "created_at": time.time() + 1,
    }

    # Inject a synthetic 2-node cycle cyc_a <-> cyc_b to verify cycle guard terminates cleanly
    cyc_a_id = "1111aaaa2222bbbb3333cccc"
    cyc_b_id = "4444dddd5555eeee6666ffff"
    cyc_a_payload = {
        "title": "循环A",
        "text": "CYCLE_A_FORBIDDEN",
        "reply_source": "llm",
        "reply_to": cyc_b_id,
        "reply_to_version": "v-b",
    }
    cyc_b_payload = {
        "title": "循环B",
        "text": "CYCLE_B_FORBIDDEN",
        "reply_source": "llm",
        "reply_to": cyc_a_id,
        "reply_to_version": "v-a",
    }
    for cid, pl in ((cyc_a_id, cyc_a_payload), (cyc_b_id, cyc_b_payload)):
        state["items"].append(
            {
                "id": cid,
                "persona_id": PERSONA,
                "owner_scope": owner_scope,
                "domain_hash": domain_hash,
                "visibility": "owner_private",
                "kind": "cat_reply",
                "sender": "companion",
                "reply_source": "llm",
                "payload": pl,
                "created_at": time.time() - 5,
            }
        )
    state["items"].append(hop2_card)
    cache.save(state)
    for cid, pl in (
        (hop2_id, hop2_payload),
        (cyc_a_id, cyc_a_payload),
        (cyc_b_id, cyc_b_payload),
    ):
        await c.soul.store.add_desk_inbox(
            cid,
            PERSONA,
            sender_role="companion",
            kind="cat_reply",
            content={**pl, "_desk_audience": audience, "_desk_domain": domain_hash},
        )

    rows = await c.hooks.desk_sources.for_domain(OWNER_DM, PERSONA, with_replies=True)
    assert hop1_id in rows and hop2_id in rows
    assert cyc_a_id not in rows and cyc_b_id not in rows
    dep_ids = [d["source_id"] for d in rows[hop2_id][0]["dependencies"]]
    assert dep_ids[:2] == [hop1_id, root_id]

    _, view = await c.ask("hop-check", text="你在书桌回条写了什么？星图原稿怎么样？")
    body = str(view)
    assert "HOP2_MULTIHOP_REPLY_OK" in body
    assert "CYCLE_A_FORBIDDEN" not in body and "CYCLE_B_FORBIDDEN" not in body


async def test_desk_sources_candidate_ranking_and_bounded_dep_chains(channels):
    """#85: Explicitly queried V1 note is not crowded out by 2 newer unrelated cards with replies;
    a cat_reply with >8 dependencies slices cleanly to top-8 nearest deps instead of dropping."""
    from astrbot.core.companion.desk_sources import desk_audience, desk_card_version

    c = channels
    v1_id = await c.drop("蓝宝石手稿V1初版_TARGET_V1")
    await asyncio.sleep(0.02)
    unrelated_1 = await c.drop("晚饭煮番茄鸡蛋面_UNREL_1")
    await call_real_page(
        c.page.page_desk_cat_reply,
        body={"note_id": unrelated_1, "client_request_id": "unrel-1"},
    )
    await asyncio.sleep(0.02)
    unrelated_2 = await c.drop("周末去超市买猫砂_UNREL_2")
    await call_real_page(
        c.page.page_desk_cat_reply,
        body={"note_id": unrelated_2, "client_request_id": "unrel-2"},
    )

    _, view = await c.ask(
        "query-v1",
        text="你在书桌上有没有看到蓝宝石手稿V1初版？回条怎么说？",
    )
    body = str(view)
    assert "TARGET_V1" in body and v1_id in body

    # Bounded dependency chain (>8 deps): create 10 notes + 1 cat_reply referencing all 10
    extra_ids = []
    for idx in range(9):
        extra_ids.append(await c.drop(f"背景卡片_{idx}", token=f"bg-note-{idx}"))
    target_id = await c.drop("深链目标便签_DEEP_TARGET", token="deep-target")
    cache = c.page._hub_paths()[2]
    state = cache.load()
    by_id = {it["id"]: it for it in state["items"]}
    target_card = by_id[target_id]
    owner_scope = target_card["owner_scope"]
    domain_hash = target_card["domain_hash"]
    audience = desk_audience(c.ctx)

    deep_reply_id = "999988887777666655554444"
    deep_payload = {
        "title": "深链回条",
        "text": "DEEP_DEP_REPLY_PRESERVED",
        "reply_source": "llm",
        "reply_to": target_id,
        "reply_to_version": desk_card_version(target_card),
    }
    state["items"].append(
        {
            "id": deep_reply_id,
            "persona_id": PERSONA,
            "owner_scope": owner_scope,
            "domain_hash": domain_hash,
            "visibility": "owner_private",
            "kind": "cat_reply",
            "sender": "companion",
            "reply_source": "llm",
            "payload": deep_payload,
            "source_refs": [
                {
                    "source_id": eid,
                    "revision": desk_card_version(by_id[eid]),
                    "source_kind": "desk_context",
                }
                for eid in extra_ids
            ],
            "created_at": time.time() + 1,
        }
    )
    cache.save(state)
    await c.soul.store.add_desk_inbox(
        deep_reply_id,
        PERSONA,
        sender_role="companion",
        kind="cat_reply",
        content={**deep_payload, "_desk_audience": audience, "_desk_domain": domain_hash},
    )

    _, deep_view = await c.ask(
        "query-deep", text="深链目标便签的书桌回条写了什么？"
    )
    assert "DEEP_DEP_REPLY_PRESERVED" in str(deep_view)


async def test_desk_sources_structured_qq_refs_revoke_fail_closed(channels):
    """Structured QQ source_refs on desk notes are preserved and revoked fail-closed."""
    from astrbot.core.db.po import SourceHead

    c = channels
    ev_seed = _make_qq_event(
        c.ctx, OWNER_DM, message_id="m_qq_ref_1", sender_id=OWNER_ID, text="原画附图"
    )
    await seed_real_source(
        c.db,
        c.source,
        ev_seed,
        "m_qq_ref_1",
        sender_id=OWNER_ID,
        text="原画附图",
        assets=[{"kind": "image", "position": 1}],
        occurred_at=time.time() - 30,
    )
    orig = await c.source.read(ev_seed, "m_qq_ref_1")
    assert orig["state"] == "available"

    code, dropped = await call_real_page(
        c.page.page_desk_drop,
        body={
            "kind": "note",
            "title": "附图改选",
            "text": "绑定原画附图的书桌便签 BOUND_QQ_REF_OK",
            "experience_key": "bound-qq",
            "source_refs": [
                {
                    "namespace": "qq",
                    "source_id": "m_qq_ref_1",
                    "revision": orig["revision"],
                    "part_index": 1,
                    "role": "origin",
                }
            ],
        },
    )
    assert code == 201 and dropped["item"]["source_refs"][0]["source_id"] == "m_qq_ref_1"

    _, before_view = await c.ask("bound-before", text="附图改选的书桌便签写了什么？")
    assert "BOUND_QQ_REF_OK" in str(before_view)

    # Revoke underlying QQ source -> desk note MUST disappear immediately from QQ evidence
    async with c.db.get_db() as session:
        head = await session.get(SourceHead, (c.source._scope(ev_seed), "m_qq_ref_1"))
        assert head is not None and head.allowed
        head.allowed = False
        await session.commit()

    _, after_view = await c.ask("bound-after", text="附图改选的书桌便签写了什么？")
    assert "BOUND_QQ_REF_OK" not in str(after_view)
