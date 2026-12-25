"""Observe a continuous desk and QQ conversation across grant and account changes."""

import asyncio
import json
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from astrbot.core.companion.desk_sources import NAMESPACE
from astrbot.core.companion_hooks import CompanionHooks
from astrbot.core.db.po import ExternalSourceHead
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api as desk
from tests.iris_stage2.test_autonomy_pipeline import dialogue_transport
from tests.iris_stage2.test_continuity_desk import channels as channels
from tests.iris_stage2.test_continuity_dialogue import turn
from tests.iris_stage2.test_continuity_history import revise
from tests.iris_stage2.test_detail_contract import call_real_page
from tests.iris_stage2.test_live_input_batch import _convert, _raw
from tests.iris_stage2.test_qq_turn import FRIEND_DM, PERSONA

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("branch",["silent","derived","independent"])
async def test_desk_qq_handoff_at_the_provider_and_transport(tmp_path,monkeypatch,branch):
    async with dialogue_transport(tmp_path,monkeypatch) as t:
        ctx=t.ctx
        async def persona(*,conversation_persona_id,**kwargs):
            assert conversation_persona_id==PERSONA
            return PERSONA,None,None,False
        ctx.persona_manager.resolve_selected_persona=persona
        ctx.get_platform_inst=lambda platform_id:t.adapter if platform_id=="default" else None
        images=[]
        for name in ("red","blue"):
            pic=tmp_path/(name+".png")
            Image.new("RGB",(4,7),name).save(pic)
            images.append({"type":"image","data":{"file":str(pic),"url":pic.as_uri()}})
        first=await t.speak(401,"continue","我倒偏爱乙_CAT_B","桂花画册，我先选甲_OWNER_A",images,collect=True)
        assert len(t.bot.sends)==1
        assert t.bot.sends[0][1]["message"][0]["data"]["text"]=="我倒偏爱乙_CAT_B"
        original=await t.sources.read(first,"401")
        assert len(original["assets"])==2
        assert [x["position"] for x in original["assets"]]==[1,2]
        cat_reply_src=await t.sources.read(first,"8101")
        assert cat_reply_src["text"]=="我倒偏爱乙_CAT_B"
        # Persist Step 1 & Step 2 into companion memory so same-window new conversation_id retains them
        p1=await ctx.companion.prepare(first,source_ids=("401","8101"))
        await ctx.companion.remember(
            first,
            p1,
            [
                {
                    "type":"fact",
                    "key":"handoff_owner_a",
                    "content":"桂花画册主人最早选甲_OWNER_A",
                    "source_ids":["401"],
                },
                {
                    "type":"fact",
                    "key":"handoff_cat_b",
                    "content":"桂花画册猫猫在QQ私聊偏爱乙_CAT_B",
                    "source_ids":["8101"],
                },
            ],
            automatic=False,
        )
        raw=_raw(402,"桂花画册_丙_PUBLIC_C",time.time()-1)
        raw["user_id"]=raw["sender"]["user_id"]=201
        public=await _convert(t.adapter,raw)
        async with t.sources.bind(public):
            assert await ctx.companion_hooks.admit_group(public)
            pub_src=await t.sources.read(public,"402")
            assert "PUBLIC_C" in pub_src["text"]
        assert (await t.sources.read(first,"402"))["state"]!="available"

        # Step 4a: Foreign group ref and forged revision MUST be rejected fail-closed (403)
        st_foreign,foreign_body=await call_real_page(
            t.page.page_desk_drop,
            body={
                "kind":"note",
                "title":"越权引用",
                "text":"FORBIDDEN_GROUP_REF",
                "source_refs":[
                    {"namespace":"qq","source_id":"402","revision":pub_src["revision"]},
                ],
            },
        )
        assert st_foreign==403 and foreign_body.get("error")=="unauthorized_source_ref"
        st_forged,forged_body=await call_real_page(
            t.page.page_desk_drop,
            body={
                "kind":"note",
                "title":"伪造版本",
                "text":"FORBIDDEN_FORGED_REV",
                "source_refs":[
                    {"namespace":"qq","source_id":"401","revision":"forged-rev-0000"},
                ],
            },
        )
        assert st_forged==403 and forged_body.get("error")=="unauthorized_source_ref"

        # Step 4b: Bind structured source_refs to Step 1 QQ image (part 2) + Step 2 companion reply
        bound_refs=[
            {
                "namespace":"qq",
                "source_id":"401",
                "revision":original["revision"],
                "part_index":2,
                "role":"origin",
            },
            {
                "namespace":"qq",
                "source_id":"8101",
                "revision":cat_reply_src["revision"],
                "role":"reply_turn",
            },
        ]
        status, data=await call_real_page(
            t.page.page_desk_drop,
            body={
                "kind":"note",
                "title":"桂花画册",
                "text":"你说更喜欢第二张乙，我把原来选的甲改成乙_DESK_B",
                "experience_key":"flower",
                "source_refs":bound_refs,
            },
        )
        assert status==201
        key=data["item"]["id"]
        assert data["item"]["source_refs"]==bound_refs
        monkeypatch.setattr(t.page,"_life_overview",AsyncMock(return_value={"entries":[]}))
        failed=AsyncMock(side_effect=TimeoutError)
        ctx.get_using_provider=lambda:SimpleNamespace(text_chat=failed)
        code,failure=await call_real_page(t.page.page_desk_cat_reply,body={"note_id":key})
        assert code==503 and failure["note_saved"] and failed.await_count==1
        assert len(t.bot.sends)==1
        question="桂花画册最早是谁选的、现在用哪张、你在哪回过？"
        answer="后来改了_DERIVED_B" if branch=="derived" else ""
        ev=await t.speak(403,"continue" if answer else "silent",answer,question,collect=True)
        seen=str(t.generations[-1])
        assert "OWNER_A" in seen and "CAT_B" in seen and "DESK_B" in seen
        assert "PUBLIC_C" not in seen
        assert len(t.bot.sends)==(2 if answer else 1)
        if answer:
            assert (await t.sources.read(ev,"8102"))["text"]==answer
        async with t.db.get_db() as session:
            head=await session.get(ExternalSourceHead,(t.sources._scope(ev),NAMESPACE,key))
            assert head and head.allowed
            head.allowed=False
            await session.commit()
        if branch=="independent":
            ev_ind=await t.speak(404,"silent","","我在QQ也独立选乙_INDEPENDENT_B",collect=True)
            marker_ind=ev_ind.get_extra("_companion_injection_sources")
            p_ind=marker_ind[1] if isinstance(marker_ind,tuple) and len(marker_ind)==3 else await ctx.companion.prepare(ev_ind,source_ids=("404",))
            await ctx.companion.remember(
                ev_ind,
                p_ind,
                [
                    {
                        "type":"fact",
                        "key":"handoff_indep_b",
                        "content":"桂花画册主人在QQ独立确认选乙_INDEPENDENT_B",
                        "source_ids":["404"],
                    }
                ],
                automatic=False,
            )
        for mid in (405,406,407):
            if mid==406:
                await ctx.companion_hooks.close()
                t.plugin.services.hooks=ctx.companion_hooks=CompanionHooks(ctx)
            if mid==407:
                # Same QQ window with a brand-new conversation_id
                new_cid=await ctx.conversation_manager.new_conversation(
                    ev.unified_msg_origin,"default",persona_id=PERSONA
                )
                assert new_cid!=t.cid
            ev=await t.speak(mid,"silent","",question,collect=True)
            seen=str(t.generations[-1])
            assert "OWNER_A" in seen and "CAT_B" in seen
            assert all(marker not in seen for marker in ("DESK_B","DERIVED_B","PUBLIC_C"))
            assert ("INDEPENDENT_B" in seen)==(branch=="independent")
            if answer:
                assert (await t.sources.read(ev,"8102"))["state"]!="available"
        code,detail=await call_real_page(t.page.page_experience_detail,query={"item_id":key})
        assert code==200 and "DESK_B" in str(detail) and "PUBLIC_C" not in str(detail)
        assert detail["versions"][0]["source_refs"]==bound_refs
        assert len(t.bot.sends)==(2 if answer else 1)

        # Step 8 child-process exit + DB reopen verification
        db_file=str(t.db.db_path)
        hub_file=str(tmp_path/"desk"/"desk_hub.json")
        probe_code=(
            "import json, sqlite3, sys; "
            "db_p, hub_p, key = sys.argv[1], sys.argv[2], sys.argv[3]; "
            "conn = sqlite3.connect(db_p); "
            "ext = conn.execute('SELECT allowed FROM external_source_heads WHERE source_id=?', (key,)).fetchone(); "
            "src = conn.execute('SELECT source_id, allowed FROM source_heads WHERE source_id IN (\"401\",\"8101\")').fetchall(); "
            "conn.close(); "
            "hub = json.loads(open(hub_p, encoding='utf-8').read()); "
            "item = next((i for i in hub.get('items', []) if i.get('id') == key), None); "
            "print(json.dumps({'ext_allowed': ext[0] if ext else None, 'src_count': len(src), "
            "'src_all_allowed': all(r[1] == 1 for r in src), 'ref_count': len((item or {}).get('source_refs', []))}))"
        )
        proc=await asyncio.to_thread(
            subprocess.run,
            [sys.executable,"-B","-c",probe_code,db_file,hub_file,key],
            capture_output=True,
            text=True,
            check=True,
            timeout=20,
        )
        reopened=json.loads(proc.stdout.strip())
        assert reopened["ext_allowed"]==0
        assert reopened["src_count"]==2 and reopened["src_all_allowed"] is True
        assert reopened["ref_count"]==2

        # Real disconnect-and-fail control: disabling _validate_drop_source_refs lets
        # the foreign group ref slip through (201), proving the check is genuinely enforced!
        orig_validator=t.page._validate_drop_source_refs
        monkeypatch.setattr(
            t.page,
            "_validate_drop_source_refs",
            AsyncMock(return_value=([{"namespace":"qq","source_id":"402","revision":pub_src["revision"]}],None)),
        )
        st_bypass,_=await call_real_page(
            t.page.page_desk_drop,
            body={
                "kind":"note",
                "title":"越权控制测试",
                "text":"BYPASS_CONTROL_NOTE",
                "source_refs":[{"namespace":"qq","source_id":"402","revision":pub_src["revision"]}],
            },
        )
        assert st_bypass==201
        monkeypatch.setattr(t.page,"_validate_drop_source_refs",orig_validator)
        st_restored,_=await call_real_page(
            t.page.page_desk_drop,
            body={
                "kind":"note",
                "title":"越权恢复验证",
                "text":"RESTORED_REJECT_NOTE",
                "source_refs":[{"namespace":"qq","source_id":"402","revision":pub_src["revision"]}],
            },
        )
        assert st_restored==403


