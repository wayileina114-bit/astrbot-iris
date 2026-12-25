"""Regression tests for personal_continuity group replay and video preparation."""

import asyncio
import hashlib
import io
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image
from sqlalchemy import update

import astrbot.core.astr_main_agent as ama
from astrbot.core.agent.message import (
    Message,
    TextPart,
    VideoSelection,
)
from astrbot.core.companion.continuity import (
    VISIBILITY as CONTINUITY_VISIBILITY,
)
from astrbot.core.companion.continuity import (
    continuity_scope,
)
from astrbot.core.db.po import CompanionHead, CompanionRevision, SourceHead
from astrbot.core.provider.entities import LLMResponse, ProviderRequest
from astrbot.core.source_images import SourceImages
from astrbot.core.source_visuals import (
    VIDEO_OVERVIEW_MAX_FRAMES,
    SourceVisuals,
    _downscale_static_frame,
)
from astrbot.core.utils.source_video import PreparedVideo
from astrbot.core.utils.source_visual import VisualFrame
from tests.iris_stage2.test_qq_turn import (
    GROUP_WIN,
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    SELF_ID,
    _make_qq_event,
    build_real_qq_runtime,
    seed_real_source,
)

GROUP_WIN_2 = f'["aiocqhttp","default","{SELF_ID}","{PERSONA}","GroupMessage","301"]'
FRIEND_DM_OTHER = f'["aiocqhttp","default","{SELF_ID}","{PERSONA}","FriendMessage","201"]'


async def _seed_owner_continuity_behavior(
    db,
    sources,
    context,
    *,
    source_id: str,
    entry_id: str,
    content: str,
):
    owner_dm_event = _make_qq_event(
        context,
        OWNER_DM,
        message_id=source_id,
        sender_id=OWNER_ID,
        text=content,
    )
    rev = await seed_real_source(
        db,
        sources,
        owner_dm_event,
        source_id,
        sender_id=OWNER_ID,
        text=content,
        occurred_at=time.time(),
    )
    payload = {
        "content": content,
        "memory_type": "behavior",
        "sensitivity": "private",
        "subject_id": OWNER_ID,
        "interpretation": "model_memory",
        "_behavior_key": f"key-{entry_id}",
    }
    async with db.get_db() as session:
        session.add(
            CompanionHead(
                domain=OWNER_DM,
                kind="memory",
                entry_id=entry_id,
                revision=1,
                allowed=True,
            )
        )
        session.add(
            CompanionRevision(
                domain=OWNER_DM,
                kind="memory",
                entry_id=entry_id,
                revision=1,
                payload=json.dumps(payload, ensure_ascii=False),
                source_refs=json.dumps(
                    [{"message_id": source_id, "revision": rev}],
                    ensure_ascii=False,
                ),
                created_at=time.time(),
            )
        )
        await session.commit()
    return owner_dm_event, rev


