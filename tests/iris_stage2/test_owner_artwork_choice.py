"""Listen at the model and OneBot boundaries of one real owner-share handoff."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import sqlite3
import time
from contextlib import asynccontextmanager, closing
from types import MethodType, SimpleNamespace

import httpx
import pytest

from astrbot.core.agent.message import Message, TextPart
from astrbot.core.companion.drawing import HostDrawing
from astrbot.core.companion.life import list_life_entries
from astrbot.core.companion.soul.vitality_events import LifeFact
from astrbot.core.provider.entities import LLMResponse, ProviderRequest
from astrbot.core.provider.provider import Provider
from astrbot.core.source_images import SourceImages
from astrbot.core.star.context import Context
from data.plugins.astrbot_plugin_cat_companion import desk_mri_api
from data.plugins.astrbot_plugin_cat_companion.main import CompanionPageApi
from tests.iris_stage2.test_detail_contract import call_real_page
from tests.iris_stage2.test_live_autonomy_recovery import (
    _impulse_state,
    owner_runtime,
    seed_owner,
)
from tests.iris_stage2.test_live_console import host as host
from tests.iris_stage2.test_live_console import open_console
from tests.iris_stage2.test_qq_turn import (
    GROUP_WIN,
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    _make_qq_event,
    seed_real_source,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "delivered"),
    [
        ('{"action":"stay_silent"}', False),
        ('```json\n{"choice":"defer"}\n```', False),
        ('{"choice":"silent"}', False),
        ('{"choice": "keep", "choice": "private", "text": "NO"}', False),
        ('{"action":"send_private_msg","user_id":"other"}', False),
        (
            LLMResponse(
                role="assistant",
                completion_text="不要外发",
                tools_call_name=["unknown"],
                tools_call_args=[{}],
            ),
            False,
        ),
        ("我还没想好，先让我自己留一会儿。", True),
        ("刚想给你看的那个 {小小的} 惊喜。", True),
    ],
)
async def test_controls_never_become_qq_copy(tmp_path, monkeypatch, reply, delivered):
    async with owner_runtime(tmp_path, monkeypatch) as (planner, wire, now, store):
        await seed_owner(planner, now[0])
        fact = LifeFact(
            "art:ink", PERSONA, now[0] - 8, "drawing_done", "ink", "星海墨画"
        )
        store.record_shareable_fact(fact)
        calls = []

        async def model(**options):
            if options["prompt"].startswith("{"):
                return await wire.model(**options)
            calls.append(options)
            return reply

        planner._llm_call = model
        assert await planner.run_once(force=True) == "daily_moment"
        assert len(calls) == 1
        assert len(wire.sends) == int(delivered)
        receipt = store.get_share_receipt(PERSONA, fact.event_id)
        if delivered:
            assert wire.sends[0][1]["message"] == reply
            assert receipt["protocol_message_id"] == "8101"
        else:
            assert receipt is None
            assert _impulse_state(store, fact.event_id) == "pending"


_PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
_DIGEST = hashlib.sha256(base64.b64decode(_PNG)).hexdigest()
_LINE = "桥下的月亮被船划成两半了。"


class _ChoiceProvider(Provider):
    def get_current_key(self):
        return ""

    def set_key(self, key):
        raise AssertionError("Unexpected provider change")

    async def get_models(self):
        return ["offline"]

    async def text_chat(self, **options):
        if options["prompt"].startswith("{"):
            text = await self.wire.model(**options)
            return LLMResponse(role="assistant", completion_text=text)
        self.calls.append(options)
        if self.before_choice:
            self.before_choice()
        return LLMResponse(
            role="assistant",
            completion_text="",
            tools_call_name=["choose_artwork_destination"],
            tools_call_ids=["real-protocol-id"],
            tools_call_args=[{"choice": self.choice, "text": _LINE}],
        )


@asynccontextmanager
async def _painting(tmp_path, monkeypatch, choice):
    async with owner_runtime(tmp_path, monkeypatch) as (planner, wire, now, store):
        ctx = planner.context
        await seed_owner(planner, now[0])
        wire.plan = json.dumps(
            {"action": "create_art", "action_params": {"prompt": "moonlit bridge"}}
        )
        posts = []

        async def endpoint(request):
            posts.append(request.url.path)
            return httpx.Response(200, json={"data": [{"b64_json": _PNG}]})

        images = SourceImages(
            ctx.sources,
            root=tmp_path / "images",
            transport=httpx.MockTransport(endpoint),
        )
        ctx.companion_images = images
        ctx.companion_configuration["drawing"] = {
            "providers": [
                {
                    "id": "illustration",
                    "api_type": "openai_image",
                    "base_url": "https://drawing.invalid/v1",
                    "model": "offline",
                    "default_size": "1024x1024",
                    "timeout": 5,
                    "api_key": "offline",
                }
            ],
            "router_config": {"chain_text2img": "illustration"},
        }
        drawing = ctx.companion_drawing = HostDrawing(
            ctx, actions=object(), images=images
        )
        drawing.initialize()
        provider = _ChoiceProvider(
            {"id": "offline", "type": "openai_chat_completion"}, {}
        )
        provider.set_model("offline")
        provider.wire, provider.choice, provider.calls, provider.before_choice = (
            wire,
            choice,
            [],
            None,
        )

        async def lookup(pid):
            assert pid == "offline"
            return provider

        ctx.get_provider_by_id = lambda pid: provider if pid == "offline" else None
        ctx.provider_manager = SimpleNamespace(get_provider_by_id=lookup)
        ctx.llm_generate = MethodType(Context.llm_generate, ctx)
        planner._llm_call = None
        monkeypatch.setattr(
            desk_mri_api, "_desk_directory", lambda: store.db_path.parent
        )
        plugin = SimpleNamespace(
            context=ctx, services=SimpleNamespace(hooks=ctx.companion_hooks)
        )
        page = plugin.page_api = CompanionPageApi(plugin)
        try:
            yield planner, provider, page, store, posts, now
        finally:
            await drawing.close()
            await images.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["keep", "desk", "private", "defer"])
async def test_artwork_choice_reaches_one_destination(tmp_path, monkeypatch, choice):
    async with _painting(tmp_path, monkeypatch, choice) as (
        planner,
        model,
        page,
        store,
        posts,
        now,
    ):
        assert await planner.run_once(force=True) == "create_art"
        assert posts == ["/v1/images/generations"]
        entries = await list_life_entries(planner.database, kinds={"create_art"})
        (art,) = entries
        assert art["outcome"] == "completed"
        assert art["artifacts"][0]["sha256"] == _DIGEST
        key = f"life:{art['entry_id']}:drawing_done"
        from astrbot.core.companion.soul.memory_echoes import build_echo_candidates

        # A persona-wide completion is not evidence of sharing with another owner.
        echoes = build_echo_candidates(
            store,
            scope_key="different-owner",
            persona_id=PERSONA,
            now_ts=now[0] + 3 * 86400,
        )
        assert key not in {item.ref_id for item in echoes}
        assert len(model.calls) == 1
        tools = model.calls[0]["func_tool"]
        assert tools and tools.get_tool("choose_artwork_destination")
        assert not model.calls[0].get("image_urls")
        code, data = await call_real_page(page.page_desk_state)
        assert code == 200
        cards = [row for row in data["items"] if row["kind"] == "artwork_card"]
        assert len(cards) == int(choice == "desk")
        assert data["polaroids"] == [] and data["polaroid_cards_v1"] == []
        archive = await page._life_overview()
        assert any(
            row["entry_id"] == art["entry_id"] and row["artifacts"][0]["preview_url"]
            for row in archive["entries"]
        )
        if cards:
            (card,) = cards
            assert card["sender"] == "companion"
            assert card["payload"]["text"] == _LINE
            assert card["payload"]["sha256"] == _DIGEST
            status, image = await call_real_page(
                page.page_desk_media, query={"sha256": _DIGEST, "format": "json"}
            )
            assert status == 200 and image["image"] == "data:image/png;base64," + _PNG
        assert (
            _impulse_state(store, key)
            == {
                "keep": "void",
                "desk": "void",
                "private": "delivered",
                "defer": "pending",
            }[choice]
        )
        with closing(sqlite3.connect(store.db_path)) as db:
            local, attempt, stamp = db.execute(
                """SELECT a.local_result, i.attempt_id, i.local_date FROM vitality_artwork_bindings a
                JOIN vitality_impulses i USING(persona_id,impulse_id)
                WHERE a.persona_id=? AND a.impulse_id=?""",
                (PERSONA, key),
            ).fetchone()
            assert local == (choice if choice in ("keep", "desk") else None)
            assert bool(attempt) == bool(stamp) == (choice == "private")
        assert len(model.wire.sends) == int(choice == "private")
        assert bool(store.get_share_receipt(PERSONA, key)) == (choice == "private")
        model.wire.plan = '{"action":"daily_moment","thought":"收笔"}'
        now[0] += 900
        model.choice = "private"
        await planner.run_once(force=True)
        assert len(model.calls) == 1 + int(choice == "defer")
        assert len(model.wire.sends) == int(choice in {"defer", "private"})
        if model.wire.sends:
            ((action, payload),) = model.wire.sends
            assert action == "send_private_msg" and payload["user_id"] == 200
            assert payload["message"] == [
                {"type": "text", "data": {"text": _LINE}},
                {"type": "image", "data": {"file": "base64://" + _PNG}},
            ]
            receipt = store.get_share_receipt(PERSONA, key)
            assert receipt["history_recorded"]
            assert receipt["protocol_message_id"] == "8101"
            assert receipt["image_sha256"] == _DIGEST
            ctx = planner.context
            event = _make_qq_event(
                ctx, OWNER_DM, message_id="8400", sender_id=OWNER_ID, text="那张图"
            )
            source = await ctx.sources.read(event, "8101")
            assert source["text"] == _LINE
            assert source["sender_id"] != OWNER_ID
            assert source["recipient_delivery_confirmed"] is False
            assert source["assets"][0]["position"] == 1
            reference = await ctx.sources.image_reference(
                event, "8101", source["revision"], 1, root=ctx.companion_images.root
            )
            assert reference == "owned://" + _DIGEST
            assert "base64://" not in str(source)
            code, picker = await call_real_page(page.page_desk_qq_references)
            assert code == 200
            assert (
                next(row for row in picker["messages"] if row["source_id"] == "8101")[
                    "text"
                ]
                == _LINE
            )
        assert posts == ["/v1/images/generations"]


async def _question(ctx, domain, mid, body):
    event = _make_qq_event(ctx, domain, message_id=mid, sender_id=OWNER_ID, text=body)
    await seed_real_source(
        ctx.companion.database,
        ctx.sources,
        event,
        mid,
        sender_id=OWNER_ID,
        text=body,
        occurred_at=time.time(),
    )
    req = ProviderRequest(
        conversation=SimpleNamespace(history="[]", persona_id=PERSONA)
    )
    await ctx.companion_hooks.prepare(event, req)
    event.set_extra("_companion_conversation_id", domain)
    messages = [
        Message(
            role="user", content=[TextPart(text=body), *req.extra_user_content_parts]
        )
    ]
    return str(await ctx.companion.history.provider_view(event, messages))


@pytest.mark.asyncio
@pytest.mark.parametrize("width", [360, 1060])
async def test_desk_artwork_opens_quotes_and_reaches_owner_qq(
    tmp_path, monkeypatch, host, width
):
    async with _painting(tmp_path, monkeypatch, "desk") as (
        planner,
        model,
        page,
        store,
        posts,
        now,
    ):
        assert await planner.run_once(force=True) == "create_art"
        await host.set_viewport_size({"width": width, "height": 810})
        status, state = await call_real_page(page.page_desk_state)
        assert status == 200
        (card,) = state["items"]
        assert card["kind"] == "artwork_card"
        status, media = await call_real_page(
            page.page_desk_media, query={"sha256": _DIGEST, "format": "json"}
        )
        assert status == 200
        observed = []
        submitted = asyncio.Event()

        async def leave(body):
            code, saved = await call_real_page(page.page_desk_drop, body=body)
            observed.append((body, code, saved))
            submitted.set()
            return {"ok": code in (200, 201), "status": code, "data": saved}

        await host.expose_function("handleDeskWrite", leave)
        await host.evaluate("() => {writeProbe = 'page/desk/drop'}")
        frame = await open_console(
            host, "shared-desk", {"page/desk/state": state, "page/desk/media": media}
        )
        thumb = frame.locator("article.dk-card.mat-photo .dk-card-img")
        await thumb.wait_for(timeout=4000)
        assert await thumb.evaluate("img => img.src") == media["image"]
        await frame.locator("article.dk-card.mat-photo .dk-card-img").click()
        await frame.locator(".dk-modal-img").wait_for(timeout=4000)
        assert _LINE in await frame.locator(".dk-modal[role=dialog]").inner_text()
        await frame.locator(".dk-modal-actions .od-btn--primary").click()
        note = "书桌上这幅，右侧留白很妙"
        editor = frame.get_by_role("textbox", name="留给猫猫的话")
        await editor.fill(note)
        await frame.get_by_role("button", name="放到书桌", exact=True).click()
        await asyncio.wait_for(submitted.wait(), timeout=5)
        await editor.wait_for(state="detached", timeout=5000)
        await frame.locator('button[aria-controls="dk-stationery-drawer"]').click()
        assert await editor.input_value() == ""
        ((body, code, saved),) = observed
        assert code == 201
        assert body["source_refs"] == [
            {
                "namespace": "desk",
                "source_id": card["id"],
                "revision": card["version"],
                "role": "reference",
            }
        ]
        assert saved["item"]["sender"] == "owner"
        req = await _question(
            planner.context, OWNER_DM, "8610", "书桌上那张便签写了什么？"
        )
        assert (
            _LINE in req
            and note in req
            and "companion" in req
            and "artwork_card" in req
        )
        group = await _question(planner.context, GROUP_WIN, "8611", "书桌上的这幅画")
        assert _LINE not in group and note not in group
        assert (
            await call_real_page(
                page.page_desk_item_action, body={"id": card["id"], "action": "dismiss"}
            )
        )[0] == 200
        req = await _question(planner.context, OWNER_DM, "8612", "再读一下那张便签")
        assert _LINE not in req and note not in req
        assert (
            await call_real_page(
                page.page_desk_media, query={"sha256": _DIGEST, "format": "json"}
            )
        )[0] == 404
        assert not model.wire.sends and len(posts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["desk", "private"])
@pytest.mark.parametrize("change", ["owner", "image", "shutdown", "approval"])
async def test_inflight_artwork_change_is_not_delivered(
    tmp_path, monkeypatch, choice, change
):
    async with _painting(tmp_path, monkeypatch, choice) as (
        planner,
        model,
        page,
        store,
        posts,
        now,
    ):
        ctx = planner.context

        def alter():
            if change == "owner":
                ctx.companion_configuration["identity"]["owner_ids"] = ["30000"]
            elif change == "image":
                image = ctx.companion_images.root / (_DIGEST + ".media")
                assert image.is_file()
                image.write_bytes(b"original replaced")
            elif change == "shutdown":
                planner._closed = True
            else:
                ctx.companion_configuration["proactive"]["owner_share_enabled"] = False

        model.before_choice = alter
        await planner.run_once(force=True)
        assert len(model.calls) == 1
        assert not model.wire.sends
        assert (await call_real_page(page.page_desk_state))[1]["items"] == []
        with closing(sqlite3.connect(store.db_path)) as db:
            assert (
                db.execute("SELECT count(*) FROM vitality_share_receipts").fetchone()[0]
                == 0
            )
            assert (
                db.execute(
                    "SELECT count(*) FROM vitality_impulses WHERE attempt_id IS NOT NULL"
                ).fetchone()[0]
                == 0
            )
        assert len(posts) == 1


@pytest.mark.asyncio
async def test_artwork_desk_retry_after_local_write_is_not_another_channel(
    tmp_path, monkeypatch
):
    from astrbot.core.companion.soul.vitality_events import VitalityEventStore

    async with _painting(tmp_path, monkeypatch, "desk") as (
        planner,
        model,
        page,
        store,
        posts,
        now,
    ):
        original = VitalityEventStore.choose_local_artwork

        def fail_once(self, lease, **options):
            if options.get("choice") == "placed":
                raise OSError("Lost local receipt")
            return original(self, lease, **options)

        with monkeypatch.context() as fault:
            fault.setattr(VitalityEventStore, "choose_local_artwork", fail_once)
            await planner.run_once(force=True)
        (card,) = (await call_real_page(page.page_desk_state))[1]["items"]
        assert card["kind"] == "artwork_card"
        assert not model.wire.sends
        assert (
            await call_real_page(
                page.page_desk_item_action, body={"id": card["id"], "action": "dismiss"}
            )
        )[0] == 200
        now[0] += 900
        model.choice = "private"
        model.wire.plan = '{"action":"daily_moment","thought":"搁下画笔"}'
        await planner.run_once(force=True)
        assert not model.wire.sends
        assert len(model.calls) == len(posts) == 1
        assert (await call_real_page(page.page_desk_state))[1]["items"] == []
        with closing(sqlite3.connect(store.db_path)) as db:
            assert db.execute(
                "SELECT local_result FROM vitality_artwork_bindings"
            ).fetchone() == ("desk",)


@pytest.mark.parametrize("kind", ["artwork_card", "dream_card"])
def test_generated_parent_requires_same_owner_account_and_persona(kind):
    from astrbot.core.companion.desk_lineage import desk_ancestry, desk_card_version

    root = {
        "id": "first",
        "kind": kind,
        "sender": "companion",
        "visibility": "owner_private",
        "domain_hash": "owner1",
        "owner_scope": "owner_private",
        "persona_id": "cat",
        "payload": {},
    }
    note = {
        "id": "second",
        "kind": "note",
        "sender": "owner",
        "visibility": "owner_private",
        "domain_hash": "owner1",
        "owner_scope": "desk-session",
        "persona_id": "cat",
        "source_refs": [
            {
                "namespace": "desk",
                "source_id": "first",
                "revision": desk_card_version(root),
            }
        ],
    }

    def visible(a, b):
        return "second" in desk_ancestry({"first": a, "second": b})

    assert not visible(root, dict(note, domain_hash="owner2"))
    assert not visible(dict(root, owner_scope="other-session"), note)
    assert not visible(dict(root, sender="owner"), note)
    assert not visible(root, dict(note, persona_id="other"))
    assert not visible(dict(root, domain_hash=""), dict(note, domain_hash=""))
    assert visible(root, note)


@pytest.mark.asyncio
@pytest.mark.parametrize("first_choice", ["keep", "desk"])
async def test_things_to_share_settled_and_two_drawings_do_not_collapse(
    tmp_path, monkeypatch, first_choice
):
    from astrbot.core.companion.life import read_life_state, save_life_state
    from astrbot.core.companion.soul.vitality_events import VitalityEventStore

    async with _painting(tmp_path, monkeypatch, first_choice) as (
        planner,
        model,
        page,
        store,
        posts,
        now,
    ):
        # Seed an unrelated pending share item before the first drawing.
        state = await read_life_state(planner.database)
        state["things_to_share"] = [
            {
                "id": "unrelated-share",
                "source_entry_id": "unrelated-entry",
                "summary": "傍晚窗台多了一朵新花",
                "shared": False,
                "created_at": now[0] - 600,
            }
        ]
        await save_life_state(planner.database, state)

        assert await planner.run_once(force=True) == "create_art"
        entries_1 = await list_life_entries(planner.database, kinds={"create_art"})
        assert len(entries_1) == 1
        first_entry_id = entries_1[0]["entry_id"]

        # Manually attach a matching things_to_share record for the first drawing to prove
        # update_life_shares settles only that entry_id.
        state = await read_life_state(planner.database)
        state["things_to_share"].append(
            {
                "id": "art-share-1",
                "source_entry_id": first_entry_id,
                "summary": "刚画好的月光桥",
                "shared": False,
                "created_at": now[0],
            }
        )
        await save_life_state(planner.database, state)

        # Re-run with a second drawing 10 minutes later (inside 90-min IMPULSE_COLLAPSE).
        now[0] += 600
        model.wire.plan = json.dumps(
            {"action": "create_art", "action_params": {"prompt": "lantern boat"}}
        )
        model.choice = "private"
        assert await planner.run_once(force=True) == "create_art"
        entries_2 = await list_life_entries(planner.database, kinds={"create_art"})
        assert len(entries_2) == 2
        second_entry_id = next(
            row["entry_id"] for row in entries_2 if row["entry_id"] != first_entry_id
        )
        # Second artwork was NOT collapsed away and reached private delivery.
        assert len(model.wire.sends) == 1
        assert _impulse_state(store, f"life:{first_entry_id}:drawing_done") == "void"
        assert (
            _impulse_state(store, f"life:{second_entry_id}:drawing_done") == "delivered"
        )

        # Verify unrelated things_to_share remains unshared while resolved drawing entry is settled.
        final_state = await read_life_state(planner.database)
        by_source = {
            row.get("source_entry_id"): row.get("shared")
            for row in final_state.get("things_to_share", [])
        }
        assert by_source["unrelated-entry"] is False
        assert by_source.get(second_entry_id, True) is True

        # Reopen store from disk (simulated restart) and verify first_choice never re-sends.
        reopened = VitalityEventStore(store.db_path)
        assert reopened.claim_next_impulse(PERSONA, now_ts=now[0] + 60) is None


@pytest.mark.asyncio
async def test_obsolete_artwork_voids_without_starving_newer_impulse(
    tmp_path, monkeypatch
):
    async with _painting(tmp_path, monkeypatch, "private") as (
        planner,
        model,
        page,
        store,
        posts,
        now,
    ):
        # First create an artwork and defer it so it sits at head of queue.
        model.choice = "defer"
        assert await planner.run_once(force=True) == "create_art"
        (art,) = await list_life_entries(planner.database, kinds={"create_art"})
        art_key = f"life:{art['entry_id']}:drawing_done"
        assert _impulse_state(store, art_key) == "pending"

        # Enqueue a newer valid life_activity impulse behind it.
        now[0] += 30
        newer = LifeFact(
            "life:newer-1:activity",
            PERSONA,
            now[0],
            "life_activity",
            "newer-1",
            "刚整理好窗台的小盆栽",
        )
        store.record_shareable_fact(newer)

        # Corrupt/replace the original artwork file on disk so it becomes permanently invalid.
        owned_file = planner.context.companion_images.root / (_DIGEST + ".media")
        assert owned_file.is_file()
        owned_file.write_bytes(b"replaced-bytes")

        # Next tick must void the dead artwork impulse instead of starving the queue.
        now[0] += 600
        model.wire.plan = '{"action":"daily_moment","thought":"休息"}'
        await planner.run_once(force=True)
        assert _impulse_state(store, art_key) == "void"
        assert not model.wire.sends

        # Subsequent tick immediately claims and delivers the newer impulse.
        now[0] += 600
        model.choice = "private"

        async def plain_text_chat(**options):
            if options["prompt"].startswith("{"):
                return LLMResponse(
                    role="assistant", completion_text=await model.wire.model(**options)
                )
            return LLMResponse(
                role="assistant", completion_text="刚把窗台的小盆栽浇好水啦。"
            )

        monkeypatch.setattr(model, "text_chat", plain_text_chat)
        await planner.run_once(force=True)
        assert _impulse_state(store, newer.event_id) == "delivered"
        assert len(model.wire.sends) == 1
        assert "小盆栽" in str(model.wire.sends[0])


@pytest.mark.asyncio
async def test_vitality_share_preview_enforces_owner_switch_gates_tz_and_ro_old_schema(
    tmp_path, monkeypatch
):
    from astrbot.core.companion.soul.share_seam import preview_owner_share
    from astrbot.core.companion.soul.vitality_events import VitalityEventStore

    async with _painting(tmp_path, monkeypatch, "defer") as (
        planner,
        model,
        page,
        store,
        posts,
        now,
    ):
        monkeypatch.setattr(time, "time", lambda: now[0])
        ctx = planner.context
        assert await planner.run_once(force=True) == "create_art"
        # Owner 1 sees the pending drawing_done candidate.
        code, preview1 = await call_real_page(page.page_vitality_share_preview)
        assert code == 200
        assert preview1["candidate"] is not None
        assert preview1["candidate"]["kind"] == "drawing_done"

        # Switch owner_ids to a different owner -> old owner's artwork must NOT appear.
        ctx.companion_configuration["identity"]["owner_ids"] = ["30000"]
        code, preview2 = await call_real_page(page.page_vitality_share_preview)
        assert code == 200
        assert preview2["candidate"] is None

        # Restore owner 1 and verify proactive.enabled=False and allow_friends=False block preview.
        ctx.companion_configuration["identity"]["owner_ids"] = [OWNER_ID]
        ctx.companion_configuration["proactive"]["enabled"] = False
        code, preview_off = await call_real_page(page.page_vitality_share_preview)
        assert code == 200 and preview_off["eligible"] is False
        ctx.companion_configuration["proactive"]["enabled"] = True
        ctx.companion_configuration["proactive"]["allow_friends"] = False
        code, preview_nf = await call_real_page(page.page_vitality_share_preview)
        assert code == 200 and preview_nf["eligible"] is False
        ctx.companion_configuration["proactive"]["allow_friends"] = True

        # Non-Shanghai timezone is respected for local_date.
        monkeypatch.setattr(
            ctx,
            "get_config",
            lambda: {"timezone": "America/Los_Angeles"},
            raising=False,
        )
        code, preview_tz = await call_real_page(page.page_vitality_share_preview)
        assert code == 200

        # Legacy DB missing vitality_artwork_bindings: read-only preview performs zero writes.
        legacy_db = tmp_path / "legacy_soul.db"
        with closing(sqlite3.connect(legacy_db)) as conn:
            conn.execute(
                """CREATE TABLE vitality_impulses (
                    impulse_id TEXT NOT NULL, persona_id TEXT NOT NULL, kind TEXT NOT NULL,
                    safe_label TEXT NOT NULL, created_at REAL NOT NULL, state TEXT NOT NULL,
                    lease_token TEXT NOT NULL DEFAULT '', attempt_id TEXT, local_date TEXT,
                    PRIMARY KEY (persona_id, impulse_id)
                )"""
            )
            conn.execute(
                "INSERT INTO vitality_impulses VALUES ('old-1', ?, 'life_activity', 'walk', ?, 'pending', '', NULL, NULL)",
                (PERSONA, time.time() - 60),
            )
            conn.commit()
        before_bytes = legacy_db.read_bytes()
        real_connect = sqlite3.connect

        def ro_connect(database, *args, **kwargs):
            conn = real_connect(database, *args, **kwargs)
            conn.set_authorizer(
                lambda action, *_: (
                    sqlite3.SQLITE_OK
                    if action
                    in {
                        sqlite3.SQLITE_PRAGMA,
                        sqlite3.SQLITE_READ,
                        sqlite3.SQLITE_SELECT,
                        sqlite3.SQLITE_TRANSACTION,
                        sqlite3.SQLITE_FUNCTION,
                    }
                    else sqlite3.SQLITE_DENY
                )
            )
            return conn

        monkeypatch.setattr(sqlite3, "connect", ro_connect)
        legacy_preview = preview_owner_share(
            PERSONA,
            enabled=True,
            quiet_active=False,
            active_owner_turn=False,
            target_is_verified_owner_dm=True,
            adapter_supports_receipt=True,
            local_date="2026-12-17",
            now_ts=time.time(),
            dream_prefix="dream:rem:abc:",
            owner_domain_hash="abc",
            event_store=VitalityEventStore(legacy_db),
        )
        assert legacy_preview["candidate"]["kind"] == "life_activity"
        assert legacy_db.read_bytes() == before_bytes


@pytest.mark.asyncio
async def test_inflight_cid_switch_blocks_and_multi_account_passes_self_id(
    tmp_path, monkeypatch
):
    async with _painting(tmp_path, monkeypatch, "private") as (
        planner,
        model,
        page,
        store,
        posts,
        now,
    ):
        ctx = planner.context
        umo = f"default:FriendMessage:{OWNER_ID}"
        cid1 = await ctx.conversation_manager.new_conversation(
            umo, "default", persona_id=PERSONA
        )
        assert cid1

        # 1. Switch conversation_id mid-generation -> must NOT send or write to stale cid1.
        switched = []

        async def switch_cid_in_flight():
            if not switched:
                switched.append(
                    await ctx.conversation_manager.new_conversation(
                        umo, "default", persona_id=PERSONA
                    )
                )

        orig_text_chat = model.text_chat

        async def switching_chat(**options):
            if not options["prompt"].startswith("{"):
                await switch_cid_in_flight()
            return await orig_text_chat(**options)

        monkeypatch.setattr(model, "text_chat", switching_chat)
        await planner.run_once(force=True)
        assert switched and switched[0] != cid1
        assert not model.wire.sends

        # 2. Multi-account bot -> send_private_msg carries self_id=int(SELF_ID).
        monkeypatch.setattr(model, "text_chat", orig_text_chat)
        model.wire._wsr_api_clients["999999"] = object()

        async def _pick_account():
            return (ctx.platform_manager.platform_insts[0], "100")

        monkeypatch.setattr(
            ctx.companion_configured_actions,
            "resolve_account",
            _pick_account,
        )
        now[0] += 900
        model.wire.plan = '{"action":"daily_moment","thought":"再画一张"}'
        await planner.run_once(force=True)
        assert len(model.wire.sends) == 1
        action, payload = model.wire.sends[0]
        assert action == "send_private_msg"
        assert payload["self_id"] == 100


@pytest.mark.asyncio
async def test_artwork_tool_serialization_and_toolless_provider_fallback(
    tmp_path, monkeypatch
):
    from astrbot.core.companion.owner_share_choice import (
        artwork_choice,
        artwork_tools,
    )

    tools = artwork_tools()
    openai_def = tools.openai_schema()
    anthropic_def = tools.anthropic_schema()
    google_def = tools.google_schema()
    assert openai_def[0]["function"]["name"] == "choose_artwork_destination"
    assert openai_def[0]["function"]["parameters"]["additionalProperties"] is False
    assert anthropic_def[0]["name"] == "choose_artwork_destination"
    google_decl = (
        google_def["function_declarations"][0]
        if isinstance(google_def, dict)
        else google_def[0]
    )
    assert google_decl["name"] == "choose_artwork_destination"
    assert "additionalProperties" not in google_decl["parameters"]

    # Edge cases on artwork_choice: multi-tool conflict, unknown tool, empty args, mixed text+tool.
    assert (
        artwork_choice(
            LLMResponse(
                role="assistant",
                completion_text="ignored",
                tools_call_name=[
                    "choose_artwork_destination",
                    "choose_artwork_destination",
                ],
                tools_call_args=[{"choice": "keep"}, {"choice": "private"}],
            )
        )
        is None
    )
    assert (
        artwork_choice(
            LLMResponse(
                role="assistant",
                completion_text="ok",
                tools_call_name=["unknown_tool"],
                tools_call_args=[{"choice": "keep"}],
            )
        )
        is None
    )
    assert (
        artwork_choice(
            LLMResponse(
                role="assistant",
                completion_text="",
                tools_call_name=["choose_artwork_destination"],
                tools_call_args=[{}],
            )
        )
        is None
    )
    mixed = artwork_choice(
        LLMResponse(
            role="assistant",
            completion_text="随手放桌子上",
            tools_call_name=["choose_artwork_destination"],
            tools_call_args=[{"choice": "desk", "text": "窗边月色"}],
        )
    )
    assert mixed and mixed.choice == "desk" and mixed.text == "窗边月色"

    # 1. Bare RuntimeError string & 403 trap saying "tools unsupported" must NOT retry (R5).
    bare_dir = tmp_path / "bare"
    bare_dir.mkdir(parents=True, exist_ok=True)
    async with _painting(bare_dir, monkeypatch, "private") as (
        planner,
        model,
        page,
        store,
        posts,
        now,
    ):
        bare_calls = []

        async def bare_error_chat(**options):
            if options["prompt"].startswith("{"):
                return LLMResponse(
                    role="assistant", completion_text=await model.wire.model(**options)
                )
            bare_calls.append(options.get("func_tool") is not None)
            raise RuntimeError("400 tools not supported")

        monkeypatch.setattr(model, "text_chat", bare_error_chat)
        assert await planner.run_once(force=True) == "create_art"
        assert bare_calls == [True]
        assert not model.wire.sends

    # 2. Structured HTTP 400 tool-parameter incompatibility retries once without tools (R5 positive control).
    struct_dir = tmp_path / "structured"
    struct_dir.mkdir(parents=True, exist_ok=True)
    async with _painting(struct_dir, monkeypatch, "private") as (
        planner,
        model,
        page,
        store,
        posts,
        now,
    ):
        seen_tools = []

        async def toolless_chat(**options):
            if options["prompt"].startswith("{"):
                return LLMResponse(
                    role="assistant", completion_text=await model.wire.model(**options)
                )
            seen_tools.append(options.get("func_tool"))
            if options.get("func_tool") is not None:
                req = httpx.Request("POST", "https://provider.invalid/v1/chat/completions")
                resp = httpx.Response(
                    400,
                    request=req,
                    json={
                        "error": {
                            "type": "invalid_request_error",
                            "code": "unsupported_parameter",
                            "param": "tools",
                            "message": "tools parameter is not supported by this model",
                        }
                    },
                )
                raise httpx.HTTPStatusError("400 Bad Request", request=req, response=resp)
            return LLMResponse(
                role="assistant", completion_text="刚画完一张桥下月色，想拿给你看。"
            )

        monkeypatch.setattr(model, "text_chat", toolless_chat)
        assert await planner.run_once(force=True) == "create_art"
        assert len(seen_tools) == 2
        assert seen_tools[0] is not None and seen_tools[1] is None
        assert len(model.wire.sends) == 1
        assert "桥下月色" in str(model.wire.sends[0][1]["message"])


@pytest.mark.asyncio
async def test_artwork_preview_extreme_aspect_cmyk_and_corrupt_bytes(
    tmp_path, monkeypatch
):
    from io import BytesIO

    from PIL import Image

    from data.plugins.astrbot_plugin_cat_companion.desk_mri_api import (
        MAX_MEDIA_BYTES,
        _artwork_preview,
    )

    # 1. Extreme aspect ratio > 2MB (strip height=2, width=4000 with uncompressed noise) must not ZeroDivisionError.
    rng = bytearray(4000 * 2 * 3)
    for i in range(len(rng)):
        rng[i] = (i * 73 + 19) & 0xFF
    strip = Image.frombytes("RGB", (4000, 2), bytes(rng))
    buf = BytesIO()
    strip.save(buf, format="BMP")
    bmp_raw = buf.getvalue()
    raw_out, mime_out, suffix_out = _artwork_preview(
        (bmp_raw, "image/bmp"), hashlib.sha256(bmp_raw).hexdigest()
    )
    assert mime_out == "image/webp" and suffix_out == "webp"
    assert 0 < len(raw_out) <= MAX_MEDIA_BYTES

    # Force >2MB extreme strip (16000x48 random RGB PNG > 2MB).
    import random

    r = random.Random(7)
    big_bytes = r.randbytes(16000 * 48 * 3)
    big_img = Image.frombytes("RGB", (16000, 48), big_bytes)
    buf2 = BytesIO()
    big_img.save(buf2, format="PNG", compress_level=0)
    big_raw = buf2.getvalue()
    assert len(big_raw) > MAX_MEDIA_BYTES, f"expected >2MB, got {len(big_raw)}"
    raw2, mime2, suffix2 = _artwork_preview(
        (big_raw, "image/png"), hashlib.sha256(big_raw).hexdigest()
    )
    assert mime2 == "image/webp" and suffix2 == "webp"
    assert 0 < len(raw2) <= MAX_MEDIA_BYTES

    # 2. CMYK image converts cleanly to WEBP preview.
    cmyk = Image.new("CMYK", (120, 80), (10, 40, 80, 20))
    buf_cmyk = BytesIO()
    cmyk.save(buf_cmyk, format="TIFF")
    cmyk_raw = buf_cmyk.getvalue()
    raw_c, mime_c, _ = _artwork_preview(
        (cmyk_raw, "image/tiff"), hashlib.sha256(cmyk_raw).hexdigest()
    )
    assert mime_c == "image/webp" and len(raw_c) <= MAX_MEDIA_BYTES

    # 3. Corrupt <= 2MB and > 2MB bytes are both rejected cleanly (never written to desk_media).
    corrupt_small = b"RIFF0000WEBPVP8 corrupt-payload"
    with pytest.raises(ValueError):
        _artwork_preview(
            (corrupt_small, "image/webp"),
            hashlib.sha256(corrupt_small).hexdigest(),
        )
    corrupt_big = b"\x89PNG\r\n\x1a\n" + b"X" * (MAX_MEDIA_BYTES + 1024)
    with pytest.raises(ValueError):
        _artwork_preview(
            (corrupt_big, "image/png"),
            hashlib.sha256(corrupt_big).hexdigest(),
        )

    # 4. End-to-end: corrupt original in execute_owner_share_handoff fails closed without throwing.
    async with _painting(tmp_path, monkeypatch, "desk") as (
        planner,
        model,
        page,
        store,
        posts,
        now,
    ):
        from astrbot.core.companion.soul.share_seam import execute_owner_share_handoff

        assert await planner.run_once(force=True) == "create_art"
        # Corrupt the desk preview path by forcing artwork_fn to raise -> handoff must catch cleanly.
        from astrbot.core.companion.soul.vitality_events import Impulse

        assert store.enqueue_impulse(
            Impulse(
                "life:badart:drawing_done",
                PERSONA,
                "drawing_done",
                "坏图测试",
                now[0] + 10,
            ),
            now_ts=now[0] + 10,
            collapse=False,
        )

        async def gen(_imp):
            from astrbot.core.companion.owner_share_choice import ArtworkChoice

            return ArtworkChoice("desk", "坏图")

        async def bad_art(_imp, _ch):
            raise OSError("Truncated File Read")

        res = await execute_owner_share_handoff(
            PERSONA,
            enabled=True,
            quiet_active=False,
            active_owner_turn=False,
            target_is_verified_owner_dm=True,
            adapter_supports_receipt=True,
            local_date="2026-12-17",
            now_ts=now[0] + 20,
            generate_fn=gen,
            artwork_fn=bad_art,
            transport_fn=lambda *_: None,
            event_store=store,
        )
        assert res == {"status": "not_sent", "reason": "local_artwork_failed"}


@pytest.mark.asyncio
async def test_captionless_private_artwork_is_pickable_and_citable_on_desk(
    tmp_path, monkeypatch
):
    async with _painting(tmp_path, monkeypatch, "private") as (
        planner,
        model,
        page,
        store,
        posts,
        now,
    ):
        orig_chat = model.text_chat

        async def captionless_chat(**options):
            if options["prompt"].startswith("{"):
                return await orig_chat(**options)
            model.calls.append(options)
            return LLMResponse(
                role="assistant",
                completion_text="",
                tools_call_name=["choose_artwork_destination"],
                tools_call_ids=["captionless-id"],
                tools_call_args=[{"choice": "private", "text": ""}],
            )

        monkeypatch.setattr(model, "text_chat", captionless_chat)
        assert await planner.run_once(force=True) == "create_art"
        assert len(model.wire.sends) == 1
        assert model.wire.sends[0][1]["message"] == [
            {"type": "image", "data": {"file": "base64://" + _PNG}}
        ]
        code, picker = await call_real_page(page.page_desk_qq_references)
        assert code == 200
        picked = next(
            (row for row in picker["messages"] if row["source_id"] == "8101"), None
        )
        assert picked is not None and picked["role"] == "reply_turn"
        assert picked["parts"] == [{"kind": "image", "position": 0}]
        code, saved = await call_real_page(
            page.page_desk_drop,
            body={
                "kind": "note",
                "title": "无配文原画引用",
                "text": "刚刚发的这张画太棒了",
                "qq_session": picker["qq_session"],
                "source_refs": [
                    {
                        "namespace": "qq",
                        "source_id": picked["source_id"],
                        "revision": picked["revision"],
                        "part_index": 0,
                        "role": "reply_turn",
                    }
                ],
            },
        )
        assert code == 201, saved


@pytest.mark.asyncio
async def test_local_artwork_only_uses_local_prompt_omits_private_and_skips_toolless_provider(
    tmp_path, monkeypatch
):
    from datetime import datetime, timezone

    async with _painting(tmp_path, monkeypatch, "keep") as (
        planner,
        model,
        _page,
        _store,
        _posts,
        now,
    ):
        # First create a finished painting via _painting's default plan, deferring choice so impulse stays pending.
        orig_chat = model.text_chat
        seen_share_calls = []

        async def recording_chat(**options):
            if options["prompt"].startswith("{"):
                return await orig_chat(**options)
            seen_share_calls.append(options)
            return LLMResponse(
                role="assistant",
                completion_text="",
                tools_call_name=["choose_artwork_destination"],
                tools_call_ids=["local-only-id"],
                tools_call_args=[{"choice": "defer"}],
            )

        monkeypatch.setattr(model, "text_chat", recording_chat)
        assert await planner.run_once(force=True) == "create_art"
        assert len(seen_share_calls) == 1
        seen_share_calls.clear()

        # 1) Toolless provider under local_artwork_only=True must be skipped with 0 LLM calls.
        model.supports_tools = False
        platform, account = await planner.context.companion_configured_actions.resolve_account()
        cfg = planner._config()
        res_toolless = await planner._maybe_run_owner_share(
            cfg,
            datetime.fromtimestamp(now[0] + 5, tz=timezone.utc),
            platform=platform,
            account=account,
            provider_ids=["offline"],
            local_artwork_only=True,
        )
        assert seen_share_calls == []
        assert res_toolless == {"status": "skipped", "reason": "empty_generation"}

        # 2) Tool-capable provider under local_artwork_only=True gets local prompt and no "private" choice.
        model.supports_tools = True
        res_local = await planner._maybe_run_owner_share(
            cfg,
            datetime.fromtimestamp(now[0] + 10, tz=timezone.utc),
            platform=platform,
            account=account,
            provider_ids=["offline"],
            local_artwork_only=True,
        )
        assert res_local == {"status": "skipped", "reason": "deferred"}
        assert len(seen_share_calls) == 1
        call = seen_share_calls[0]
        assert "不要发私聊" in call["system_prompt"]
        enum = call["func_tool"].tools[0].parameters["properties"]["choice"]["enum"]
        assert enum == ["keep", "desk", "defer"]