async def test_appointment_keeps_each_authorized_change_in_order(channels):
    c=channels
    now=time.time()
    last=None
    for mid,body,stamp in (
        ("promise","上周提过的画展，我约下周二上午。",now-7*86400),
        ("change","画展改期到周五傍晚。",now-2*86400),
        ("cancel","画展取消了，周五也不去。",now-86400),
    ):
        ev,last=await revise(c,mid,body,body,stamp,last,"exhibition")
        _,current=await turn(c,"ask-"+mid,"画展现在怎么安排的？",when=stamp+1)
        assert body in current
    _,history=await turn(c,"timeline","画展最初怎么约的，怎么改期，现在呢？")
    assert history.index("下周二上午")<history.index("周五傍晚")
    assert "画展取消了" in history
    for n,stamp in enumerate((now-6*86400,now-1.5*86400,now)):
        result=await c.companion.memory.read_revision_history(ev,last["memory_id"],as_of=stamp)
        assert result["as_of_revision"]["revision"]==n+1


async def test_changing_private_material_never_changes_public_reference(channels):
    c=channels
    src=await turn(c,"shared","桂花画册_PUBLIC_C",group=True,sender="205",name="小太阳",assets=[{"kind":"image","position":3}],context=None)
    projections=[]
    for i in range(2):
        key=await c.drop(f"桂花画册_PRIVATE_{i}")
        ev,private=await c.ask(f"owner-{i}")
        assert key in str(private)
        friend,outsider=await c.ask(f"friend-{i}",FRIEND_DM)
        assert c.companion.domain(friend)!=c.companion.domain(ev)
        assert "PRIVATE_" not in str(outsider)
        public,body=await turn(c,f"public-{i}","桂花画册的第一张是什么？",group=True,name="小太阳",reply=["shared"],context=[src])
        ref=public.get_extra("_companion_reference_resolution")
        assert ref["resolved_part"]==("shared",src[1],3)
        assert ref["resolved_target"]["sender_id"]=="205"
        evidence=public.get_extra("_companion_evidence_data")
        assert key not in body and "PRIVATE_" not in str((body,evidence,ref))
        assert await c.hooks.desk_sources.issue(public)==([],())
        projections.append((ref["resolved_target"],ref["resolved_part"],evidence.get("desk"),evidence.get("memory")))
    assert projections[0]==projections[1]


