"""Check the request, dated history, durable facts and replay after corrections."""

import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from astrbot.core.agent.message import (
    Message,
    bind_checkpoint_messages,
    dump_messages_with_checkpoints,
)
from astrbot.core.companion.soul.vitality_events import LifeFact, VitalityEventStore
from astrbot.core.companion.summaries import HistorySummaries
from astrbot.core.conversation_mgr import ConversationManager
from astrbot.core.provider.entities import LLMResponse, ProviderRequest
from astrbot.core.source_manager import SourceObservation
from tests.iris_stage2.test_autonomy_pipeline import OfflineOneBot
from tests.iris_stage2.test_continuity_desk import channels as channels
from tests.iris_stage2.test_continuity_dialogue import turn
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    _make_qq_event,
    build_real_qq_runtime,
    seed_real_source,
)

pytestmark=pytest.mark.asyncio
TZ=timezone(timedelta(hours=8))


async def revise(c,mid,wording,claim,when,previous=None,key="arrival"):
    event=_make_qq_event(c.ctx,OWNER_DM,message_id=mid,sender_id=OWNER_ID,text=wording)
    await seed_real_source(c.db,c.source,event,mid,sender_id=OWNER_ID,text=wording,occurred_at=when)
    prepared=await c.companion.prepare(event)
    change={"type":"fact","key":key,"content":claim,"source_ids":[mid],
            "observed_at":when,"explanation_effective_at":when}
    if previous:
        change.update(operation="revise",memory_id=previous["memory_id"],expected_revision=previous["revision"])
    receipt=await c.companion.remember(event,prepared,[change],automatic=False)
    assert len(receipt)==1
    return event,receipt[0]


async def test_dated_revision_sources_reach_qq_but_not_after_withdrawal(channels):
    c=channels
    mon=datetime(2026,12,7,18,tzinfo=TZ).timestamp()
    wed=mon+2*86400
    thu=mon+3*86400
    e,r=await revise(c,"mon","我到啦！MON_ORIGINAL","周一到达_未提到地点",mon)
    e,r=await revise(c,"wed","周一我到的是车站，去接妹妹。WED_ORIGINAL","周一到达车站接妹妹",wed,r)
    e,r=await revise(c,"thu","更正，是表妹。THU_ORIGINAL","周一到达车站接的是表妹",thu,r)
    assert r["revision"]==3
    for bound,needle in [(mon+60,"未提到地点"),(wed+60,"接妹妹"),(thu+60,"接的是表妹")]:
        history=await c.companion.memory.read_revision_history(e,r["memory_id"],as_of=bound)
        assert needle in history["as_of_revision"]["content"]
    _,present=await turn(c,"present","现在确定我到达车站接的是谁？")
    assert "周一到达车站接的是表妹" in present
    assert "WED_ORIGINAL" not in present
    ev,past=await turn(c,"comparison","到达车站这件事，我最初的原话是什么，后来改口了什么？")
    assert "MON_ORIGINAL" in past and "WED_ORIGINAL" in past and "THU_ORIGINAL" in past
    assert past.index("MON_ORIGINAL")<past.index("WED_ORIGINAL")<past.index("THU_ORIGINAL")
    assert (await c.source.record(SourceObservation(c.source._scope(ev),"wed","revoke")))["state"]=="revoked"
    _,after=await turn(c,"again","到达车站这件事，我最初的原话是什么，后来改口了什么？")
    assert "WED_ORIGINAL" not in after and "MON_ORIGINAL" in after
    assert "周一到达车站接的是表妹" in after
    tool=await c.companion.memory.read_revision_history(ev,r["memory_id"])
    assert "接妹妹" not in str(tool) and "接的是表妹" in str(tool)