@pytest.mark.asyncio
async def test_group_personal_continuity_replay_preserves_public_replies_for_non_owner_and_poke(
    tmp_path, monkeypatch
):
    db, sources, companion, _soul, hooks, references = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx = companion.context
    ctx.companion_configuration = {
        "capability_activation": {"memory": True},
        "identity": {"owner_ids": [OWNER_ID]},
        "memory": {
            "enabled": True,
            "memory_injection": {"enabled": True},
            "visibility": {"owner_continuity_groups": ["300"]},
        },
    }
    nonce = companion.history._boot_nonce
    cid = "group-300-continuity-replay"
    try:
        owner_priv, _priv_rev = await _seed_owner_continuity_behavior(
            db,
            sources,
            ctx,
            source_id="500",
            entry_id="behavior-tone",
            content="记住在群里用轻松语气",
        )

        # Turn 1: Owner speaks in group 300; personal_continuity is recalled, issued,
        # injected, and bound to Turn 1's assistant reply.
        g_owner = _make_qq_event(
            ctx, GROUP_WIN, message_id="501", sender_id=OWNER_ID, text="看看这个视频"
        )
        g_owner.set_extra("_companion_conversation_id", cid)
        await seed_real_source(
            db, sources, g_owner, "501", sender_id=OWNER_ID, text="看看这个视频"
        )
        prep_owner = await companion.prepare(g_owner)
        g_owner.set_extra("_companion_prepared", prep_owner)
        g_owner.set_extra("_companion_hook_owner", hooks)
        recalled_owner = await companion.recall(g_owner, "轻松语气", for_injection=True)
        behavior_mem = next(
            item for item in recalled_owner if item["memory_id"] == "behavior-tone"
        )
        assert behavior_mem["visibility"] == CONTINUITY_VISIBILITY
        actor_refs = await references.issue(g_owner, [behavior_mem])
        g_owner.set_extra("_companion_injection_sources", (hooks, prep_owner, actor_refs))
        await companion.history.provider_view(g_owner, [])
        assert g_owner.get_extra("_companion_agy_authority_epoch") == f"{nonce}-0"

        history_msgs = [
            Message(role="user", content="看看这个视频"),
            Message(role="assistant", content="看清啦，视频里是用大尾巴当围巾！"),
        ]
        companion.history.bind_tail(g_owner, history_msgs, prefix_length=0)

        # Turn 2: Non-owner speaks in the same group 300.
        g_other = _make_qq_event(
            ctx, GROUP_WIN, message_id="502", sender_id="201", text="原来是尾巴呀"
        )
        g_other.set_extra("_companion_conversation_id", cid)
        await seed_real_source(
            db, sources, g_other, "502", sender_id="201", text="原来是尾巴呀"
        )
        prep_other = await companion.prepare(g_other)
        g_other.set_extra("_companion_prepared", prep_other)
        g_other.set_extra("_companion_hook_owner", hooks)

        # Non-owner still cannot read Owner's continuity memory live.
        async with db.get_db() as session:
            live_access = await sources.external_revision_access_in_session(
                session, g_other, actor_refs
            )
        assert not any(live_access.values())

        # Group history replay preserves Turn 1's public reply while bumping epoch
        # so the non-owner never shares the upstream session carrying Owner's raw injection.
        view_other = await companion.history.provider_view(g_other, list(history_msgs))
        assert [m.content for m in view_other] == [
            "看看这个视频",
            "看清啦，视频里是用大尾巴当围巾！",
        ]
        assert g_other.get_extra("_companion_agy_authority_epoch") == f"{nonce}-1"

        # Bind Turn 2's reply whose binding.base chains to Turn 1's continuity ref.
        history_msgs = [
            *view_other,
            Message(role="user", content="原来是尾巴呀"),
            Message(role="assistant", content="对呀，尾巴可是非卖品！"),
        ]
        companion.history.bind_tail(g_other, history_msgs, prefix_length=2)

        # Turn 3: Group poke notice (post_type="notice") from another member preserves
        # both replies AND reuses epoch 1 (no epoch thrashing).
        g_poke = _make_qq_event(
            ctx, GROUP_WIN, message_id="503", sender_id="202", text="[戳一戳]"
        )
        g_poke.message_obj.raw_message = {
            "post_type": "notice",
            "notice_type": "notify",
            "sub_type": "poke",
            "group_id": 300,
            "user_id": 202,
            "target_id": int(SELF_ID),
        }
        g_poke.set_extra("_companion_conversation_id", cid)
        await seed_real_source(
            db, sources, g_poke, "503", sender_id="202", text="[戳一戳]"
        )
        prep_poke = await companion.prepare(g_poke)
        g_poke.set_extra("_companion_prepared", prep_poke)
        g_poke.set_extra("_companion_hook_owner", hooks)

        # Live continuity remains strictly denied on notice/poke events.
        assert continuity_scope(companion, g_poke) is None
        assert not any(
            item.get("visibility") == CONTINUITY_VISIBILITY
            for item in await companion.recall(g_poke, "轻松语气", for_injection=True)
        )

        view_poke = await companion.history.provider_view(g_poke, list(history_msgs))
        assert [m.content for m in view_poke] == [
            "看看这个视频",
            "看清啦，视频里是用大尾巴当围巾！",
            "原来是尾巴呀",
            "对呀，尾巴可是非卖品！",
        ]
        assert g_poke.get_extra("_companion_agy_authority_epoch") == f"{nonce}-1"

        # Owner poke (post_type="notice") also preserves group history cleanly.
        g_owner_poke = _make_qq_event(
            ctx, GROUP_WIN, message_id="504", sender_id=OWNER_ID, text="[戳一戳]"
        )
        g_owner_poke.message_obj.raw_message = {
            "post_type": "notice",
            "notice_type": "notify",
            "sub_type": "poke",
            "group_id": 300,
            "user_id": int(OWNER_ID),
            "target_id": int(SELF_ID),
        }
        g_owner_poke.set_extra("_companion_conversation_id", cid)
        await seed_real_source(
            db, sources, g_owner_poke, "504", sender_id=OWNER_ID, text="[戳一戳]"
        )
        g_owner_poke.set_extra("_companion_prepared", await companion.prepare(g_owner_poke))
        g_owner_poke.set_extra("_companion_hook_owner", hooks)
        view_owner_poke = await companion.history.provider_view(
            g_owner_poke, list(history_msgs)
        )
        assert len(view_owner_poke) == 4
        assert g_owner_poke.get_extra("_companion_agy_authority_epoch") == f"{nonce}-1"

        # Turn 4: Revoking the underlying private origin strips the dependent replies
        # and bumps the authority epoch.
        async with db.get_db() as session:
            await session.execute(
                update(SourceHead)
                .where(
                    SourceHead.scope == sources._scope(owner_priv),
                    SourceHead.source_id == "500",
                )
                .values(allowed=False)
            )
            await session.commit()
        g_after_revoke = _make_qq_event(
            ctx, GROUP_WIN, message_id="505", sender_id="201", text="还在吗"
        )
        g_after_revoke.set_extra("_companion_conversation_id", cid)
        await seed_real_source(
            db, sources, g_after_revoke, "505", sender_id="201", text="还在吗"
        )
        g_after_revoke.set_extra(
            "_companion_prepared", await companion.prepare(g_after_revoke)
        )
        g_after_revoke.set_extra("_companion_hook_owner", hooks)
        view_after_revoke = await companion.history.provider_view(
            g_after_revoke, list(history_msgs)
        )
        # Both assistant replies dependent on the revoked continuity memory are stripped,
        # while the independent group user messages remain intact.
        assert [m.role for m in view_after_revoke] == ["user", "user"]
        assert [m.content for m in view_after_revoke] == [
            "看看这个视频",
            "原来是尾巴呀",
        ]
        assert (
            g_after_revoke.get_extra("_companion_agy_authority_epoch")
            == f"{nonce}-2"
        )
    finally:
        await hooks.close()
        await db.close()


@pytest.mark.asyncio
async def test_private_chat_and_cross_group_deny_personal_continuity_replay(
    tmp_path, monkeypatch
):
    db, sources, companion, _soul, hooks, references = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx = companion.context
    ctx.companion_configuration = {
        "capability_activation": {"memory": True},
        "identity": {"owner_ids": [OWNER_ID]},
        "memory": {
            "enabled": True,
            "memory_injection": {"enabled": True},
            "visibility": {"owner_continuity_groups": ["300", "301"]},
        },
    }
    try:
        await _seed_owner_continuity_behavior(
            db,
            sources,
            ctx,
            source_id="600",
            entry_id="behavior-nick",
            content="记住在群里叫我喵酱",
        )

        # Issue continuity ref in group 300.
        g300 = _make_qq_event(
            ctx, GROUP_WIN, message_id="601", sender_id=OWNER_ID, text="喵"
        )
        await seed_real_source(db, sources, g300, "601", sender_id=OWNER_ID, text="喵")
        prep300 = await companion.prepare(g300)
        g300.set_extra("_companion_prepared", prep300)
        g300.set_extra("_companion_hook_owner", hooks)
        recalled = await companion.recall(g300, "喵酱", for_injection=True)
        mem = next(m for m in recalled if m["memory_id"] == "behavior-nick")
        refs300 = await references.issue(g300, [mem])

        # Forged group replay flags on a private chat never unlock continuity_scope.
        priv_other = _make_qq_event(
            ctx, FRIEND_DM_OTHER, message_id="602", sender_id="201", text="hi"
        )
        priv_other.set_extra("_companion_history_replay", True)
        priv_other.set_extra("_companion_group_replay", True)
        priv_other.set_extra("_companion_hook_owner", hooks)
        assert continuity_scope(companion, priv_other, replay_actor=OWNER_ID) is None

        # Another group (301) cannot replay group 300's continuity ref.
        g301 = _make_qq_event(
            ctx, GROUP_WIN_2, message_id="603", sender_id="201", text="hi"
        )
        await seed_real_source(db, sources, g301, "603", sender_id="201", text="hi")
        g301.set_extra("_companion_prepared", await companion.prepare(g301))
        g301.set_extra("_companion_hook_owner", hooks)
        replay301 = companion.history._history_replay_event(g301)
        async with db.get_db() as session:
            cross_group = await sources.external_revision_access_in_session(
                session, replay301, refs300
            )
        assert not any(cross_group.values())

        # Removing owner from owner_ids revokes group 300 replay too.
        ctx.companion_configuration["identity"]["owner_ids"] = []
        g300_other = _make_qq_event(
            ctx, GROUP_WIN, message_id="604", sender_id="201", text="hi"
        )
        await seed_real_source(
            db, sources, g300_other, "604", sender_id="201", text="hi"
        )
        g300_other.set_extra("_companion_prepared", await companion.prepare(g300_other))
        g300_other.set_extra("_companion_hook_owner", hooks)
        replay300 = companion.history._history_replay_event(g300_other)
        async with db.get_db() as session:
            after_owner_removed = await sources.external_revision_access_in_session(
                session, replay300, refs300
            )
        assert not any(after_owner_removed.values())
    finally:
        await hooks.close()
        await db.close()


