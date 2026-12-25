"""Owner selects the real QQ image and reply in the desk iframe, then returns to chat."""

import asyncio

import pytest
from PIL import Image

from astrbot.core.source_manager import SourceObservation
from tests.iris_stage2.test_detail_contract import call_real_page
from tests.iris_stage2.test_live_console import host as host
from tests.iris_stage2.test_live_console import open_console
from tests.iris_stage2.test_qq_scheduler import scheduled_dialogue


@pytest.mark.asyncio
async def test_select_second_qq_image_and_actual_reply_in_browser(
    tmp_path, monkeypatch, host
):
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (
        runtime,
        pipeline,
        provider,
        times,
    ):
        provider.provider_config["modalities"] = ["text", "image"]
        images = []
        for name in ("red", "blue"):
            path = tmp_path / (name + ".png")
            Image.new("RGB", (8, 7), name).save(path)
            images.append(
                {"type": "image", "data": {"file": str(path), "url": path.as_uri()}}
            )
        original = "手绘画册，我先选了甲。"
        companion = "我还是偏爱乙的蓝色。"
        provider.response = {
            "choice": "continue",
            "delivery": "text",
            "reply": companion,
            "private": {},
        }
        first = await runtime.incoming_event(7601, original, images)
        await asyncio.wait_for(pipeline.execute(first), 16)
        assert len(runtime.generations) == 1
        assert str(runtime.generations[0]["contexts"]).count("data:image/") == 2
        assert first.get_extra("_host_conversation_reply_accepted")
        (sent_id,) = first.get_extra("_host_reply_text_ids")
        image_source = await runtime.sources.read(first, "7601")
        cat_source = await runtime.sources.read(first, sent_id)
        assert [i["position"] for i in image_source["assets"]] == [1, 2]
        assert cat_source["text"] == companion
        page = runtime.page
        api = {}

        def register(route, handler, methods, description):
            api[route] = handler

        runtime.ctx.register_web_api = register
        page.register_routes()
        read = api["/astrbot_plugin_cat_companion/page/desk/qq-references"]
        assert (await call_real_page(read, username=None))[0] == 401
        read_code, candidates = await call_real_page(read)
        assert read_code == 200, candidates
        assert {row["text"] for row in candidates["messages"]} == {original, companion}
        assert all(
            "url" not in str(row) and str(tmp_path) not in str(row)
            for row in candidates["messages"]
        )
        status, state = await call_real_page(page.page_desk_state)
        assert status == 200
        assert original not in str(state) and companion not in str(state)
        reads, writes, results = [], [], []

        async def read_chat():
            code, data = await call_real_page(read)
            reads.append((code, data))
            return {"ok": code == 200, "status": code, "data": data}

        async def drop(body):
            writes.append(body)
            code, data = await call_real_page(page.page_desk_drop, body=body)
            results.append((code, data))
            return {"ok": code in {200, 201}, "status": code, "data": data}

        await host.set_viewport_size({"width": 375, "height": 780})
        await host.expose_function("handleQQSources", read_chat)
        await host.expose_function("handleDeskWrite", drop)
        await host.evaluate("() => { writeProbe='page/desk/drop' }")
        frame = await open_console(host, "shared-desk", {"page/desk/state": state})
        trigger = frame.get_by_role("button", name="引用 QQ", exact=True)
        await trigger.wait_for(timeout=3000)
        assert not reads
        note = frame.get_by_role("textbox", name="桌上便签")
        text = "那我也改选第二张，留一张蓝靛纸条。"
        await note.fill(text)
        await trigger.click()
        picker = frame.get_by_role("dialog", name="引用 QQ 私聊")
        await picker.wait_for()
        await picker.get_by_text(companion, exact=True).wait_for(timeout=4000)
        assert reads[0][0] == 200 and str(tmp_path) not in str(reads[0][1])
        assert "data:image/" not in str(reads[0][1])
        assert not await picker.locator("img,video,audio").count()
        assert original in await picker.inner_text()
        assert await picker.evaluate("e=>e.scrollWidth<=e.clientWidth+2")
        await picker.get_by_role("checkbox", name="图片 2", exact=True).check()
        await picker.get_by_role("checkbox", name="猫猫的回复", exact=True).check()
        await picker.get_by_role("button", name="引用所选").click()
        assert not await picker.is_visible()
        assert not await picker.count()
        assert await note.input_value() == text
        await frame.get_by_role("button", name="留下便签", exact=True).click()
        await frame.wait_for_function(
            "!document.querySelector('.desk-note-input').value", timeout=6000
        )
        assert len(writes) == 1
        assert results[0][0] == 201
        actual = writes[0]["source_refs"]
        assert len(actual) == 2
        assert {
            "namespace": "qq",
            "role": "origin",
            "source_id": "7601",
            "revision": image_source["revision"],
            "part_index": 2,
        } in actual
        assert {
            "namespace": "qq",
            "role": "reply_turn",
            "source_id": sent_id,
            "revision": cat_source["revision"],
        } in actual
        assert "qq_session" in writes[0]
        assert companion not in str(writes) and original not in str(writes)
        note_id = results[0][1]["item"]["id"]
        code, detail = await call_real_page(
            page.page_experience_detail, query={"item_id": note_id}
        )
        assert (
            code == 200
            and text in str(detail)
            and detail["versions"][0]["source_refs"] == actual
        )

        provider.response = {
            "choice": "continue",
            "delivery": "text",
            "reply": "我收好了蓝靛纸条。",
            "private": {},
        }
        next_event = await runtime.incoming_event(7602, "我在桌上又选了哪张？")
        await asyncio.wait_for(pipeline.execute(next_event), 12)
        assert text in str(runtime.generations[-1])
        (derived_id,) = next_event.get_extra("_host_reply_text_ids")
        assert (await runtime.sources.read(next_event, derived_id))[
            "state"
        ] == "available"
        await trigger.click()
        await picker.get_by_text(companion, exact=True).wait_for(timeout=4000)
        await runtime.sources.record(
            SourceObservation(runtime.sources._scope(first), "7601", "revoke")
        )
        await picker.get_by_text(companion, exact=True).wait_for(
            state="detached", timeout=8500
        )
        assert original not in await frame.locator("body").text_content()
        assert companion not in await frame.locator("body").text_content()
        assert (await call_real_page(page.page_desk_drop, body=writes[0]))[0] in {
            403,
            409,
        }
        assert text not in str((await call_real_page(page.page_desk_state))[1])
        assert (await runtime.sources.read(next_event, derived_id))[
            "state"
        ] != "available"
        provider.response = {
            "choice": "silent",
            "delivery": "text",
            "reply": "",
            "private": {},
        }
        inquiry = await runtime.incoming_event(7603, "我之前的选图结果呢？")
        await asyncio.wait_for(pipeline.execute(inquiry), 12)
        assert len(runtime.generations) == 3
        later = str(runtime.generations[-1])
        assert all(word not in later for word in [original, companion, "蓝靛纸条"])
        assert (
            len([p for action, p in runtime.bot.sends if action == "send_private_msg"])
            == 2
        )


