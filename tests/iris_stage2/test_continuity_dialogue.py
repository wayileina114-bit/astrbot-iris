"""Use real domain and memory readers to verify evidence passed to the provider."""

import time
from types import SimpleNamespace

import pytest

from astrbot.core.agent.message import Message, TextPart
from astrbot.core.companion.reference_resolver import resolve_turn_references
from astrbot.core.companion.summaries import (
    _append_missing_negations,
    missing_critical_negations,
)
from astrbot.core.provider.entities import ProviderRequest
from tests.iris_stage2.test_continuity_desk import channels as channels
from tests.iris_stage2.test_qq_turn import (
    GROUP_WIN,
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    SELF_ID,
    _make_qq_event,
    seed_real_source,
)


async def turn(c,mid,body,*,group=False,sender=OWNER_ID,name="",reply=None,assets=None,context=(),when=None):
    peer=OWNER_ID if sender==SELF_ID and not group else sender
    event=_make_qq_event(c.ctx,GROUP_WIN if group else OWNER_DM,message_id=mid,sender_id=peer,text=body,sender_name=name)
    rev=await seed_real_source(c.db,c.source,event,mid,sender_id=sender,sender_name=name,
     reply_to=reply,text=body,assets=assets,occurred_at=when or time.time())
    if context is None:
        return (mid,rev)
    request=ProviderRequest(conversation=SimpleNamespace(history="[]",persona_id=PERSONA), context_source_ids=tuple(context))
    await c.ctx.companion_hooks.prepare(event,request)
    projection=await c.companion.history.provider_view(event,[Message(role="user",content=[TextPart(text=body),*request.extra_user_content_parts])])
    return event,str(projection)


@pytest.mark.asyncio
@pytest.mark.parametrize(("word","target","kind","position"),[
 ("第二张","album","image",4),("第二首","song","record",3),("第二段视频","video","video",5),
])
async def test_cross_day_mixed_media_reference_tracks_actual_part_and_author(channels,word,target,kind,position):
    c=channels
    yesterday=time.time()-86400
    ids=[]
    for mid,author,media,pos in (("album","205","image",4),("song","206","record",3),("video","207","video",5)):
        ids.append(await turn(c,mid,"同名小太阳_"+mid,group=True,sender=author,name="小太阳",assets=[
            {"kind":media,"position":1},{"kind":media,"position":pos}],context=None,when=yesterday))
    for j in range(20):
        ids.append(await turn(c,f"x{j}",f"插话{j}",sender=str(300+j),group=True,context=None,when=yesterday+1+j))
    ids.append(await turn(c,"latest","同名小太阳_另一条线",sender="212",group=True,assets=[
      {"kind":kind,"position":0},{"kind":kind,"position":1}],context=None))
    event,body=await turn(c,"today","我说的是"+word,group=True,context=ids,reply=[target])
    resolved=event.get_extra("_companion_reference_resolution")
    assert resolved["resolved_part"]==(target,dict(ids)[target],position)
    assert resolved["resolved_target"]["sender_id"]=={"album":"205","song":"206","video":"207"}[target]
    assert "引用指向消息 "+target in body
    assert "引用指向消息 latest" not in body