@pytest.mark.asyncio
async def test_video_timeout_marker_distinct_from_unavailable_and_budget_expansion(
    monkeypatch,
):
    # 1. Unconfigured budget expands for pending video bindings; explicit budget does not.
    default_budget = ama._MediaPreparationBudget(None)
    assert not default_budget.explicit
    assert default_budget.remaining == ama.DEFAULT_MEDIA_PREPARE_TIMEOUT_SECONDS

    marker = TextPart(text="[Video source: content awaiting source-bound preparation]")
    req = ProviderRequest(prompt="看看视频", extra_user_content_parts=[marker])
    event = SimpleNamespace(
        get_extra=lambda key, default=None: (
            (("m1", "r1", 0, marker),) if key == "_source_video_bindings" else default
        )
    )
    observed_remaining = []

    visual = object.__new__(SourceVisuals)

    async def fast_prepare_videos(ev, r, prov, *, skip_markers=()):
        observed_remaining.append(default_budget.remaining)
        marker.text = "[Video source evidence] ok"

    visual.prepare_videos = fast_prepare_videos
    ctx = SimpleNamespace(companion_visual=visual, companion_audio=None)
    provider = SimpleNamespace(
        get_model=lambda: "mock",
        provider_config={"modalities": ["text", "image"]},
    )

    monkeypatch.setattr(
        "astrbot.core.source_native_media.prepare_native_chat_media",
        AsyncMock(return_value=frozenset()),
    )
    await ama._prepare_bound_media(event, req, provider, ctx, default_budget)
    assert observed_remaining
    assert observed_remaining[0] > ama.DEFAULT_MEDIA_PREPARE_TIMEOUT_SECONDS
    assert observed_remaining[0] <= ama.DEFAULT_VIDEO_PREPARE_TIMEOUT_SECONDS

    # 2. Explicit budget stays capped and emits timeout-specific marker (not unavailable).
    explicit_budget = ama._MediaPreparationBudget(0.05)
    assert explicit_budget.explicit
    marker2 = TextPart(text="[Video source: content awaiting source-bound preparation]")
    req2 = ProviderRequest(prompt="看看视频", extra_user_content_parts=[marker2])
    event2 = SimpleNamespace(
        get_extra=lambda key, default=None: (
            (("m2", "r2", 0, marker2),) if key == "_source_video_bindings" else default
        )
    )

    async def stalled_prepare_videos(ev, r, prov, *, skip_markers=()):
        await asyncio.sleep(5.0)

    visual.prepare_videos = stalled_prepare_videos
    await ama._prepare_bound_media(event2, req2, provider, ctx, explicit_budget)
    assert (
        marker2.text
        == "[Video source: preparation timed out; video content has not been interpreted yet]"
    )
    assert marker2.text != "[Video source: original attachment unavailable]"

    # 3. Exhausted default budget is never resurrected.
    exhausted = ama._MediaPreparationBudget(None)
    exhausted.remaining = 0.0
    exhausted.expand_default_to(ama.DEFAULT_VIDEO_PREPARE_TIMEOUT_SECONDS)
    assert exhausted.remaining == 0.0


def test_video_overview_selection_caps_long_videos_and_preserves_short():
    visual = object.__new__(SourceVisuals)
    visual.context = SimpleNamespace(
        companion_configuration={"video": {"video_caption_frame_count": 4}}
    )
    assert visual._video_overview_selection(5_000) == VideoSelection(sample_count=5)
    assert visual._video_overview_selection(12_000) == VideoSelection(sample_count=12)
    assert visual._video_overview_selection(30_000) == VideoSelection(sample_count=10)
    assert visual._video_overview_selection(61_000) == VideoSelection(
        sample_count=VIDEO_OVERVIEW_MAX_FRAMES
    )
    assert visual._video_overview_selection(245_000) == VideoSelection(
        sample_count=VIDEO_OVERVIEW_MAX_FRAMES
    )
    assert visual._video_overview_selection(None) == VideoSelection(sample_count=4)
    assert visual._video_overview_selection(0) == VideoSelection(sample_count=4)


def test_downscale_static_frame_compresses_oversized_and_large_video_pngs():
    small_buf = io.BytesIO()
    Image.new("RGB", (32, 32), (10, 20, 30)).save(small_buf, format="PNG")
    small_bytes = small_buf.getvalue()
    out_small, mime_small = _downscale_static_frame(
        small_bytes, "image/png", (32, 32), 1280, compress_large_png=True
    )
    assert out_small == small_bytes
    assert mime_small == "image/png"

    big_img = Image.effect_noise((1920, 1080), 80.0).convert("RGB")
    big_buf = io.BytesIO()
    big_img.save(big_buf, format="PNG")
    big_bytes = big_buf.getvalue()
    out_big, mime_big = _downscale_static_frame(
        big_bytes, "image/png", (1920, 1080), 1280, compress_large_png=True
    )
    assert mime_big == "image/jpeg"
    assert len(out_big) < len(big_bytes)
    with Image.open(io.BytesIO(out_big)) as decoded:
        assert max(decoded.size) <= 1280

    hd_img = Image.effect_noise((1280, 720), 80.0).convert("RGB")
    hd_buf = io.BytesIO()
    hd_img.save(hd_buf, format="PNG")
    hd_bytes = hd_buf.getvalue()
    assert len(hd_bytes) > 256 * 1024
    out_hd, mime_hd = _downscale_static_frame(
        hd_bytes, "image/png", (1280, 720), 1280, compress_large_png=True
    )
    assert mime_hd == "image/jpeg"
    assert len(out_hd) < len(hd_bytes)