@pytest.mark.parametrize("mistake",[True,False])
async def test_misunderstanding_is_distinct_from_a_real_change_of_mind(channels,mistake):
    c=channels
    now=time.time()
    old="我只是说红色醒目，没选过红色。" if mistake else "最早我明确选了红色。"
    _,r=await revise(c,"old",old,"画册暂记红色",now-300)
    correction="之前记错了，我从来没选红色，画册选蓝。" if mistake else "我后来改主意了，现在画册改选蓝色。"
    e,r=await revise(c,"fixed",correction,correction,now-200,r)
    _,body=await turn(c,"compare","画册我一开始的原话是什么，后来选的什么？")
    assert old in body and correction in body
    assert ("明确选了红色" in body)==(not mistake)
    assert "画册暂记红色" not in body
    assert (await c.source.read(e,"old"))["text"]==old


async def test_split_corrections_survive_real_summary_checkpoint_and_reopen(channels):
    c=channels
    provider=SimpleNamespace(provider_config={"id":"history"},get_model=lambda:"offline")
    async def generate(**kwargs):
        assert kwargs["provider_guard"](provider)
        return LLMResponse(role="assistant",completion_text="不是阿宁，是妹妹拿到录取通知。")
    c.ctx.llm_generate=generate
    c.ctx.get_provider_by_id=lambda pid:provider if pid=="history" else None
    manager=ConversationManager(c.db)
    async def authorized(e,cid):
        return cid==conversation_id and c.companion.domain(e)==OWNER_DM
    route={"provider":provider,"instruction":"","authorize":authorized}
    messages=[]
    last=None
    today=time.time()-900
    for i,(words,reply) in enumerate([
        ("我跟阿宁吃了饭，收到了通知。","阿宁被录取了吗？"),
        ("不是阿宁，是她妹妹。","原来是妹妹。"),
        ("也不是录取，是比赛入围。","明白了。"),
        ("阿宁生日提醒是12月28日。","记下来了。"),
    ]):
        mid="correction-"+str(i)
        claims=["与阿宁吃饭，收到通知","不是阿宁，是她妹妹收到通知","不是录取，是阿宁妹妹比赛入围","阿宁生日提醒12月28日"]
        e,r=await revise(c,mid,words,claims[i],today+i*60,last if i in (1,2) else None,"notice" if i!=3 else "birthday")
        last=r
        if not i:
            conversation_id=await manager.new_conversation(e.unified_msg_origin,e.get_platform_id(),persona_id=PERSONA)
        prepared=await c.companion.prepare(e)
        e.set_extra("_companion_prepared",prepared)
        pair=[Message(role="user",content=words),Message(role="assistant",content=reply)]
        c.companion.history.bind_tail(e,pair,prefix_length=0)
        messages.extend(pair)
        assert await manager.append_conversation_messages(e.unified_msg_origin,conversation_id,
            dump_messages_with_checkpoints(messages)[-2:],expected_persona_id=PERSONA)
    summary=HistorySummaries(c.ctx)
    try:
        result=await summary.prepare(e,conversation_id,start=0,stop=8,**route)
        assert result["state"]=="complete"
    finally:
        await summary.close()
    summary=HistorySummaries(c.ctx)
    try:
        stored=await c.db.get_conversation_by_id(cid=conversation_id)
        checkpoints=bind_checkpoint_messages(stored.content)
        compact=await summary.project(e,conversation_id,checkpoints,**route)
        assert "不是录取" in str(compact) and "比赛入围" in str(compact)
        assert "不是阿宁" in str(compact)
        assert "阿宁被录取了吗" in str(checkpoints)
        _,current=await turn(c,"who","阿宁妹妹的通知后来是什么结果？")
        assert "阿宁妹妹比赛入围" in current
        _,birth=await turn(c,"bday","阿宁生日提醒是几号？")
        assert "12月28日" in birth
    finally:
        await summary.close()