async def test_edit_while_two_requests_wait_never_attaches_an_old_reply(channels,monkeypatch):
    c=channels
    key=await c.drop("初稿")
    cache=c.page._hub_paths()[2]
    entered=asyncio.Event()
    release=asyncio.Event()
    async def write(**kwargs):
        entered.set()
        await release.wait()
        return "stale_reply"
    c.generate.side_effect=write
    observation=AsyncMock(wraps=c.soul.on_owner_message)
    monkeypatch.setattr(c.soul,"on_owner_message",observation)
    async def request(mid):
        return await call_real_page(c.page.page_desk_cat_reply,body={"note_id":key,"client_request_id":str(mid)})
    first=asyncio.create_task(request(1))
    await asyncio.wait_for(entered.wait(),5)
    second=asyncio.create_task(request(2))
    try:
        await asyncio.sleep(.06)
        def change():
            state=cache.load()
            assert state["items"][0]["id"]==key
            state["items"][0]["payload"]["text"]="改后"
            cache.save(state)
        await cache.run_write(change)
    finally:
        release.set()
        results=await asyncio.gather(first,second)
    assert [r[0] for r in results]==[409,409]
    assert observation.await_count==c.generate.await_count==1
    assert "stale_reply" not in str(cache.load_readonly())
    c.generate.side_effect=None
    status,result=await request(3)
    assert status==201 and "改后" in c.generate.call_args.kwargs["prompt"]
    assert observation.await_count==c.generate.await_count==2
    assert result["item"]["payload"]["reply_to_version"]==desk._desk_card_version(next(it for it in cache.load_readonly()["items"] if it["id"]==key))
    assert (await request(3))[0]==200 and observation.await_count==2