@pytest.mark.asyncio
async def test_same_group_same_video_reuses_completed_caption_with_revocation_and_isolation(
    tmp_path, monkeypatch
):
    db, sources, companion, _soul, hooks, _refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx = companion.context

    # Create a real local video file and a real PNG frame on disk.
    video_file = tmp_path / "nya.mp4"
    video_bytes = b"\x00\x00\x00\x18ftypisom" + b"nya-video-payload" * 32
    video_file.write_bytes(video_bytes)

    frame_file = tmp_path / "frame1.png"
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (120, 180, 220)).save(buf, format="PNG")
    frame_bytes = buf.getvalue()
    frame_file.write_bytes(frame_bytes)
    frame_sha = hashlib.sha256(frame_bytes).hexdigest()

    images = SourceImages(
        sources,
        root=tmp_path / "media",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, content=video_bytes)
        ),
    )
    ctx.companion_images = images
    visual = SourceVisuals(ctx, images)
    ctx.companion_visual = visual

    caption_provider_a = SimpleNamespace(
        get_model=lambda: "gemini-4-neon",
        provider_config={
            "api_base": "http://127.0.0.1:8000",
            "modalities": ["text", "image"],
        },
    )
    caption_provider_b = SimpleNamespace(
        get_model=lambda: "gemini-4-hydrogen",
        provider_config={
            "api_base": "http://127.0.0.1:8000",
            "modalities": ["text", "image"],
        },
    )
    main_provider = SimpleNamespace(
        get_model=lambda: "gemini-helium",
        provider_config={
            "api_base": "http://127.0.0.1:8000",
            "modalities": ["text", "image"],
        },
    )
    providers = {
        "video-a": caption_provider_a,
        "video-b": caption_provider_b,
    }
    ctx.get_provider_by_id = lambda pid: providers.get(pid)
    ctx.get_config = lambda umo=None: {"provider_settings": {}}
    ctx.companion_configuration = {
        "capability_activation": {"video": True},
        "video": {
            "enabled": True,
            "mode": "auto",
            "video_caption_provider_id": "video-a",
            "video_caption_prompt": "describe video",
            "video_caption_use_current_question": True,
        },
    }

    llm_calls = []

    async def fake_llm_generate(**kwargs):
        llm_calls.append(kwargs)
        return LLMResponse(
            role="assistant",
            completion_text=f"视频里是一只猫猫把大尾巴绕在脖子上当围巾 (call #{len(llm_calls)})",
        )

    ctx.llm_generate = fake_llm_generate

    monkeypatch.setattr(
        "astrbot.core.utils.source_media_probe.probe_media",
        AsyncMock(return_value={"duration_ms": 61_000.0, "has_audio": False}),
    )

    async def fake_video_frames(
        event,
        source_id,
        revision,
        position,
        *,
        start_ms=0,
        end_ms=None,
        sample_count=None,
        namespace="platform",
        timeout=35,
        max_bytes=256 * 1024 * 1024,
    ):
        resource = await images.resource(
            event, source_id, revision, position, kind="video", namespace=namespace
        )
        return PreparedVideo(
            original_path=resource.path,
            original_sha256=resource.sha256,
            frames=(
                VisualFrame(
                    path=frame_file,
                    sha256=frame_sha,
                    media_type="image/png",
                    width=64,
                    height=64,
                    index=0,
                    start_ms=0.0,
                    duration_ms=1000.0,
                ),
            ),
            source_frame_count=1830,
            has_audio=False,
            origin_ms=0.0,
            start_ms=float(start_ms),
            end_ms=float(end_ms) if end_ms is not None else None,
            coverage="sampled_frames",
        )

    monkeypatch.setattr(images, "video_frames", fake_video_frames)

    async def seed_video_msg(*, window: str, sender: str, mid: str, position: int = 0):
        ev = _make_qq_event(ctx, window, message_id=mid, sender_id=sender, text="[视频]")
        rev = await seed_real_source(
            db,
            sources,
            ev,
            mid,
            sender_id=sender,
            sender_name=f"user-{sender}",
            text="[视频]",
            assets=[
                {
                    "kind": "Video",
                    "position": position,
                    "reference": "https://media.example/nya.mp4",
                }
            ],
            occurred_at=time.time(),
        )
        return ev, rev

    try:
        # 1. Group 300 Turn 1 (msg 701, pos 0): cold miss -> calls llm_generate once.
        ev1, rev1 = await seed_video_msg(
            window=GROUP_WIN, sender="201", mid="701", position=0
        )
        marker1 = TextPart(text="[Video source: content awaiting source-bound preparation]")
        ev1.set_extra("_source_video_bindings", (("701", rev1, 0, marker1),))
        req1 = ProviderRequest(prompt="猫猫会这招吗？", extra_user_content_parts=[marker1])
        await visual.prepare_videos(ev1, req1, main_provider)
        assert len(llm_calls) == 1
        assert any("<video_caption>" in p.text for p in req1.extra_user_content_parts)

        # 2. Group 300 Turn 2 (msg 702, pos 1, same nya.mp4 bytes): reuses msg 701 caption!
        ev2, rev2 = await seed_video_msg(
            window=GROUP_WIN, sender=OWNER_ID, mid="702", position=1
        )
        marker2 = TextPart(text="[Video source: content awaiting source-bound preparation]")
        ev2.set_extra("_source_video_bindings", (("702", rev2, 1, marker2),))
        req2 = ProviderRequest(prompt="", extra_user_content_parts=[marker2])
        await visual.prepare_videos(ev2, req2, main_provider)
        assert len(llm_calls) == 1  # Reused without a second LLM call!

        caption_part2 = next(
            p for p in req2.extra_user_content_parts if "<video_caption>" in p.text
        )
        parsed2 = json.loads(
            caption_part2.text.removeprefix("<video_caption>").removesuffix(
                "</video_caption>"
            )
        )
        assert "reused_from" not in parsed2
        assert parsed2["source_id"] == "702"
        assert "大尾巴" in parsed2["text"]
        assert {ref.source_id for ref in caption_part2.source_refs} == {"701", "702"}
        assert ("701", rev1) in req2.context_source_ids

        # 3. Different group 301 (msg 703, same nya.mp4 bytes): MUST NOT reuse group 300 caption.
        ev3, rev3 = await seed_video_msg(
            window=GROUP_WIN_2, sender=OWNER_ID, mid="703", position=0
        )
        marker3 = TextPart(text="[Video source: content awaiting source-bound preparation]")
        ev3.set_extra("_source_video_bindings", (("703", rev3, 0, marker3),))
        req3 = ProviderRequest(prompt="看看", extra_user_content_parts=[marker3])
        await visual.prepare_videos(ev3, req3, main_provider)
        assert len(llm_calls) == 2

        # 4. Switching caption provider model in group 300: MUST NOT reuse old model's caption.
        ctx.companion_configuration["video"]["video_caption_provider_id"] = "video-b"
        ev4, rev4 = await seed_video_msg(
            window=GROUP_WIN, sender=OWNER_ID, mid="704", position=0
        )
        marker4 = TextPart(text="[Video source: content awaiting source-bound preparation]")
        ev4.set_extra("_source_video_bindings", (("704", rev4, 0, marker4),))
        req4 = ProviderRequest(prompt="看看", extra_user_content_parts=[marker4])
        await visual.prepare_videos(ev4, req4, main_provider)
        assert len(llm_calls) == 3

        # 5. Revoking original msg 701 prevents reuse under provider video-a.
        ctx.companion_configuration["video"]["video_caption_provider_id"] = "video-a"
        async with db.get_db() as session:
            await session.execute(
                update(SourceHead)
                .where(
                    SourceHead.scope == sources._scope(ev1),
                    SourceHead.source_id == "701",
                )
                .values(allowed=False)
            )
            await session.commit()
        ev5, rev5 = await seed_video_msg(
            window=GROUP_WIN, sender=OWNER_ID, mid="705", position=0
        )
        marker5 = TextPart(text="[Video source: content awaiting source-bound preparation]")
        ev5.set_extra("_source_video_bindings", (("705", rev5, 0, marker5),))
        req5 = ProviderRequest(prompt="看看", extra_user_content_parts=[marker5])
        await visual.prepare_videos(ev5, req5, main_provider)
        assert len(llm_calls) == 4

        # 6. Genuine missing/corrupt attachment STILL reports original attachment unavailable.
        ev6, rev6 = await seed_video_msg(
            window=GROUP_WIN, sender=OWNER_ID, mid="706", position=0
        )
        marker6 = TextPart(text="[Video source: content awaiting source-bound preparation]")
        ev6.set_extra("_source_video_bindings", (("706", rev6, 0, marker6),))
        req6 = ProviderRequest(prompt="看看", extra_user_content_parts=[marker6])
        monkeypatch.setattr(
            images, "probe", AsyncMock(side_effect=OSError("missing local media"))
        )
        await visual.prepare_videos(ev6, req6, main_provider)
        assert marker6.text == "[Video source: original attachment unavailable]"
    finally:
        await visual.close()
        await images.close()
        await hooks.close()
        await db.close()