@pytest.mark.asyncio
async def test_qq_reference_session_and_archive_cannot_be_substituted(
    tmp_path, monkeypatch
):
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (
        runtime,
        pipeline,
        provider,
        times,
    ):
        provider.response = {
            "choice": "continue",
            "delivery": "text",
            "reply": "我也想挑一张。",
            "private": {},
        }
        first = await runtime.incoming_event(7621, "剪贴簿还有另外一张。")
        await asyncio.wait_for(pipeline.execute(first), 15)
        page = runtime.page
        manager = runtime.ctx.conversation_manager
        origin = first.unified_msg_origin
        read = page.page_desk_qq_references
        status, before = await call_real_page(read)
        assert status == 200
        source = next(row for row in before["messages"] if row["source_id"] == "7621")
        ref = {k: source[k] for k in ("source_id", "role", "revision")}
        payload = {
            "kind": "note",
            "text": "第二册的扉页。",
            "qq_session": before["qq_session"],
            "source_refs": [{**ref, "namespace": "qq"}],
        }
        session = await manager.new_conversation(
            origin, persona_id=first.get_extra("_trace_persona_id")
        )
        assert session != runtime.cid
        status, other = await call_real_page(read)
        assert status == 200 and other["messages"] == [] and "剪贴簿" not in str(other)
        assert other["qq_session"] and before["qq_session"] != other["qq_session"]
        assert (await call_real_page(page.page_desk_drop, body=payload))[0] == 409
        forged = {**payload, "qq_session": other["qq_session"]}
        assert (await call_real_page(page.page_desk_drop, body=forged))[0] in (403, 409)
        await manager.switch_conversation(origin, runtime.cid)
        misattributed = {
            **payload,
            "source_refs": [{**payload["source_refs"][0], "role": "reply_turn"}],
        }
        assert (await call_real_page(page.page_desk_drop, body=misattributed))[0] in (
            403,
            409,
        )
        assert "第二册" not in str((await call_real_page(page.page_desk_state))[1])
        assert (await call_real_page(page.page_desk_drop, body=payload))[0] == 201
        real_choices = runtime.ctx.companion.history.owner_qq_choices

        async def change_after_lookup(*args):
            result = await real_choices(*args)
            await manager.switch_conversation(origin, session)
            return result

        monkeypatch.setattr(
            runtime.ctx.companion.history, "owner_qq_choices", change_after_lookup
        )
        status, after = await call_real_page(read)
        assert status == 409 and "剪贴簿" not in str(after)