async def test_independent_rechange_of_mind_and_v1_v2_followup_with_unrelated_cards(
    channels,
):
    """#82 + #85: Owner and companion independently re-change preferences without overwriting
    each other, and explicit V1-vs-V2 follow-up survives 2 newer unrelated cards with replies."""
    c = channels
    now = time.time()

    # #82: Owner changes mind A -> B -> A2 independently of companion's preference B -> C
    owner_rev = None
    for mid, text, stamp in (
        ("own-1", "青瓷茶杯方案：主人最早选A款", now - 300),
        ("own-2", "青瓷茶杯方案：主人改选B款", now - 200),
        ("own-3", "青瓷茶杯方案：主人再次改回A2款_OWNER_FINAL_A2", now - 100),
    ):
        _, owner_rev = await revise(c, mid, text, text, stamp, owner_rev, "owner-cup-choice")

    cat_rev = None
    for mid, text, stamp in (
        ("cat-1", "青瓷茶杯方案：猫猫原本偏爱B款", now - 250),
        ("cat-2", "青瓷茶杯方案：猫猫现在改偏爱C款_CAT_FINAL_C", now - 50),
    ):
        _, cat_rev = await revise(c, mid, text, text, stamp, cat_rev, "cat-cup-pref")

    _, summary = await turn(c, "ask-82", "青瓷茶杯方案主人最后选哪款，猫猫自己偏爱哪款？")
    assert "OWNER_FINAL_A2" in summary
    assert "CAT_FINAL_C" in summary

    # #85: Drop V1 and V2 desk notes, then 2 newer unrelated cards that BOTH have replies
    v1 = await c.drop("青瓷茶杯_V1初版_KEEP_V1", token="cup-v1")
    await asyncio.sleep(0.02)
    v2 = await c.drop("青瓷茶杯_V2改版_KEEP_V2", token="cup-v2")
    await asyncio.sleep(0.02)
    u1 = await c.drop("超市购物清单_UNRELATED_1", token="unrel-shop")
    await call_real_page(
        c.page.page_desk_cat_reply,
        body={"note_id": u1, "client_request_id": "u1-rep"},
    )
    await asyncio.sleep(0.02)
    u2 = await c.drop("电影票根备忘_UNRELATED_2", token="unrel-movie")
    await call_real_page(
        c.page.page_desk_cat_reply,
        body={"note_id": u2, "client_request_id": "u2-rep"},
    )

    _, view = await c.ask(
        "ask-85-v1",
        text="你在书桌看到青瓷茶杯_V1初版了吗？和V2改版有什么区别？回条呢？",
    )
    body = str(view)
    assert "KEEP_V1" in body and v1 in body
    assert "KEEP_V2" in body and v2 in body