@pytest.mark.asyncio
async def test_recent_continuity_context_open_task_and_missing_actor_rejection(
    tmp_path, monkeypatch
):
    db, sources, companion, _soul, hooks, references = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx = companion.context
    ctx.companion_configuration = {
        "capability_activation": {"memory": True},
        "identity": {"owner_ids": [OWNER_ID]},
        "memory": {
            "enabled": True,
            "memory_capture": {"enabled": True, "capture_user_messages": True},
            "memory_injection": {"enabled": True},
            "visibility": {"owner_continuity_groups": ["300"]},
        },
    }
    try:
        # 1. Seed an explicit owner private group instruction (recent_continuity_context).
        priv_instr_ev = _make_qq_event(
            ctx,
            OWNER_DM,
            message_id="800",
            sender_id=OWNER_ID,
            text="在群300里，以后叫我猫主子",
        )
        priv_instr_rev = await seed_real_source(
            db,
            sources,
            priv_instr_ev,
            "800",
            sender_id=OWNER_ID,
            text="在群300里，以后叫我猫主子",
            occurred_at=time.time(),
        )
        # 2. Seed an owner private open_task without _continuity_group (depends on owner_continuity_groups).
        priv_task_ev = _make_qq_event(
            ctx,
            OWNER_DM,
            message_id="801",
            sender_id=OWNER_ID,
            text="记得提醒我买猫粮",
        )
        priv_task_rev = await seed_real_source(
            db,
            sources,
            priv_task_ev,
            "801",
            sender_id=OWNER_ID,
            text="记得提醒我买猫粮",
            occurred_at=time.time(),
        )
        async with db.get_db() as session:
            session.add(
                CompanionHead(
                    domain=OWNER_DM,
                    kind="reflection",
                    entry_id="recent-instr-1",
                    revision=1,
                    allowed=True,
                )
            )
            session.add(
                CompanionRevision(
                    domain=OWNER_DM,
                    kind="reflection",
                    entry_id="recent-instr-1",
                    revision=1,
                    payload=json.dumps(
                        {"scope": sources._scope(priv_instr_ev)},
                        ensure_ascii=False,
                    ),
                    source_refs=json.dumps(
                        [{"message_id": "800", "revision": priv_instr_rev}],
                        ensure_ascii=False,
                    ),
                    created_at=time.time(),
                )
            )
            session.add(
                CompanionHead(
                    domain=OWNER_DM,
                    kind="memory",
                    entry_id="open-task-1",
                    revision=1,
                    allowed=True,
                )
            )
            session.add(
                CompanionRevision(
                    domain=OWNER_DM,
                    kind="memory",
                    entry_id="open-task-1",
                    revision=1,
                    payload=json.dumps(
                        {
                            "content": "记得提醒我买猫粮",
                            "memory_type": "open_task",
                            "sensitivity": "private",
                            "subject_id": OWNER_ID,
                            "interpretation": "model_memory",
                            "_continuity_key": "task-catfood",
                            "continuity_status": "open",
                        },
                        ensure_ascii=False,
                    ),
                    source_refs=json.dumps(
                        [{"message_id": "801", "revision": priv_task_rev}],
                        ensure_ascii=False,
                    ),
                    created_at=time.time(),
                )
            )
            await session.commit()

        # Owner speaks in group 300 and cites both recent_continuity_context and open_task.
        g_owner = _make_qq_event(
            ctx, GROUP_WIN, message_id="802", sender_id=OWNER_ID, text="猫主子 猫粮"
        )
        await seed_real_source(
            db, sources, g_owner, "802", sender_id=OWNER_ID, text="猫主子 猫粮"
        )
        prep_owner = await companion.prepare(g_owner)
        g_owner.set_extra("_companion_prepared", prep_owner)
        g_owner.set_extra("_companion_hook_owner", hooks)
        recalled = await companion.recall(g_owner, "猫主子 猫粮", for_injection=True)
        recent_mem = next(
            item for item in recalled if item["memory_id"] == "recent-instr-1"
        )
        task_mem = next(
            item for item in recalled if item["memory_id"] == "open-task-1"
        )
        recent_refs = await references.issue(g_owner, [recent_mem])
        task_refs = await references.issue(g_owner, [task_mem])

        # Non-owner and Poke group replay BOTH preserve recent_continuity_context & open_task.
        g_other = _make_qq_event(
            ctx, GROUP_WIN, message_id="803", sender_id="201", text="hi"
        )
        await seed_real_source(db, sources, g_other, "803", sender_id="201", text="hi")
        g_other.set_extra("_companion_prepared", await companion.prepare(g_other))
        g_other.set_extra("_companion_hook_owner", hooks)
        replay_other = companion.history._history_replay_event(g_other)

        g_poke = _make_qq_event(
            ctx, GROUP_WIN, message_id="804", sender_id="202", text="[戳一戳]"
        )
        g_poke.message_obj.raw_message = {
            "post_type": "notice",
            "notice_type": "notify",
            "sub_type": "poke",
            "group_id": 300,
            "user_id": 202,
            "target_id": int(SELF_ID),
        }
        await seed_real_source(
            db, sources, g_poke, "804", sender_id="202", text="[戳一戳]"
        )
        g_poke.set_extra("_companion_prepared", await companion.prepare(g_poke))
        g_poke.set_extra("_companion_hook_owner", hooks)
        replay_poke = companion.history._history_replay_event(g_poke)

        async with db.get_db() as session:
            assert all(
                (
                    await sources.external_revision_access_in_session(
                        session, replay_other, (*recent_refs, *task_refs)
                    )
                ).values()
            )
            assert all(
                (
                    await sources.external_revision_access_in_session(
                        session, replay_poke, (*recent_refs, *task_refs)
                    )
                ).values()
            )

        # Toggling capture_user_messages off revokes recent_continuity_context replay.
        ctx.companion_configuration["memory"]["memory_capture"][
            "capture_user_messages"
        ] = False
        async with db.get_db() as session:
            recent_after_toggle = await sources.external_revision_access_in_session(
                session, replay_other, recent_refs
            )
        assert not any(recent_after_toggle.values())

        # Removing "300" from owner_continuity_groups revokes private open_task replay.
        ctx.companion_configuration["memory"]["visibility"][
            "owner_continuity_groups"
        ] = []
        async with db.get_db() as session:
            task_after_unapprove = await sources.external_revision_access_in_session(
                session, replay_other, task_refs
            )
        assert not any(task_after_unapprove.values())

        # Malformed personal_continuity payload missing memory_actor is denied even for Owner replay.
        replay_owner = companion.history._history_replay_event(g_owner)
        malformed_payload = {
            "source_kind": "memory_interpretation",
            "memory_domain": GROUP_WIN,
            "memory_kind": "personal_continuity",
            "memory_refs": [{"memory_id": "open-task-1", "revision": 1}],
        }
        assert not references(
            replay_owner,
            {"payload": malformed_payload},
            {"persona_id": PERSONA},
        )
    finally:
        await hooks.close()
        await db.close()