@pytest.mark.asyncio
@pytest.mark.parametrize(("source_text","claim","keep"),[
 ("朋友问：你怎么会觉得我最喜欢桂花茶？","主人最喜欢桂花茶",False),
 ("小林最喜欢桂花茶，我一直喜欢咖啡。","主人最喜欢桂花茶",False),
 ("甲转述乙说：“我最喜欢桂花茶。”丙回复：不是我。","主人最喜欢桂花茶",False),
 ("我最喜欢桂花茶吗","主人最喜欢桂花茶",False),
 ("我不喜欢桂花茶。","主人最喜欢桂花茶",False),
 ("我最喜欢桂花茶。","主人不喜欢桂花茶",False),
 ("我最喜欢桂花茶。","主人最喜欢桂花茶",True),
 ("我一直不喜欢桂花茶。","主人不喜欢桂花茶",True),
 ("我最喜欢桂花茶，今天只是没心情喝。","主人最喜欢桂花茶",True),
 ("我不是不喜欢桂花茶，只是今天累了。","主人不喜欢桂花茶",False),
 ("我最喜欢桂花茶？她说的，别当真。","主人最喜欢桂花茶",False),
 ("我喜欢画画，但小林喜欢桂花茶。","主人喜欢桂花茶",False),
 ("小的时候很喜欢桂花茶。","主人喜欢桂花茶",True),
 ("小时候最喜欢桂花茶。","主人最喜欢桂花茶",True),
 ("小林一直很喜欢桂花茶。","主人喜欢桂花茶",False),
 ("我和小林都喜欢桂花茶。","主人喜欢桂花茶",True),
 ("我和小林不一样，他喜欢桂花茶。","主人喜欢桂花茶",False),
 ("我和小林不一样，只有他喜欢桂花茶。","主人喜欢桂花茶",False),
 ("我和小林不一样，喜欢桂花茶的是他。","主人喜欢桂花茶",False),
 ("我和小林不一样他喜欢桂花茶。","主人喜欢桂花茶",False),
 ("我和小林，她喜欢桂花茶。","主人喜欢桂花茶",False),
 ("我和小林不一样，我喜欢桂花茶，她喜欢咖啡。","主人喜欢桂花茶",True),
 ("她说我喜欢桂花茶","主人喜欢桂花茶",False),
 ("我说我喜欢桂花茶","主人喜欢桂花茶",True),
 ("我最喜欢桂花茶吗，好像不一定","主人最喜欢桂花茶",False),
 ("我并非不喜欢桂花茶。","主人不喜欢桂花茶",False),
 ("我并非不喜欢桂花茶。","主人最喜欢桂花茶",False),
 ("我并非不喜欢桂花茶，其实我很喜欢桂花茶。","主人喜欢桂花茶",True),
 ("我并非不喜欢桂花茶，其实很喜欢桂花茶。","主人喜欢桂花茶",True),
 ("我并非不喜欢桂花茶，只是今天累了。","主人不喜欢桂花茶",False),
 ("甲转述乙说丙说我最喜欢桂花茶。","主人最喜欢桂花茶",False),
 ("甲转述乙说丙说我最喜欢桂花茶，但我自己一直最喜欢桂花茶。","主人最喜欢桂花茶",True),
])
async def test_preference_is_owned_and_has_supported_polarity(channels,source_text,claim,keep):
    c=channels
    c.ctx.companion_configuration["memory"]["memory_capture"]={"enabled":True,
        "capture_user_messages":True,"extract_stable_facts":True}
    e,_=await turn(c,"first",source_text)
    await c.hooks._commit(e,{"memory":[{"memory_type":"偏好","key":"taste","content":claim,"source_ids":["first"]}]})
    recalled=await c.companion.recall(e,"桂花茶",for_tool=True)
    assert any(row["content"]==claim for row in recalled)==keep
    _,later=await turn(c,"later","你记得我喝什么茶吗？")
    assert (claim in later)==keep


@pytest.mark.asyncio
@pytest.mark.parametrize("reply",["offer","retell",None])
async def test_quoted_cancellation_and_short_ack_do_not_create_intents(channels,reply):
    c=channels
    original=[]
    if reply=="retell":
        original.append(await turn(c,"retell","阿宁说“要不要提醒我报名？”",context=None))
    for mid,body in [("offer","要不要我提醒你报名？"),("share","我把图发给你吗？")]:
        original.append(await turn(c,mid,body,context=None,sender=SELF_ID))
    e,material=await turn(c,"q","算了" if reply else "嗯",reply=[reply] if reply else None,context=original)
    resolved=e.get_extra("_companion_reference_resolution")
    short=resolved["short_response"]
    assert short["authorized_action_count"]==0 and not short["cancel_unrelated_tasks"]
    if reply:
        assert short["bound_target"]["source_id"]==reply and "引用指向消息 "+reply in material
        assert short["target_in_quotation"]==(reply=="retell")
    else:
        assert short["ambiguous"]
    assert not await c.companion.list_intents(e)


@pytest.mark.asyncio
async def test_three_speakers_same_nickname_and_owner_memories_are_separate(channels):
    c=channels
    first=await turn(c,"alice","阿宁说“我最喜欢桂花茶”",sender="204",name="小太阳",group=True,context=None)
    second=await turn(c,"other","我没说过，喜欢桂花茶的是她。",sender="205",name="小太阳",group=True,reply=["alice"],context=None)
    e,view=await turn(c,"q","小太阳喜欢桂花茶吗？",group=True,context=[first,second])
    resolved=e.get_extra("_companion_reference_resolution")
    assert resolved["ambiguous"] and not resolved["allow_long_term_attribution"]
    assert {f["sender_id"] for f in resolved["ambiguity_candidates"]}=={"204","205"}
    assert "同名" in view
    e2,body=await turn(c,"independent","小太阳是那个灯罩吗？")
    assert "桂花茶" not in body and not e2.get_extra("_companion_reference_resolution")["ambiguous"]