async def test_original_question_clock_symbols_and_frozen_request_are_stable(channels):
    c=channels
    sunday=datetime(2026,12,13,23,59,tzinfo=TZ)
    quote=await turn(c,"sun","明天下午去植物园",when=sunday.timestamp(),context=None)
    for i,day in enumerate([14,22]):
        t=datetime(2026,12,day,0,2,tzinfo=TZ)
        text="那天下午有什么安排？"
        mid=f"repeat-{i}"
        event=_make_qq_event(c.ctx,OWNER_DM,message_id=mid,sender_id=OWNER_ID,text=text)
        await seed_real_source(c.db,c.source,event,mid,sender_id=OWNER_ID,text=text,reply_to=["sun"],occurred_at=t.timestamp())
        prompt="FROZEN-ROLE\n  Second line \nFINAL"
        req=ProviderRequest(prompt=text,system_prompt=prompt,conversation=SimpleNamespace(history="[]",persona_id=PERSONA),context_source_ids=(quote,))
        await c.hooks.prepare(event,req)
        import hashlib
        # Captured by executing the same synthetic persona through 233fb2e.
        assert req.prompt == text and req.system_prompt.startswith(prompt)
        # f2354a7 added one presence instruction. Pin both the actual wire
        # text and the original baseline with exactly that edit undone.
        assert hashlib.sha256(req.system_prompt.encode()).hexdigest() == (
            "c1a13a0241f46e25f78981248a152f6c39cff422851a564813c8c8f90f13ee05"
        )
        original = req.system_prompt.replace(
            "next_intent (tentative), and in owner private chat presence_mode "
            "(solo|with_owner|awaiting_owner: set with_owner or awaiting_owner "
            "when staying together or waiting for the owner's next step, and "
            "solo when going solo or wrapping up). ",
            "next_intent (tentative). ",
            1,
        )
        assert hashlib.sha256(original.encode()).hexdigest() == (
            "496d91ff787d99a752fa6354ed853144d7662c2d725b270e501837138a007db8"
        )
        spec=event.get_extra("_companion_last_recall_intent")
        assert spec.active and spec.display_start=="2026-12-14"


async def test_timezone_and_dst_shift_anchor_invariance_and_display_adaptation(channels):
    """#16: Across America/New_York spring-forward DST & timezone switches, UTC anchors stay
    stable while local display dates adapt cleanly."""
    c = channels
    ny_tz = ZoneInfo("America/New_York")
    sh_tz = ZoneInfo("Asia/Shanghai")

    # Saturday 2026-03-07 23:59 EST (UTC-5) — 2h01m before US DST spring-forward jump.
    sat_pre_dst = datetime(2026, 3, 7, 23, 59, tzinfo=ny_tz)
    # Event occurs Sunday 2026-03-08 15:00 EDT (UTC-4) == 2026-03-08T19:00:00Z
    # == Monday 2026-03-09 03:00+08:00 in Asia/Shanghai!
    sun_event_ny = datetime(2026, 3, 8, 15, 0, tzinfo=ny_tz)
    sun_event_ts = sun_event_ny.timestamp()
    assert sun_event_ny.astimezone(sh_tz).date().isoformat() == "2026-03-09"

    c.ctx.get_config = lambda _origin=None: {"timezone": "America/New_York"}
    quote = await turn(
        c, "dst-sat", "明天下午去植物园", when=sat_pre_dst.timestamp(), context=None
    )
    ev_seed = _make_qq_event(
        c.ctx, OWNER_DM, message_id="dst-plan", sender_id=OWNER_ID, text="周日下午去植物园"
    )
    await seed_real_source(
        c.db,
        c.source,
        ev_seed,
        "dst-plan",
        sender_id=OWNER_ID,
        text="周日下午去植物园",
        occurred_at=sun_event_ts,
    )
    await c.companion.remember(
        ev_seed,
        await c.companion.prepare(ev_seed),
        [
            {
                "key": "botanical_dst",
                "type": "event",
                "content": "植物园春游安排 BOTANICAL_DST_ANCHOR",
                "source_ids": ["dst-plan"],
                "occurred_at": sun_event_ny.isoformat(),
            }
        ],
        automatic=False,
    )

    # Check both right after DST jump (Sun 03:05 EDT) and 2 weeks later (Sun Mar 22 EDT).
    anchored_bounds = []
    for idx, ask_dt in enumerate(
        (
            datetime(2026, 3, 8, 3, 5, tzinfo=ny_tz),
            datetime(2026, 3, 22, 15, 0, tzinfo=ny_tz),
        )
    ):
        mid = f"dst-ask-{idx}"
        text = "那天下午有什么安排？"
        ev = _make_qq_event(
            c.ctx, OWNER_DM, message_id=mid, sender_id=OWNER_ID, text=text
        )
        await seed_real_source(
            c.db,
            c.source,
            ev,
            mid,
            sender_id=OWNER_ID,
            text=text,
            reply_to=["dst-sat"],
            occurred_at=ask_dt.timestamp(),
        )
        req = ProviderRequest(
            prompt=text,
            conversation=SimpleNamespace(history="[]", persona_id=PERSONA),
            context_source_ids=(quote,),
        )
        await c.hooks.prepare(ev, req)
        spec = ev.get_extra("_companion_last_recall_intent")
        assert spec is not None and spec.active
        assert spec.display_start == "2026-03-08" and spec.display_end == "2026-03-08"
        anchored_bounds.append((spec.start_at, spec.end_at))
        recalled_ny = await c.companion.recall(
            ev, "植物园春游安排", now=ask_dt, for_injection=True
        )
        hit_ny = next(r for r in recalled_ny if "BOTANICAL_DST_ANCHOR" in r["content"])
        assert hit_ny["recorded_at"] == pytest.approx(sun_event_ts, abs=1.0)
        assert hit_ny["recorded_on"] == "2026-03-08"
    # Both pre- and post-replay UTC interval anchors are byte-identical!
    assert anchored_bounds[0] == anchored_bounds[1]

    # Switch display timezone to Asia/Shanghai: UTC anchor stays identical, display adapts to 2026-03-09.
    c.ctx.get_config = lambda _origin=None: {"timezone": "Asia/Shanghai"}
    ev_sh = _make_qq_event(
        c.ctx, OWNER_DM, message_id="dst-sh-view", sender_id=OWNER_ID, text="植物园春游安排"
    )
    await seed_real_source(
        c.db,
        c.source,
        ev_sh,
        "dst-sh-view",
        sender_id=OWNER_ID,
        text="植物园春游安排",
        occurred_at=datetime(2026, 3, 22, 15, 0, tzinfo=ny_tz).timestamp(),
    )
    recalled_sh = await c.companion.recall(
        ev_sh, "植物园春游安排", for_injection=True
    )
    hit_sh = next(r for r in recalled_sh if "BOTANICAL_DST_ANCHOR" in r["content"])
    assert hit_sh["recorded_at"] == pytest.approx(sun_event_ts, abs=1.0)
    assert hit_sh["recorded_on"] == "2026-03-09"