@pytest.mark.asyncio
async def test_only_open_current_dialog_may_render_qq_text(host):
    endpoint = "page/desk/qq-references"
    state = {"ok": True, "draft_scope": "first", "items": []}
    frame = await open_console(
        host, "shared-desk", {"page/desk/state": state}, hold=[endpoint]
    )
    trigger = frame.get_by_role("button", name="引用 QQ", exact=True)
    picker = frame.get_by_role("dialog", name="引用 QQ 私聊")
    await trigger.wait_for(timeout=4000)
    await trigger.click()
    await host.wait_for_function("pending.length === 1")
    await host.keyboard.press("Escape")
    await picker.wait_for(state="detached")
    assert await trigger.evaluate("e=>e===document.activeElement")
    await trigger.click()
    await host.wait_for_function("pending.length === 2")
    row = {
        "role": "origin",
        "text": "QQ_SECRET_1",
        "source_id": "91",
        "revision": "r91",
        "parts": [],
    }

    def data(scope, text):
        return {
            "ok": True,
            "messages": [{**row, "text": text}],
            "qq_session": "s",
            "draft_scope": scope,
        }

    async def respond(scope, text):
        await host.evaluate(
            "(v)=>answer(pending.shift().requestId,v)", data(scope, text)
        )

    await respond("first", "STALE_SECRET")
    await respond("second", "WRONG_OWNER")
    await picker.get_by_text("暂时无法确认消息，请稍后重试").wait_for(timeout=3000)
    assert "STALE_SECRET" not in await frame.locator("body").text_content()
    assert "WRONG_OWNER" not in await frame.locator("body").text_content()
    await picker.get_by_role("button", name="取消").click()
    await trigger.click()
    await host.wait_for_function("pending.length === 1")
    await respond("first", "QQ_SECRET_1")
    await picker.get_by_text("QQ_SECRET_1").wait_for(timeout=3000)
    await frame.evaluate("document.dispatchEvent(new CustomEvent('iris:auth-changed'))")
    await picker.wait_for(state="detached", timeout=3000)
    assert "QQ_SECRET_1" not in await frame.locator("body").text_content()
    assert "QQ_SECRET" not in await frame.evaluate(
        "JSON.stringify([localStorage,sessionStorage])"
    )