@pytest.mark.asyncio
async def test_little_sun_person_vs_object_cross_domain_isolation(channels):
    """#20/#87: '小太阳' object memory in Owner DM stays isolated from same-nickname speakers in group."""
    c = channels
    dm_src, _ = await turn(c, "dm-lamp", "书桌上的小太阳是一盏暖黄灯罩台灯")
    await c.companion.remember(
        dm_src,
        await c.companion.prepare(dm_src),
        [
            {
                "key": "desk_lamp",
                "type": "fact",
                "content": "书桌上的小太阳是一盏暖黄灯罩台灯 SUN_LAMP_OBJECT",
                "source_ids": ["dm-lamp"],
            }
        ],
        automatic=False,
    )
    g1 = await turn(
        c,
        "grp-sun-1",
        "我平时爱喝桂花茶 GROUP_SUN_TEA",
        sender="204",
        name="小太阳",
        group=True,
        context=None,
    )
    g2 = await turn(
        c,
        "grp-sun-2",
        "我更爱喝青提乌龙 GROUP_SUN_OOLONG",
        sender="205",
        name="小太阳",
        group=True,
        context=None,
    )
    ev_grp, grp_view = await turn(
        c, "grp-ask", "小太阳喜欢桂花茶吗？", group=True, context=[g1, g2]
    )
    grp_res = ev_grp.get_extra("_companion_reference_resolution")
    assert grp_res["ambiguous"] is True
    assert grp_res["allow_long_term_attribution"] is False
    assert "SUN_LAMP_OBJECT" not in grp_view

    ev_dm, dm_view = await turn(c, "dm-ask", "小太阳是那个灯罩吗？")
    dm_res = ev_dm.get_extra("_companion_reference_resolution")
    assert dm_res["ambiguous"] is False
    assert "SUN_LAMP_OBJECT" in dm_view
    assert "GROUP_SUN_TEA" not in dm_view and "GROUP_SUN_OOLONG" not in dm_view


def test_direct_self_statement_vs_unpunctuated_reported_and_interrogative():
    """#18/#21: Direct self-statement stays allowed; unpunctuated reported, nested 3-person,
    interrogative '最喜欢吗', and standalone '并非不喜欢' stay non-permanent/non-owner."""
    direct = resolve_turn_references("我说我喜欢桂花茶", current_sender_id=OWNER_ID)
    assert direct["in_quotation"] is False
    assert direct["polarity"]["permanent_preference"] is True
    assert direct["allow_long_term_attribution"] is True

    reported = resolve_turn_references("她说我喜欢桂花茶", current_sender_id=OWNER_ID)
    assert reported["in_quotation"] is True
    assert reported["polarity"]["permanent_preference"] is False
    assert reported["allow_long_term_attribution"] is False

    nested = resolve_turn_references(
        "甲说乙说丙说我最喜欢桂花茶", current_sender_id=OWNER_ID
    )
    assert nested["in_quotation"] is True
    assert nested["polarity"]["permanent_preference"] is False
    assert nested["allow_long_term_attribution"] is False

    interrogative = resolve_turn_references("我最喜欢桂花茶吗", current_sender_id=OWNER_ID)
    assert interrogative["polarity"]["asserts_fact"] is False
    assert interrogative["polarity"]["permanent_preference"] is False
    assert interrogative["allow_long_term_attribution"] is False

    double_neg = resolve_turn_references("我并非不喜欢桂花茶。", current_sender_id=OWNER_ID)
    assert double_neg["polarity"]["double_negation"] is True
    assert double_neg["polarity"]["negated"] is False
    assert double_neg["polarity"]["permanent_preference"] is False
    assert double_neg["allow_long_term_attribution"] is False


@pytest.mark.parametrize("first,second,lossy,needle",[
    ("不是阿宁，是她的妹妹。","后来不是录取，是比赛入围。","不是阿宁，是她的妹妹拿到录取通知。","不是录取"),
    ("阿宁取消了饭局。","妹妹取消了比赛报名。","阿宁取消了饭局。","妹妹取消"),
    ("我不是不喜欢桂花茶。","我只是今天没心情。","我并非喜欢桂花茶。","不是不喜欢"),
    ("我并非不喜欢桂花茶。","我只是今天没心情。","我并非喜欢桂花茶。","并非不喜欢"),
    ("我并非不喜欢桂花茶。","我只是今天没心情。","主人不喜欢桂花茶。","并非不喜欢"),
    ("我并非不喜欢桂花茶。","我也不是没想过去。","主人并非不喜欢桂花茶，但没想去。","不是没想过去"),
])
def test_one_negated_clause_does_not_erase_another(first,second,lossy,needle):
    source=[{"role":"user","content":t} for t in (first,second)]
    repaired=_append_missing_negations(source,lossy)
    assert needle in repaired
    assert _append_missing_negations(source,repaired)==repaired
    faithful = "主人表示并非不喜欢桂花茶。"
    assert missing_critical_negations([{"role": "user", "content": "我并非不喜欢桂花茶。"}], faithful) == []