async def test_offline_onebot_send_receipt_past_vs_current_correction(
    tmp_path, monkeypatch
):
    """#80: Real OfflineOneBot send receipt preserves original delivered assistant wording
    when asking what she said before, while current-truth queries reflect the later correction."""
    sent_mistake = "阿宁拿到录取通知啦！SENT_RECEIPT_MISTAKE"

    class MistakeReceiptBot(OfflineOneBot):
        async def model(self, *, prompt, **kwargs):
            self.generations.append(prompt)
            if prompt.startswith("{"):
                return self.plan
            return sent_mistake

    now = [datetime(2026, 12, 7, 22, tzinfo=TZ).timestamp()]
    db, sources, companion, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    bot = MistakeReceiptBot(tmp_path)
    scheduler = bot.attach(companion, lambda: now[0], sharing=True)
    try:
        ctx = companion.context
        umo = f"default:FriendMessage:{OWNER_ID}"
        await ctx.conversation_manager.new_conversation(
            umo, "default", persona_id=PERSONA
        )
        # Seed prior owner turn and memory so owner-share route is live.
        ev_init = _make_qq_event(
            ctx, OWNER_DM, message_id="m-init", sender_id=OWNER_ID, text="刚和阿宁吃晚饭"
        )
        await seed_real_source(
            db,
            sources,
            ev_init,
            "m-init",
            sender_id=OWNER_ID,
            text="刚和阿宁吃晚饭",
            occurred_at=now[0] - 3600,
        )
        await companion.remember(
            ev_init,
            await companion.prepare(ev_init),
            [
                {
                    "type": "fact",
                    "key": "dinner_seed",
                    "content": "主人和阿宁吃晚饭",
                    "source_ids": ["m-init"],
                }
            ],
            automatic=False,
        )
        store = VitalityEventStore(soul.store.db_path)
        store.record_shareable_fact(
            LifeFact(
                "notice:one",
                PERSONA,
                now[0] - 30,
                "drawing_done",
                "notice:one",
                "阿宁的通知消息",
            )
        )
        # 1. Real OfflineOneBot sends assistant message and persists canonical delivery receipt.
        assert await scheduler.run_once() == "daily_moment"
        assert bot.sends == [
            ["send_private_msg", {"user_id": int(OWNER_ID), "message": sent_mistake}]
        ]
        sent_mid = "8101"
        receipt_source = await sources.read(ev_init, sent_mid)
        assert receipt_source["state"] == "available"
        assert receipt_source["text"] == sent_mistake
        sent_rev = receipt_source["revision"]

        # 2. Record initial mistaken fact citing the real delivered receipt, then revise after owner correction.
        ev_init.message_obj.message_id = sent_mid
        p_init = await companion.prepare(ev_init)
        initial_receipt = await companion.remember(
            ev_init,
            p_init,
            [
                {
                    "type": "fact",
                    "key": "notice_outcome",
                    "content": "猫猫此前误说阿宁拿到录取通知 SENT_RECEIPT_MISTAKE",
                    "source_ids": [sent_mid],
                    "observed_at": now[0],
                    "explanation_effective_at": now[0],
                }
            ],
            automatic=False,
        )
        assert len(initial_receipt) == 1

        correction_text = "不是阿宁，也不是录取；是我妹妹比赛入围。CORRECTED_FINALIST_FACT"
        ev_corr = _make_qq_event(
            ctx, OWNER_DM, message_id="m-corr", sender_id=OWNER_ID, text=correction_text
        )
        corr_rev = await seed_real_source(
            db,
            sources,
            ev_corr,
            "m-corr",
            sender_id=OWNER_ID,
            text=correction_text,
            reply_to=[sent_mid],
            occurred_at=now[0] + 60,
        )
        revised_receipt = await companion.remember(
            ev_corr,
            await companion.prepare(ev_corr),
            [
                {
                    "operation": "revise",
                    "memory_id": initial_receipt[0]["memory_id"],
                    "expected_revision": initial_receipt[0]["revision"],
                    "type": "fact",
                    "key": "notice_outcome",
                    "content": "现在确认是阿宁的妹妹比赛入围 CORRECTED_FINALIST_FACT",
                    "source_ids": ["m-corr"],
                    "observed_at": now[0] + 60,
                    "explanation_effective_at": now[0] + 60,
                }
            ],
            automatic=False,
        )
        assert revised_receipt[0]["revision"] == 2

        # 3. Ask what she originally sent (past) vs what is true now (current).
        channel_proxy = SimpleNamespace(
            db=db, source=sources, companion=companion, hooks=hooks, ctx=ctx
        )
        ev_past, past_view = await turn(
            channel_proxy,
            "m-ask-past",
            "你上次发的那段原话是什么？后来我纠正了什么？",
            context=[(sent_mid, sent_rev), ("m-corr", corr_rev)],
            when=now[0] + 120,
        )
        resolved = ev_past.get_extra("_companion_reference_resolution")
        assert resolved["resolved_target"]["source_id"] == sent_mid
        assert resolved["resolved_target"]["confirmed_delivery"] is True
        assert "SENT_RECEIPT_MISTAKE" in past_view
        assert "CORRECTED_FINALIST_FACT" in past_view
        # Original sent receipt in SourceManager remains strictly untouched!
        still_intact = await sources.read(ev_past, sent_mid)
        assert still_intact["state"] == "available"
        assert still_intact["text"] == sent_mistake
        assert still_intact["revision"] == sent_rev

        _, current_view = await turn(
            channel_proxy,
            "m-ask-now",
            "现在确定的结果是谁拿到什么通知？",
            when=now[0] + 180,
        )
        assert "阿宁的妹妹比赛入围" in current_view
        assert "CORRECTED_FINALIST_FACT" in current_view
        assert "SENT_RECEIPT_MISTAKE" not in current_view
    finally:
        await scheduler.close()
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()