@pytest.mark.asyncio
async def test_prepare_bound_media_expands_before_native_and_tracks_spent_budget(
    monkeypatch,
):
    # 1. Active video binding expands unconfigured budget BEFORE stage == "native"
    # and deducts time spent in native instead of granting a fresh 90s at stage == "video".
    budget = ama._MediaPreparationBudget(None)
    marker = TextPart(text="[Video source: content awaiting source-bound preparation]")
    req = ProviderRequest(prompt="看看", extra_user_content_parts=[marker])
    event = SimpleNamespace(
        get_extra=lambda key, default=None: (
            (("m1", "r1", 0, marker),) if key == "_source_video_bindings" else default
        )
    )
    visual = object.__new__(SourceVisuals)
    seen = {}

    async def fake_native(
        ev,
        r,
        prov,
        *,
        video,
        audio,
        history_text=None,
        remaining_bytes=None,
        media_budget=None,
    ):
        seen["native_remaining"] = media_budget.remaining
        await asyncio.sleep(0.05)
        return frozenset()

    async def fake_prepare_videos(ev, r, prov, *, skip_markers=()):
        seen["video_remaining"] = budget.remaining
        marker.text = "[Video source evidence] ok"

    visual.prepare_videos = fake_prepare_videos
    ctx = SimpleNamespace(companion_visual=visual, companion_audio=None)
    provider = SimpleNamespace(
        get_model=lambda: "mock",
        provider_config={"modalities": ["text", "image"]},
    )
    monkeypatch.setattr(
        "astrbot.core.source_native_media.prepare_native_chat_media", fake_native
    )
    await ama._prepare_bound_media(event, req, provider, ctx, budget)
    assert seen["native_remaining"] > ama.DEFAULT_MEDIA_PREPARE_TIMEOUT_SECONDS
    assert seen["native_remaining"] <= ama.DEFAULT_VIDEO_PREPARE_TIMEOUT_SECONDS
    assert seen["video_remaining"] < seen["native_remaining"]
    assert budget.total == ama.DEFAULT_VIDEO_PREPARE_TIMEOUT_SECONDS

    # 2. Pure audio turn (no active video binding) keeps default 30s budget.
    audio_budget = ama._MediaPreparationBudget(None)
    audio_marker = TextPart(text="[Voice source: awaiting source-bound transcription]")
    audio_req = ProviderRequest(prompt="听听", extra_user_content_parts=[audio_marker])
    audio_event = SimpleNamespace(
        get_extra=lambda key, default=None: (
            (("a1", "ra1", 0, audio_marker),)
            if key == "_source_record_bindings"
            else default
        )
    )
    from astrbot.core.source_audio import SourceAudio

    audio = object.__new__(SourceAudio)
    audio_seen = []

    async def fake_prepare_records(ev, r, *, skip_markers=()):
        audio_seen.append(audio_budget.remaining)

    audio.prepare_records = fake_prepare_records
    ctx_audio = SimpleNamespace(companion_visual=visual, companion_audio=audio)
    monkeypatch.setattr(
        "astrbot.core.source_native_media.prepare_native_chat_media",
        AsyncMock(return_value=frozenset()),
    )
    await ama._prepare_bound_media(
        audio_event, audio_req, provider, ctx_audio, audio_budget
    )
    assert audio_seen
    assert audio_seen[0] <= ama.DEFAULT_MEDIA_PREPARE_TIMEOUT_SECONDS