@pytest.mark.asyncio
async def test_desk_note_quoting_a_reply_to_an_earlier_desk_note(tmp_path, monkeypatch):
    async with scheduled_dialogue(tmp_path, monkeypatch, stream=False) as (
        runtime,
        pipeline,
        provider,
        _,
    ):
        text = "蓝鲸展览的两张票我选了周六。"
        answer = "我偏爱傍晚的场次。"
        initial = await runtime.incoming_event(7670, "晚上有空吗？")
        provider.response = {
            "choice": "silent",
            "delivery": "text",
            "reply": "",
            "private": {},
        }
        await asyncio.wait_for(pipeline.execute(initial), 14)
        page = runtime.page
        code, first = await call_real_page(
            page.page_desk_drop, body={"kind": "note", "text": text}
        )
        assert code == 201
        ev = await runtime.incoming_event(7671, "你看到桌上的票了？")
        provider.response = {
            "choice": "continue",
            "delivery": "text",
            "reply": answer,
            "private": {},
        }
        await asyncio.wait_for(pipeline.execute(ev), 14)
        assert text in str(runtime.generations[-1])
        (sent,) = ev.get_extra("_host_reply_text_ids")
        code, choices = await call_real_page(page.page_desk_qq_references)
        assert code == 200
        assert any(r["source_id"] == sent for r in choices["messages"])
        # A plain reconstructed window is insufficient. A reader from this
        # authenticated page must not authorize publication or a later request.
        from astrbot.core.companion.consolidation_schedule import build_domain_event
        from astrbot.core.companion.desk_sources import NAMESPACE

        ctx = runtime.ctx
        domain = ctx.companion.domain(ev)
        plain = build_domain_event(ctx, domain)
        assert (await runtime.sources.read(plain, sent))["state"] != "available"
        observed = []

        async def guard_check():
            if observed:
                (stale,) = observed
                assert (await runtime.sources.read(stale, sent))["state"] != "available"
            event = page._desk_read_event(
                ctx, domain, page._persona_id(), page._desk_owner_scope()
            )
            assert (
                event.message_obj.raw_message is None
                and not event.message_obj.message_id
            )
            assert (await runtime.sources.read(event, sent))["state"] == "available"
            key = first["item"]["id"]
            stamp = await runtime.sources.read_external_source(event, NAMESPACE, key)
            assert stamp["state"] == "available"
            native = await runtime.sources.read(event, "7671")
            with pytest.raises(ValueError):
                await runtime.sources.observe_external_source(
                    event,
                    NAMESPACE,
                    key,
                    stamp["payload"],
                    immutable=True,
                    grant_source=("7671", native["revision"]),
                )
            observed.append(event)
            return await page.page_desk_qq_references()

        assert (await call_real_page(guard_check))[0] == 200
        assert (await runtime.sources.read(observed[0], sent))["state"] != "available"
        assert (await call_real_page(guard_check))[0] == 200
        row = next(r for r in choices["messages"] if r["source_id"] == sent)
        second_text = "我刚把时间改到五点半。"
        body = {
            "kind": "note",
            "text": second_text,
            "qq_session": choices["qq_session"],
            "source_refs": [
                {
                    "namespace": "qq",
                    **{k: row[k] for k in ("source_id", "revision", "role")},
                }
            ],
        }
        code, created = await call_real_page(page.page_desk_drop, body=body)
        assert code == 201, created
        code, state = await asyncio.wait_for(call_real_page(page.page_desk_state), 6)
        assert code == 200 and second_text in str(state)
        code, choices = await asyncio.wait_for(
            call_real_page(page.page_desk_qq_references), 6
        )
        assert code == 200 and answer in str(choices)
        provider.response = {
            "choice": "silent",
            "delivery": "text",
            "reply": "",
            "private": {},
        }
        later = await runtime.incoming_event(7672, "傍晚场的安排呢？")
        await asyncio.wait_for(pipeline.execute(later), 14)
        assert second_text in str(runtime.generations[-1])
        code, _state = await call_real_page(
            page.page_desk_item_action,
            body={"action": "dismiss", "id": first["item"]["id"]},
        )
        assert code == 200
        assert (await runtime.sources.read(later, sent))["state"] != "available"
        assert second_text not in str((await call_real_page(page.page_desk_state))[1])
        after = await runtime.incoming_event(7673, "展览到底改到了几点？")
        await asyncio.wait_for(pipeline.execute(after), 14)
        assert all(
            part not in str(runtime.generations[-1])
            for part in (answer, text, second_text)
        )