@pytest.mark.asyncio
async def test_video_reuse_tool_result_text_only_multi_video_and_inflight_coalescing(
    tmp_path, monkeypatch
):
    db, sources, companion, _soul, hooks, _refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    ctx = companion.context

    video_a = b"\x00\x00\x00\x18ftypisom" + b"video-alpha-payload" * 32
    video_b = b"\x00\x00\x00\x18ftypisom" + b"video-beta-payload-" * 32
    video_c = b"\x00\x00\x00\x18ftypisom" + b"video-gamma-payload" * 32

    frame_file = tmp_path / "frame_reuse.png"
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (50, 90, 150)).save(buf, format="PNG")
    frame_bytes = buf.getvalue()
    frame_file.write_bytes(frame_bytes)
    frame_sha = hashlib.sha256(frame_bytes).hexdigest()

    def route_media(request):
        if "beta" in str(request.url):
            return httpx.Response(200, content=video_b)
        if "gamma" in str(request.url):
            return httpx.Response(200, content=video_c)
        return httpx.Response(200, content=video_a)

    images = SourceImages(
        sources,
        root=tmp_path / "media",
        transport=httpx.MockTransport(route_media),
    )
    ctx.companion_images = images
    visual = SourceVisuals(ctx, images)
    ctx.companion_visual = visual

    caption_provider = SimpleNamespace(
        get_model=lambda: "gemini-4-neon",
        provider_config={
            "api_base": "http://127.0.0.1:8000",
            "modalities": ["text", "image"],
        },
    )
    main_provider = SimpleNamespace(
        get_model=lambda: "gemini-helium",
        provider_config={
            "api_base": "http://127.0.0.1:8000",
            "modalities": ["text", "image"],
        },
    )
    text_only_provider = SimpleNamespace(
        get_model=lambda: "text-only-model",
        provider_config={
            "api_base": "http://127.0.0.1:8000",
            "modalities": ["text"],
        },
    )
    providers = {"video-a": caption_provider}
    ctx.get_provider_by_id = lambda pid: providers.get(pid)
    ctx.get_config = lambda umo=None: {
        "provider_settings": {"default_image_caption_provider_id": "video-a"}
    }
    ctx.companion_configuration = {
        "capability_activation": {"video": True},
        "video": {
            "enabled": True,
            "mode": "auto",
            "video_caption_provider_id": "video-a",
            "video_caption_prompt": "describe video",
            "video_caption_use_current_question": True,
        },
    }

    monkeypatch.setattr(
        "astrbot.core.utils.source_media_probe.probe_media",
        AsyncMock(return_value={"duration_ms": 15_000.0, "has_audio": False}),
    )

    async def fake_video_frames(
        event,
        source_id,
        revision,
        position,
        *,
        start_ms=0,
        end_ms=None,
        sample_count=None,
        namespace="platform",
        timeout=35,
        max_bytes=256 * 1024 * 1024,
    ):
        resource = await images.resource(
            event, source_id, revision, position, kind="video", namespace=namespace
        )
        return PreparedVideo(
            original_path=resource.path,
            original_sha256=resource.sha256,
            frames=(
                VisualFrame(
                    path=frame_file,
                    sha256=frame_sha,
                    media_type="image/png",
                    width=64,
                    height=64,
                    index=0,
                    start_ms=0.0,
                    duration_ms=1000.0,
                ),
            ),
            source_frame_count=450,
            has_audio=False,
            origin_ms=0.0,
            start_ms=float(start_ms),
            end_ms=float(end_ms) if end_ms is not None else None,
            coverage="sampled_frames",
        )

    monkeypatch.setattr(images, "video_frames", fake_video_frames)

    llm_calls = []
    inflight_started = asyncio.Event()
    inflight_release = asyncio.Event()
    fail_started = asyncio.Event()
    fail_release = asyncio.Event()

    async def controlled_llm_generate(**kwargs):
        llm_calls.append(kwargs)
        call_no = len(llm_calls)
        prompt = kwargs.get("prompt") or ""
        if call_no == 1:
            inflight_started.set()
            await inflight_release.wait()
        elif '"source_id":"908"' in prompt:
            fail_started.set()
            await fail_release.wait()
            raise RuntimeError("transient upstream error")
        label = "BETA-CLIP" if '"positions":[1]' in prompt else "ALPHA-CLIP"
        return LLMResponse(
            role="assistant",
            completion_text=f"{label} description (call #{call_no})",
        )

    ctx.llm_generate = controlled_llm_generate

    async def seed_multi_video_msg(mid: str, urls: list[str], sender: str = "201"):
        ev = _make_qq_event(ctx, GROUP_WIN, message_id=mid, sender_id=sender, text="[视频]")
        rev = await seed_real_source(
            db,
            sources,
            ev,
            mid,
            sender_id=sender,
            sender_name=f"user-{sender}",
            text="[视频]",
            assets=[
                {"kind": "Video", "position": idx, "reference": url}
                for idx, url in enumerate(urls)
            ],
            occurred_at=time.time(),
        )
        return ev, rev

    try:
        # 1. In-flight coalescing: Turn 1 (msg 901) starts captioning video_a and pauses;
        # Turn 2 (msg 902, byte-identical video_a) arrives while Turn 1 is still in-flight.
        ev1, rev1 = await seed_multi_video_msg("901", ["https://media.example/alpha.mp4"])
        ev2, rev2 = await seed_multi_video_msg(
            "902", ["https://media.example/alpha.mp4"], sender=OWNER_ID
        )
        m1 = TextPart(text="[Video source: content awaiting source-bound preparation]")
        m2 = TextPart(text="[Video source: content awaiting source-bound preparation]")
        ev1.set_extra("_source_video_bindings", (("901", rev1, 0, m1),))
        ev2.set_extra("_source_video_bindings", (("902", rev2, 0, m2),))
        req1 = ProviderRequest(prompt="看看", extra_user_content_parts=[m1])
        req2 = ProviderRequest(prompt="再看看", extra_user_content_parts=[m2])

        t1 = asyncio.create_task(visual.prepare_videos(ev1, req1, main_provider))
        await asyncio.wait_for(inflight_started.wait(), timeout=5.0)
        t2 = asyncio.create_task(visual.prepare_videos(ev2, req2, main_provider))
        await asyncio.sleep(0.05)
        inflight_release.set()
        await asyncio.gather(t1, t2)

        assert len(llm_calls) == 1
        cap2 = next(p for p in req2.extra_user_content_parts if "<video_caption>" in p.text)
        parsed2 = json.loads(
            cap2.text.removeprefix("<video_caption>").removesuffix("</video_caption>")
        )
        assert "reused_from" not in parsed2
        assert {ref.source_id for ref in cap2.source_refs} == {"901", "902"}
        assert ("901", rev1) in req2.context_source_ids

        # 2. video_result() (read_source_video) reuses same-group caption, strips reused_from,
        # and binds BOTH current and original message into HostToolResult.content_sources.
        focused = VideoSelection(start_ms=0, end_ms=5000, sample_count=2)
        await visual.video_result(
            ev1, "platform", "901", rev1, 0, focused, main_provider
        )
        assert len(llm_calls) == 2
        res2 = await visual.video_result(
            ev2, "platform", "902", rev2, 0, focused, main_provider
        )
        assert len(llm_calls) == 2  # Reused!
        tool_json2 = json.loads(res2.content[1].text)
        assert "reused_from" not in tool_json2
        assert {ref.source_id for ref in res2.content_sources[1]} == {"901", "902"}

        # 3. Default describe(allow_reuse=False) does NOT silently reuse across messages.
        ev3, rev3 = await seed_multi_video_msg("903", ["https://media.example/alpha.mp4"])
        await images.probe(ev3, "903", rev3, 0, kind="video")
        obs_no_reuse = await visual.describe(
            ev3, "platform", "903", rev3, video=focused, position=0
        )
        assert obs_no_reuse["state"] == "available"
        assert "reused_from" not in obs_no_reuse
        assert len(llm_calls) == 3  # Did NOT silently reuse without opt-in.

        # 4. Single message with two distinct videos (pos 0 = alpha, pos 1 = beta):
        # resending beta at pos 0 matches pos 1's caption (NOT pos 0's).
        ev4, rev4 = await seed_multi_video_msg(
            "904",
            ["https://media.example/alpha.mp4", "https://media.example/beta.mp4"],
        )
        m4_0 = TextPart(text="[Video source: content awaiting source-bound preparation]")
        m4_1 = TextPart(text="[Video source: content awaiting source-bound preparation]")
        ev4.set_extra(
            "_source_video_bindings",
            (("904", rev4, 0, m4_0), ("904", rev4, 1, m4_1)),
        )
        req4 = ProviderRequest(prompt="两个视频", extra_user_content_parts=[m4_0, m4_1])
        await visual.prepare_videos(ev4, req4, main_provider)
        assert len(llm_calls) == 4  # pos 0 reused alpha (901); pos 1 ran LLM for beta!

        ev5, rev5 = await seed_multi_video_msg("905", ["https://media.example/beta.mp4"])
        m5 = TextPart(text="[Video source: content awaiting source-bound preparation]")
        ev5.set_extra("_source_video_bindings", (("905", rev5, 0, m5),))
        req5 = ProviderRequest(prompt="看beta", extra_user_content_parts=[m5])
        await visual.prepare_videos(ev5, req5, main_provider)
        assert len(llm_calls) == 4  # Reused pos 1 (beta) without extra LLM call!
        cap5 = next(p for p in req5.extra_user_content_parts if "<video_caption>" in p.text)
        parsed5 = json.loads(
            cap5.text.removeprefix("<video_caption>").removesuffix("</video_caption>")
        )
        assert "BETA-CLIP" in parsed5["text"]
        assert {ref.source_id for ref in cap5.source_refs} == {"904", "905"}

        # 5. prepare_videos with not supports_image (no dedicated video provider):
        # reuses caption, strips reused_from, binds orig_ref in source_refs + context_source_ids.
        ctx.companion_configuration["video"]["video_caption_provider_id"] = ""
        ev6, rev6 = await seed_multi_video_msg("906", ["https://media.example/beta.mp4"])
        m6 = TextPart(text="[Video source: content awaiting source-bound preparation]")
        ev6.set_extra("_source_video_bindings", (("906", rev6, 0, m6),))
        req6 = ProviderRequest(prompt="纯文本模型看视频", extra_user_content_parts=[m6])
        await visual.prepare_videos(ev6, req6, text_only_provider)
        assert len(llm_calls) == 5  # First 9-frame overview for beta under text-only mode.

        ev7, rev7 = await seed_multi_video_msg("907", ["https://media.example/beta.mp4"])
        m7 = TextPart(text="[Video source: content awaiting source-bound preparation]")
        ev7.set_extra("_source_video_bindings", (("907", rev7, 0, m7),))
        req7 = ProviderRequest(prompt="纯文本模型再看", extra_user_content_parts=[m7])
        await visual.prepare_videos(ev7, req7, text_only_provider)
        assert len(llm_calls) == 5  # Reused!
        cap7 = next(p for p in req7.extra_user_content_parts if "<video_caption>" in p.text)
        parsed7 = json.loads(
            cap7.text.removeprefix("<video_caption>").removesuffix("</video_caption>")
        )
        assert "reused_from" not in parsed7
        assert {ref.source_id for ref in cap7.source_refs} == {"906"}
        assert {ref.source_id for ref in cap7.source_images} == {"907"}
        assert ("906", rev6) in req7.context_source_ids

        # 6. In-flight failure fallback: if Turn 1's in-flight caption fails, Turn 2
        # cleanly falls through and produces its own caption instead of failing.
        ctx.companion_configuration["video"]["video_caption_provider_id"] = "video-a"
        ev8, rev8 = await seed_multi_video_msg("908", ["https://media.example/gamma.mp4"])
        ev9, rev9 = await seed_multi_video_msg(
            "909", ["https://media.example/gamma.mp4"], sender=OWNER_ID
        )
        m8 = TextPart(text="[Video source: content awaiting source-bound preparation]")
        m9 = TextPart(text="[Video source: content awaiting source-bound preparation]")
        ev8.set_extra("_source_video_bindings", (("908", rev8, 0, m8),))
        ev9.set_extra("_source_video_bindings", (("909", rev9, 0, m9),))
        req8 = ProviderRequest(prompt="看看gamma", extra_user_content_parts=[m8])
        req9 = ProviderRequest(prompt="再看看gamma", extra_user_content_parts=[m9])

        t8 = asyncio.create_task(visual.prepare_videos(ev8, req8, main_provider))
        await asyncio.wait_for(fail_started.wait(), timeout=5.0)
        t9 = asyncio.create_task(visual.prepare_videos(ev9, req9, main_provider))
        await asyncio.sleep(0.05)
        fail_release.set()
        res8, res9 = await asyncio.gather(t8, t9, return_exceptions=True)
        assert isinstance(res8, Exception)
        assert res9 is None
        cap9 = next(p for p in req9.extra_user_content_parts if "<video_caption>" in p.text)
        parsed9 = json.loads(
            cap9.text.removeprefix("<video_caption>").removesuffix("</video_caption>")
        )
        assert parsed9["source_id"] == "909"
        assert {ref.source_id for ref in cap9.source_refs} == {"909"}
    finally:
        await visual.close()
        await images.close()
        await hooks.close()
        await db.close()
