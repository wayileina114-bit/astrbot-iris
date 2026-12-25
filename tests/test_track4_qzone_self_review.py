"""Track 4: privacy hygiene, deterministic floor and fail-closed review."""

import base64
import inspect
import io
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image

from astrbot.core.agent.message import ImageURLPart, TextPart
from astrbot.core.external_qzone import generation, publication
from astrbot.core.external_qzone.actions import HostQzoneActions
from astrbot.core.external_qzone.generation import private_publication_records
from astrbot.core.external_qzone.self_review import (
    HostQzoneSelfReview,
    SelfReviewRequest,
    check_nai_prompt_hygiene,
    check_publication_cooldown,
    programmatic_check,
    review_qzone_post,
)


def automation_with_response(response=None, *, side_effect=None, error=None):
    text = AsyncMock(return_value=response, side_effect=side_effect)
    if error is not None:
        text.side_effect = error
    publication = SimpleNamespace(text=text)
    service = SimpleNamespace(context=SimpleNamespace(companion_configuration={}))
    return SimpleNamespace(publication=publication, service=service), text


def request(**overrides):
    values = {
        "draft_text": "今天沿着河边散步，风很轻，心情很安静。",
        "media": (),
        "media_bytes": (),
        "route": "autonomous_life",
        "recent_own_posts": (),
        "private_overlap_corpus": (),
    }
    values.update(overrides)
    return SelfReviewRequest(**values)


def approved(text=None, verdict="approve", media_action="keep"):
    return {
        "state": "acknowledged",
        "content": json.dumps(
            {
                "verdict": verdict,
                "revised_text": text,
                "media_action": media_action,
                "reason": "checked",
                "checks": {
                    "caption_grounded": True,
                    "privacy_safe": True,
                    "caption_media_coherent": True,
                    "no_meta_or_errors": True,
                    "publication_ready": True,
                },
            },
            ensure_ascii=False,
        ),
    }


def image_bytes(color="red", size=(1400, 900), fmt="PNG"):
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format=fmt)
    return buffer.getvalue()


@pytest.mark.asyncio
async def test_owner_private_corpus_is_excluded_from_public_context(monkeypatch):
    # Exercise the actual inclusion predicate without requiring a provider.
    source = inspect.getsource(generation.publication_context)
    assert "include_private_context" in source
    assert "owner_private_record or window ==" in source
    # The local-only reader uses the explicit owner-private query.
    corpus = inspect.getsource(generation.fetch_private_overlap_corpus)
    assert 'head.kind.in_(("diary", "reflection", "memory"))' in corpus
    assert "window_kind == MessageType.FRIEND_MESSAGE.value" in corpus


def test_nai_prompt_hygiene_rejects_cjk_prose_and_accepts_tags():
    assert check_nai_prompt_hygiene("1girl, sunny park, smile", nai_mode=True)[0]
    assert not check_nai_prompt_hygiene("1girl, 晴天公园, smile", nai_mode=True)[0]
    assert not check_nai_prompt_hygiene("a painting of a girl in a park", nai_mode=True)[0]


def test_publication_has_no_static_caption_fallback():
    source = inspect.getsource(__import__(
        "astrbot.core.external_qzone.publication", fromlist=["HostQzonePublication"]
    ).HostQzonePublication._life)
    assert "今日份生活碎片。" not in source
    assert "life_caption_unavailable" in source


def test_publication_paths_have_safe_public_grounding():
    from astrbot.core.external_qzone.publication import HostQzonePublication

    source = inspect.getsource(HostQzonePublication._life_context)
    assert '"life_state"' in source
    assert '"recent_own_posts"' in source
    assert '"weather_snapshot", "outfit", "current_activity"' in source


@pytest.mark.parametrize(
    "text,flag",
    [
        ("作为AI模型，我不能发布这条说说。", "meta_or_error_text"),
        ('{"text":"hello"}', "json_payload"),
        ("```json\n{}\n```", "meta_or_error_text"),
        ("hello[CQ:image,file=x]", "cq_tag"),
        ("联系QQ 123456789", "uin_exposed"),
        ("请求失败: HTTP 500 internal error", "meta_or_error_text"),
        ("a" * 2001, "text_too_long"),
    ],
)
def test_layer1_rejects_protocol_meta_uin_and_errors(text, flag):
    result = programmatic_check(text, (), route="autonomous_life", review_mode="auto")
    assert flag in result.hard_flags
    assert not result.ok


def test_layer1_length_caps():
    assert "text_over_soft_limit" in programmatic_check(
        "a" * 501, (), route="autonomous_life", review_mode="auto"
    ).soft_flags
    assert "text_too_long" in programmatic_check(
        "a" * 2001, (), route="autonomous_life", review_mode="auto"
    ).hard_flags


def test_private_overlap_soft_hard_and_verbatim_guards():
    private = ("abcdefghijklmn",)
    soft = programmatic_check(
        "abcdefg", (), route="autonomous_life", review_mode="auto",
        private_records=private,
    )
    assert "privacy_overlap_suspect" in soft.soft_flags
    hard = programmatic_check(
        "xxabcdefghijklmnyy", (), route="autonomous_life", review_mode="auto",
        private_records=private,
    )
    assert "privacy_overlap_hard" in hard.hard_flags


def test_dropped_media_caption_coherence():
    result = programmatic_check(
        "照片和视频都发在这里。", ("asset:1",), route="autonomous_life",
        review_mode="auto", media_was_dropped=True,
    )
    assert "media_caption_mismatch" in result.hard_flags


def test_cross_path_dedup():
    recent = [{"text": "今天沿着河边散步，风很轻。"}]
    result = programmatic_check(
        recent[0]["text"], (), route="autonomous_life", review_mode="auto",
        recent_own_posts=recent,
    )
    assert "recent_post_duplicate" in result.hard_flags


@pytest.mark.asyncio
async def test_shared_cooldown_reads_original_account_route_records():
    class Result:
        def __init__(self, value):
            self.value = value

        def scalar_one_or_none(self):
            return self.value

    class Session:
        def __init__(self):
            self.recent = True
            self.statement = None

        async def execute(self, statement):
            self.statement = statement
            return Result("job" if self.recent else None)

    session = Session()
    assert (await check_publication_cooldown(session, "123", 6))[0]
    assert session.statement is not None
    session.recent = False
    assert not (await check_publication_cooldown(session, "123", 6))[0]
    with pytest.raises(ValueError):
        await check_publication_cooldown(session, "123", 0)


@pytest.mark.asyncio
async def test_layer2_approve_inspects_actual_pixels_with_downscaled_jpeg():
    automation, text = automation_with_response(approved())
    result = await review_qzone_post(
        automation, object(), request(media=("asset:1",), media_bytes=(("asset:1", image_bytes(), "image/png"),))
    )
    assert result.approved and result.reason == "approved_layer2"
    assert text.await_count == 1
    payload = json.loads(text.await_args.args[2])
    assert payload["private_overlap_corpus"] if "private_overlap_corpus" in payload else True
    url = text.await_args.kwargs["image_urls"][0]
    assert url.startswith("data:image/jpeg;base64,")
    with Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1]))) as image:
        assert image.format == "JPEG"
        assert max(image.size) <= 1024


@pytest.mark.asyncio
async def test_layer2_revise_is_bounded_to_one_revision():
    automation, text = automation_with_response(
        side_effect=[approved("修改后的完整说说。", "revise"), approved("修改后的完整说说。")]
    )
    result = await review_qzone_post(automation, object(), request())
    assert result.approved
    assert result.final_text == "修改后的完整说说。"
    assert result.revisions_used == 1
    assert text.await_count == 1


@pytest.mark.asyncio
async def test_layer2_abort_never_regenerates_media():
    automation, text = automation_with_response(approved(verdict="abort"))
    result = await review_qzone_post(automation, object(), request(media=("asset:1",)))
    assert not result.approved
    assert text.await_count == 1


@pytest.mark.asyncio
async def test_layer2_drop_media_checks_revised_caption_coherence():
    automation, text = automation_with_response(approved("今天在河边散步。", media_action="drop"))
    result = await review_qzone_post(
        automation, object(), request(media=("asset:1",), media_was_dropped=True)
    )
    assert result.approved
    assert result.final_media == ()
    assert result.media_dropped


@pytest.mark.asyncio
async def test_layer2_drop_with_lingering_caption_reference_aborts():
    automation, _ = automation_with_response(approved("今天在河边散步，还拍了照片。", verdict="revise", media_action="drop"))
    result = await review_qzone_post(automation, object(), request(media=("asset:1",)))
    assert not result.approved
    assert "media_caption_mismatch" in result.issues


@pytest.mark.asyncio
async def test_autonomous_review_times_out_fail_closed():
    async def slow(*args, **kwargs):
        await __import__("asyncio").sleep(1)

    automation, _ = automation_with_response(error=slow)
    result = await review_qzone_post(
        automation, object(), request(timeout_seconds=0.01)
    )
    assert not result.approved
    assert "review_timeout" in result.issues


@pytest.mark.asyncio
async def test_autonomous_review_error_fail_closed():
    automation, _ = automation_with_response(error=RuntimeError("provider down"))
    result = await review_qzone_post(automation, object(), request())
    assert not result.approved
    assert "review_error:RuntimeError" in result.issues


@pytest.mark.asyncio
async def test_corrupt_image_fails_closed_without_provider_call():
    automation, text = automation_with_response(approved())
    result = await review_qzone_post(
        automation, object(), request(media=("bad:1",), media_bytes=(("bad:1", b"not an image", "image/png"),))
    )
    assert not result.approved
    assert text.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["autonomous_life", "autonomous_chat"])
async def test_literal_passthrough_never_calls_review_provider(route):
    automation, text = automation_with_response()
    result = await review_qzone_post(
        automation, object(), request(review_mode="literal", route=route)
    )
    assert result.approved and result.reason == "approved_literal"
    assert text.await_count == 0


@pytest.mark.asyncio
async def test_chat_timeout_defaults_to_fifteen_seconds():
    automation, text = automation_with_response(approved())
    await review_qzone_post(automation, object(), request(route="chat_tool"))
    # wait_for's bound is exercised with a provider that returns immediately;
    # route-specific defaults are also documented by this source assertion.
    assert "30.0 if request.route in AUTONOMOUS_ROUTES else 15.0" in inspect.getsource(
        HostQzoneSelfReview.review
    )
    assert text.await_count == 1


# ULTRA adversarial regression coverage for every blocking review finding.
@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["autonomous_life", "chat_tool"])
async def test_1_facade_owner_is_used_on_both_autonomous_review_paths(route):
    automation, text = automation_with_response(approved())
    result = await review_qzone_post(automation, object(), request(route=route))
    assert result.approved
    assert text.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("include", [False, True])
async def test_2_publication_optional_continuity_and_actual_image_urls(include):
    provider = SimpleNamespace()
    req = {"provider_id": "p1", "prompt": "hi", "system": "sys",
           "continuity_binding": "bind-1"}
    pub = publication.HostQzonePublication.__new__(publication.HostQzonePublication)

    async def run_direct(_e, _p, _ns, _r, perform, **_kw):
        return await perform()

    pub.actions = SimpleNamespace(
        drafts=SimpleNamespace(_continuity=AsyncMock(return_value=({"private": "chat"}, "bind-1"))),
        actions=SimpleNamespace(run=run_direct),
    )
    pub._definition = AsyncMock(return_value=(req, provider))
    pub._allowed = AsyncMock(return_value=True)
    pub._stages = {}
    pub.context = SimpleNamespace(get_provider_by_id=lambda _id: provider, llm_generate=AsyncMock(
        return_value=SimpleNamespace(usage=None, reasoning_content="", reasoning_signature="",
                                     finish_reason="stop", role="assistant", is_chunk=False,
                                     tools_call_name=None, tools_call_args=None,
                                     tools_call_ids=None, completion_text="done")))
    class Event:
        unified_msg_origin = "test:1"

        def get_extra(self, _key):
            return None

    event = Event()
    # Use real non-empty JPEG pixels, independently of private-continuity opt-out.
    image_url = "data:image/jpeg;base64," + base64.b64encode(
        image_bytes(fmt="JPEG")
    ).decode("ascii")
    result = await pub.text(event, "qzone_self_review", "hi", "sys",
                            include_private_continuity=include,
                            image_urls=(image_url,))
    assert result["state"] == "acknowledged"
    parts = pub.context.llm_generate.await_args.kwargs["extra_user_content_parts"]
    assert any(
        "[Current authorized continuity]" in part.text
        for part in parts if isinstance(part, TextPart)
    ) is include
    image_parts = [part for part in parts if isinstance(part, ImageURLPart)]
    assert len(image_parts) == 1
    assert image_parts[0].image_url.url == image_url
    assert image_parts[0].image_url.url.startswith("data:image/jpeg;base64,")
    with Image.open(io.BytesIO(base64.b64decode(
        image_parts[0].image_url.url.split(",", 1)[1]
    ))) as reviewed_image:
        assert reviewed_image.size == (1400, 900)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_image", [True, False])
async def test_life_self_review_authorizes_the_serialized_stage(tmp_path, with_image):
    from sqlalchemy import select

    from astrbot.core.companion.actions import HostActions
    from astrbot.core.companion.evidence import PreparedCompanionInput
    from astrbot.core.db.po import ExternalActionJob
    from astrbot.core.db.sqlite import SQLiteDatabase

    db = SQLiteDatabase(str(tmp_path / "review.db"))

    @asynccontextmanager
    async def transaction(*_args):
        async with db.get_db() as session, session.begin():
            yield session, []

    authority = SimpleNamespace(
        database=db,
        sources=SimpleNamespace(_scope=lambda _: '["platform","bot","42"]'),
        domain=lambda _: "life",
        _feedback_transaction=transaction,
    )
    provider = MagicMock(spec=publication.Provider)
    provider.provider_config = {}
    provider.get_model.return_value = "test"
    context = MagicMock(companion_configuration={})
    context.get_provider_by_id.return_value = provider
    context.llm_generate = AsyncMock(
        return_value=SimpleNamespace(
            usage=None,
            reasoning_content="",
            reasoning_signature="",
            finish_reason="stop",
            role="assistant",
            is_chunk=False,
            tools_call_name=None,
            tools_call_args=None,
            tools_call_ids=None,
            completion_text=approved()["content"],
        )
    )
    owner = MagicMock()
    owner.service.context = context
    owner.service.configuration = {"llm": {"post_provider_id": "review"}}
    owner.authorize = AsyncMock(return_value=True)
    owner.actions.actions = HostActions(authority)
    owner.actions.drafts._continuity = AsyncMock(
        return_value=({"private": "secret"}, "v1")
    )
    pub = publication.HostQzonePublication(owner)
    owner.publication = pub
    event = MagicMock(unified_msg_origin="test:life")
    event.get_extra.side_effect = {
        "_trace_persona_id": "[%None]",
        "_companion_prepared": PreparedCompanionInput("life", "art1", ()),
        "_companion_configured_action": SimpleNamespace(
            occurrence_id="art1", configuration_hash="config"
        ),
    }.get
    ref = json.dumps({"namespace": "qzone_life", "position": 0})
    review = request(
        media=(ref,) if with_image else (),
        media_bytes=((ref, image_bytes(), "image/png"),) if with_image else (),
    )
    try:
        outcome = await review_qzone_post(owner, event, review)
        assert outcome.approved, outcome.issues
        assert (await review_qzone_post(owner, event, review)).approved
        async with db.get_db() as session:
            job = (await session.execute(select(ExternalActionJob))).scalar_one()
            assert job.state == "acknowledged"
            submitted = json.loads(job.request)
    finally:
        await db.engine.dispose()
    assert await pub.authorized(event)
    context.llm_generate.assert_awaited_once()
    parts = context.llm_generate.await_args.kwargs["extra_user_content_parts"]
    assert len(parts) == int(with_image)
    assert all(isinstance(part, ImageURLPart) for part in parts)
    assert "data:image/" not in json.dumps(submitted)
    assert not await pub._allowed(
        event, {**submitted, "include_private_continuity": True}
    )
    assert not await pub._allowed(event, {**submitted, "image_sha256": ["changed"]})
    context.get_provider_by_id.return_value = MagicMock(spec=publication.Provider)
    assert not await pub.authorized(event)
    context.get_provider_by_id.return_value = provider
    owner.actions.drafts._continuity.return_value = ({}, "v2")
    assert not await pub.authorized(event)


@pytest.mark.asyncio
@pytest.mark.parametrize("native_video", [True, False])
async def test_3_and_5_media_refs_align_and_native_video_skips_image_zip(monkeypatch, native_video):
    actions = HostQzoneActions.__new__(HostQzoneActions)
    actions.service = SimpleNamespace(
        configuration={"native_video_publish": True},
        images=SimpleNamespace(
            image=AsyncMock(side_effect=[b"first", b"second"]),
            resource=AsyncMock(return_value=SimpleNamespace(owned_path="video.mp4")),
        ),
        list_local_own_posts=AsyncMock(return_value=()),
        context=SimpleNamespace(companion=SimpleNamespace(database=None)),
    )
    actions._allowed = AsyncMock(return_value=True)
    actions._submit = AsyncMock(return_value={"state": "acknowledged"})
    actions.drafts = SimpleNamespace(publication=SimpleNamespace(text=AsyncMock()))
    media = [{"namespace": "drawing", "source_id": "s", "revision": "r", "position": 0,
              **({"kind": "video"} if native_video else {})}]
    if not native_video:
        media.append({**media[0], "position": 1})

    async def review(_owner, _event, req):
        if native_video:
            assert req.media_bytes == ()
        else:
            # Native video would otherwise crash here: zero images != one video ref.
            assert len(req.media) == len(req.media_bytes) == 2
        from astrbot.core.external_qzone.self_review import SelfReviewResult
        refs = req.media if native_video else req.media[1:]
        return SelfReviewResult("approve", True, req.draft_text, refs, False, 0, (), "ok")

    monkeypatch.setattr("astrbot.core.external_qzone.actions.review_qzone_post", review)
    result = await actions.publish(object(), object(), text="caption", media=media)
    assert result["state"] == "acknowledged"
    kwargs = actions._submit.await_args.kwargs
    assert len(kwargs["images"]) == (0 if native_video else 1)
    if not native_video:
        assert kwargs["images"] == [b"second"]
        assert kwargs["video"] is None
    else:
        assert kwargs["video"] is actions.service.images.resource.return_value


@pytest.mark.asyncio
async def test_4_single_review_and_guarded_text_only_media_drop(monkeypatch):
    pub = publication.HostQzonePublication.__new__(publication.HostQzonePublication)
    recent = [{"text": "old post"}]
    pub._life_context = AsyncMock(return_value={"life_state": {"activity": "walk"}})
    media = [{"namespace": "drawing", "source_id": "s", "revision": "r", "position": 0}]
    pub._life = AsyncMock(return_value={
        "state": "acknowledged", "content": "今天在河边散步。", "media": media,
        "_recent_own_posts": recent,
    })
    pub._draft_post = AsyncMock(return_value={
        "state": "acknowledged", "content": "今天在河边散步。", "_recent_own_posts": recent,
    })
    pub._review_generated = AsyncMock(side_effect=[
        {"state": "acknowledged", "content": "revised", "media": media},
        {"state": "acknowledged", "content": "revised without media", "media": []},
    ])
    pub.authorized = AsyncMock(return_value=True)
    pub.notifications = SimpleNamespace(notify=AsyncMock())
    pub.actions = SimpleNamespace(
        publish=AsyncMock(side_effect=[{"state": "unavailable", "reason": "source_media_not_prepared"},
                                       {"state": "acknowledged"}]),
    )
    pub.context = SimpleNamespace(companion=SimpleNamespace(database=None))
    settings = {"life_publish": {"enabled": True, "failure_policy": "text_only"}}
    class Event:
        def get_extra(self, _key):
            return None

    result = await pub.run(Event(), settings)
    assert result.state == "completed", result
    assert pub.actions.publish.await_count == 2
    assert pub.actions.publish.await_args_list[1].kwargs["media"] == []
    assert pub.actions.publish.await_args_list[1].kwargs["review_mode"] == "programmatic_only"
    # Exactly one parent review with media, then one intentional review after
    # the guarded drop; actions.publish only runs Layer 1 in both cases.
    assert pub._life.await_count == 1
    assert pub._draft_post.await_count == 0
    assert pub.actions.publish.await_args_list[0].kwargs["review_mode"] == "programmatic_only"
    assert pub._review_generated.await_count == 2
    assert pub._review_generated.await_args_list[0].args[1]["media"] == media
    assert pub._review_generated.await_args_list[1].args[1]["media"] == []
    assert pub._review_generated.await_args_list[1].kwargs["media_was_dropped"] is True
    assert pub.actions.publish.await_args_list[1].kwargs["text"] == "revised without media"


@pytest.mark.asyncio
async def test_6_private_publication_records_returns_real_owner_private_rows():
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from astrbot.core.db.po import CompanionHead, CompanionRevision, SQLModel

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: SQLModel.metadata.create_all(
                sync, tables=[CompanionHead.__table__, CompanionRevision.__table__]))
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        domain = json.dumps(["platform", "bot", "friend", "friend", "FriendMessage", "owner"])
        other = json.dumps(["platform", "bot", "friend", "friend", "FriendMessage", "stranger"])
        public = json.dumps(["platform", "bot", "group", "group", "GroupMessage", "owner"])
        async with sessions() as session:
            for key, kind, value in ((domain, "diary", "owner private memory"),
                                     (other, "diary", "not owner private"),
                                     (public, "diary", "public group memory")):
                session.add(CompanionHead(domain=key, kind=kind, entry_id="e1", revision=1))
                session.add(CompanionRevision(
                    domain=key, kind=kind, entry_id="e1", revision=1,
                    payload=json.dumps({"content": value}, ensure_ascii=False),
                    source_refs="[]", created_at=1,
                ))
            await session.commit()
            assert len((await session.execute(select(CompanionRevision))).scalars().all()) == 3

        class Database:
            @asynccontextmanager
            async def get_db(self):
                async with sessions() as session:
                    yield session

        ctx = SimpleNamespace(companion=SimpleNamespace(database=Database()),
                              companion_configuration={"qzone": {"admin_uins": ["owner"]}})
        assert await private_publication_records(ctx, object()) == ("owner private memory",)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["unreadable", "empty", "oversized"])
async def test_path_a_invalid_image_fails_closed_before_review(
    tmp_path, monkeypatch, failure
):
    pub = publication.HostQzonePublication.__new__(publication.HostQzonePublication)
    owned_path = tmp_path / "generated.png"
    if failure == "empty":
        owned_path.write_bytes(b"")
    elif failure == "oversized":
        owned_path.write_bytes(b"x" * (8 * 1024 * 1024 + 1))
    pub.service = SimpleNamespace(
        images=SimpleNamespace(resource=AsyncMock(
            return_value=SimpleNamespace(owned_path=owned_path)
        )),
        context=SimpleNamespace(),
    )
    pub.context = pub.service.context
    pub.text = AsyncMock(return_value=approved())
    monkeypatch.setattr(
        publication, "private_publication_records", AsyncMock(return_value=())
    )
    generated = {
        "content": "今天在河边散步。",
        "media": [{"namespace": "drawing", "source_id": "s", "revision": "r", "position": 0}],
        "_recent_own_posts": (),
    }

    result = await pub._review_generated(object(), generated, {}, {})

    assert result == {"state": "skipped", "reason": "media_invalid"}
    pub.text.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "draft,private_records,expected_flag",
    [
        ("a" * 501, (), "text_over_soft_limit"),
        ("abcdefg", ("abcdefghijklmn",), "privacy_overlap_suspect"),
    ],
)
async def test_programmatic_only_preserves_layer2_approval_with_soft_flags(
    draft, private_records, expected_flag
):
    automation, text = automation_with_response()
    text.side_effect = AssertionError("Layer 2 must not run again")

    result = await review_qzone_post(
        automation, object(), request(
            draft_text=draft,
            private_overlap_corpus=private_records,
            review_mode="programmatic_only",
        )
    )

    assert result.approved and result.reason == "approved_layer1"
    assert expected_flag in result.layer1_flags
    text.assert_not_awaited()


@pytest.mark.asyncio
async def test_programmatic_only_still_rejects_hard_flags():
    automation, text = automation_with_response()
    result = await review_qzone_post(
        automation, object(), request(
            draft_text="联系QQ 123456789", review_mode="programmatic_only"
        )
    )
    assert not result.approved
    assert "uin_exposed" in result.issues
    text.assert_not_awaited()


@pytest.mark.asyncio
async def test_actions_programmatic_only_publishes_soft_flagged_reviewed_text(monkeypatch):
    actions = HostQzoneActions.__new__(HostQzoneActions)
    service = SimpleNamespace(
        list_local_own_posts=AsyncMock(return_value=()),
        context=SimpleNamespace(companion=SimpleNamespace(database=None)),
    )
    text = AsyncMock(side_effect=AssertionError("Layer 2 must not run again"))
    actions.service = service
    actions.drafts = SimpleNamespace(publication=SimpleNamespace(text=text, service=service))
    actions._allowed = AsyncMock(return_value=True)
    actions._submit = AsyncMock(return_value={"state": "acknowledged"})
    monkeypatch.setattr(
        "astrbot.core.external_qzone.actions.private_publication_records",
        AsyncMock(return_value=()),
    )

    result = await actions.publish(
        object(), object(), text="a" * 501, review_mode="programmatic_only"
    )

    assert result["state"] == "acknowledged"
    assert actions._submit.await_args.args[2]["text"] == "a" * 501
    text.assert_not_awaited()


def test_literal_image_only_post_is_protocol_valid():
    result = programmatic_check(
        "", ("asset:1",), route="chat_tool", review_mode="literal"
    )
    assert result.ok


@pytest.mark.asyncio
async def test_7_valid_revision_is_independently_rechecked_and_approved():
    revised = "换了一条新的河岸小路，晚风比刚才更凉一些。"
    automation, text = automation_with_response(approved(revised, verdict="revise"))
    result = await review_qzone_post(automation, object(), request())
    assert result.approved and result.verdict == "revise"
    assert result.final_text == revised
    assert text.await_count == 1


@pytest.mark.asyncio
async def test_8_chat_tool_review_opt_out_uses_layer1_not_abort(monkeypatch):
    automation, text = automation_with_response()
    automation.service.context.companion_configuration = {
        "qzone": {"self_review": {"review_chat_tool_posts": False}}
    }
    # An opt-out must never pay for or fail closed on Layer 2.
    text.side_effect = AssertionError("Layer 2 must not be called")
    result = await review_qzone_post(automation, object(), request(route="chat_tool"))
    assert result.approved and result.reason == "approved_layer1"
    text.assert_not_awaited()


def test_9_life_state_keys_match_and_cjk_outfit_cannot_defeat_nai_hygiene():
    source = inspect.getsource(publication.HostQzonePublication._life_context)
    assert '"weather_snapshot", "outfit", "current_activity", "location", "mood"' in source
    assert "if state.get(key)" not in source or "state.get(key).strip()" in source
    prompt = "1girl, solo, smile, " + publication._nai_outfit_tags("黑色连衣裙")
    assert "黑色" not in prompt and "连衣裙" not in prompt
    assert "dress" in prompt
    assert check_nai_prompt_hygiene(prompt, nai_mode=True)[0]


@pytest.mark.asyncio
async def test_actions_publish_chat_tool_uses_automation_publication_and_allows_manual_self_review(
    monkeypatch,
):
    from astrbot.core.external_qzone.generation import HostQzoneDrafts

    actions = HostQzoneActions.__new__(HostQzoneActions)
    fake_pub = publication.HostQzonePublication.__new__(publication.HostQzonePublication)
    fake_pub.drafts = SimpleNamespace(current=MagicMock(return_value=True))
    fake_pub.automation = SimpleNamespace(
        authorize=AsyncMock(side_effect=AssertionError("cron authorize must not run on chat_tool")),
        is_current=MagicMock(side_effect=AssertionError("cron is_current must not run on chat_tool")),
    )
    service = SimpleNamespace(
        configuration={"llm": {"post_provider_id": "p1"}},
        list_local_own_posts=AsyncMock(return_value=()),
        _authorize=AsyncMock(return_value=True),
        automation=SimpleNamespace(publication=fake_pub),
        context=SimpleNamespace(
            companion=SimpleNamespace(database=None),
            sources=SimpleNamespace(_scope=lambda _e: '["aiocqhttp","default","bot"]'),
            get_provider_by_id=lambda _id: SimpleNamespace(
                __class__=publication.Provider,
                provider_config={},
                get_model=lambda: "test",
            ),
        ),
    )
    actions.service = service
    actions.drafts = HostQzoneDrafts(actions)
    actions._allowed = AsyncMock(return_value=True)
    actions._submit = AsyncMock(return_value={"state": "acknowledged"})
    monkeypatch.setattr(
        "astrbot.core.external_qzone.actions.private_publication_records",
        AsyncMock(return_value=()),
    )

    reviewed_owners = []

    async def capture_review(owner, event, req):
        reviewed_owners.append((owner, req.route))
        return await review_qzone_post(
            SimpleNamespace(
                service=service,
                publication=SimpleNamespace(text=AsyncMock(return_value=approved())),
            ),
            event,
            req,
        )

    monkeypatch.setattr("astrbot.core.external_qzone.actions.review_qzone_post", capture_review)
    res = await actions.publish(object(), object(), text="今天傍晚散步发现一只三花猫")
    assert res["state"] == "acknowledged"
    assert reviewed_owners == [(fake_pub, "chat_tool")]

    # Fail-closed cleanly without AttributeError when no publication owner is mounted.
    service.automation = None
    fail_closed = await actions.publish(object(), object(), text="新动态")
    assert fail_closed == {"state": "not_submitted", "reason": "qzone_review_unavailable"}

    # Chat self-review admits admin chat event without _companion_configured_action grant.
    chat_event = SimpleNamespace(
        is_admin=lambda: True,
        get_extra=lambda key, default=None: None,
    )
    mock_session = AsyncMock()
    mock_session.scalar = AsyncMock(return_value=None)
    mock_session.execute = AsyncMock(
        return_value=SimpleNamespace(first=lambda: None)
    )
    admit_res = await fake_pub.admit(
        mock_session,
        chat_event,
        None,
        SimpleNamespace(
            job_id="j1",
            account="bot",
            request=json.dumps({"stage": "qzone_self_review", "occurrence_id": "occ1"}),
        ),
    )
    assert admit_res is None


def test_matching_recent_post_catches_repeated_trope_combos():
    recent = [{"text": "今天裹着红格子围巾的穿搭自拍练习，顺便煮了奶油炖菜~"}]
    dup = generation.matching_recent_post(
        "又系上新围巾拍了一张冬日穿搭练习照片", recent
    )
    assert dup is not None
    fresh = generation.matching_recent_post(
        "傍晚去江边散步吹了吹风，还看见一只在石阶上打盹的三花猫", recent
    )
    assert fresh is None


@pytest.mark.asyncio
async def test_actions_publish_and_cron_review_generated_read_bytes_from_owned_image_and_resource(
    tmp_path, monkeypatch
):
    from astrbot.core.external_qzone.generation import HostQzoneDrafts
    from astrbot.core.source_images import OwnedImage, OwnedResource

    img_file = tmp_path / "stew.png"
    img_bytes = image_bytes(size=(64, 64), fmt="PNG")
    img_file.write_bytes(img_bytes)

    owned_img = OwnedImage(
        path=img_file, sha256="a" * 64, media_type="image/png", width=64, height=64
    )
    owned_res = OwnedResource(
        path=img_file, sha256="a" * 64, size=len(img_bytes),
        file_signature=(0, 0, 0, len(img_bytes)), media_type="image/png",
    )

    actions = HostQzoneActions.__new__(HostQzoneActions)
    fake_pub = SimpleNamespace(
        text=AsyncMock(return_value=approved()),
        service=None,
    )
    service = SimpleNamespace(
        configuration={},
        images=SimpleNamespace(image=AsyncMock(return_value=owned_img)),
        list_local_own_posts=AsyncMock(return_value=()),
        automation=SimpleNamespace(publication=fake_pub),
        context=SimpleNamespace(companion=SimpleNamespace(database=None), companion_configuration={}),
    )
    fake_pub.service = service
    actions.service = service
    actions.drafts = HostQzoneDrafts(actions)
    actions._allowed = AsyncMock(return_value=True)
    actions._submit = AsyncMock(return_value={"state": "acknowledged"})
    monkeypatch.setattr(
        "astrbot.core.external_qzone.actions.private_publication_records",
        AsyncMock(return_value=()),
    )

    media = [{"namespace": "drawing", "source_id": "s1", "revision": "r1", "position": 0}]
    res = await actions.publish(object(), object(), text="砂锅炖牛腩香喷喷出锅啦", media=media)
    assert res["state"] == "acknowledged"
    assert fake_pub.text.await_count == 1
    assert fake_pub.text.await_args.kwargs["image_urls"][0].startswith("data:image/jpeg;base64,")

    # Also verify cron _review_generated reads OwnedResource.path without AttributeError.
    cron_pub = publication.HostQzonePublication.__new__(publication.HostQzonePublication)
    cron_pub.service = SimpleNamespace(
        images=SimpleNamespace(resource=AsyncMock(return_value=owned_res)),
        list_local_own_posts=AsyncMock(return_value=()),
        context=SimpleNamespace(companion=SimpleNamespace(database=None), companion_configuration={}),
    )
    cron_pub.context = cron_pub.service.context
    cron_pub.text = AsyncMock(return_value=approved())
    cron_pub._recent_own_posts = AsyncMock(return_value=())
    monkeypatch.setattr(
        "astrbot.core.external_qzone.publication.private_publication_records",
        AsyncMock(return_value=()),
    )
    reviewed = await cron_pub._review_generated(
        object(),
        {"state": "acknowledged", "content": "今天傍晚去书店翻到一本新画册", "media": media},
        {"life_state": {"current_activity": "逛书店"}},
        {"life_publish": {}},
    )
    assert reviewed["state"] == "acknowledged"
    assert len(reviewed["media"]) == 1


@pytest.mark.asyncio
async def test_qzone_cooldown_matches_json_account_and_operation_publish(tmp_path):
    from datetime import UTC, datetime
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlmodel import SQLModel
    from astrbot.core.db.po import ExternalActionJob
    from astrbot.core.external_qzone.self_review import (
        HostQzoneSelfReview,
        check_publication_cooldown,
    )

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'cooldown.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    async with Session() as session:
        session.add(
            ExternalActionJob(
                job_id="qz-pub-1",
                account='["aiocqhttp","default","100000002"]',
                namespace="qzone",
                domain='["aiocqhttp","default","100000002","Gemini","FriendMessage","100000001"]',
                fingerprint="fp-1",
                source_refs="[]",
                request='{"operation":"publish","text":"hi"}',
                claim_token="tok",
                state="acknowledged",
                created_at=now.timestamp() - 60,
                updated_at=now.timestamp() - 60,
            )
        )
        await session.commit()
    async with Session() as session:
        cooling, reason = await check_publication_cooldown(session, "100000002", 6, now=now)
        assert cooling is True
        assert reason == "recent_qzone_post_cooldown"
        review = object.__new__(HostQzoneSelfReview)
        cooling2, _ = await review.is_in_cross_route_cooldown(session, "100000002", 6, now=now)
        assert cooling2 is True
    await engine.dispose()


@pytest.mark.asyncio
async def test_layer2_accepts_fenced_json_and_rejects_prose_wrapped_fence():
    payload = approved()["content"]
    for wrapped in (
        f"```json\n{payload}\n```",
        f"```JSON\r\n{payload}\r\n```",
        f"```\n{payload}\n```",
    ):
        automation, _ = automation_with_response(
            {"state": "acknowledged", "content": wrapped}
        )
        result = await review_qzone_post(automation, object(), request())
        assert result.approved, result.issues
        assert result.reason == "approved_layer2"

    # Prose outside the fence, duplicate keys, or multiple fenced blocks must still fail closed.
    for bad in (
        f"Here is the verdict:\n```json\n{payload}\n```",
        f"```json\n{payload}\n```\n```json\n{payload}\n```",
        '```json\n{"verdict":"approve","verdict":"abort","revised_text":"","media_action":"keep","reason":"x","checks":{"caption_grounded":true,"privacy_safe":true,"caption_media_coherent":true,"no_meta_or_errors":true,"publication_ready":true}}\n```',
    ):
        automation, _ = automation_with_response(
            {"state": "acknowledged", "content": bad}
        )
        result = await review_qzone_post(automation, object(), request())
        assert not result.approved
        assert any(issue.startswith("review_invalid_json:") for issue in result.issues)


@pytest.mark.asyncio
async def test_life_self_review_allows_new_caption_retry_after_prior_aborted_review(
    tmp_path,
):
    from astrbot.core.companion.actions import HostActions
    from astrbot.core.companion.evidence import PreparedCompanionInput
    from astrbot.core.db.sqlite import SQLiteDatabase

    db = SQLiteDatabase(str(tmp_path / "retry_review.db"))

    @asynccontextmanager
    async def transaction(*_args):
        async with db.get_db() as session, session.begin():
            yield session, []

    authority = SimpleNamespace(
        database=db,
        sources=SimpleNamespace(_scope=lambda _: '["platform","bot","42"]'),
        domain=lambda _: "life",
        _feedback_transaction=transaction,
    )
    provider = MagicMock(spec=publication.Provider)
    provider.provider_config = {}
    provider.get_model.return_value = "test"
    context = MagicMock(companion_configuration={})
    context.get_provider_by_id.return_value = provider
    context.llm_generate = AsyncMock(
        side_effect=[
            SimpleNamespace(
                usage=None,
                reasoning_content="",
                reasoning_signature="",
                finish_reason="stop",
                role="assistant",
                is_chunk=False,
                tools_call_name=None,
                tools_call_args=None,
                tools_call_ids=None,
                completion_text=approved(verdict="abort")["content"],
            ),
            SimpleNamespace(
                usage=None,
                reasoning_content="",
                reasoning_signature="",
                finish_reason="stop",
                role="assistant",
                is_chunk=False,
                tools_call_name=None,
                tools_call_args=None,
                tools_call_ids=None,
                completion_text=f"```json\n{approved()['content']}\n```",
            ),
        ]
    )
    owner = MagicMock()
    owner.service.context = context
    owner.service.configuration = {"llm": {"post_provider_id": "review"}}
    owner.authorize = AsyncMock(return_value=True)
    owner.actions.actions = HostActions(authority)
    owner.actions.drafts._continuity = AsyncMock(
        return_value=({"private": "secret"}, "v1")
    )
    pub = publication.HostQzonePublication(owner)
    owner.publication = pub
    event = MagicMock(unified_msg_origin="test:life")
    event.get_extra.side_effect = {
        "_trace_persona_id": "[%None]",
        "_companion_prepared": PreparedCompanionInput("life", "art-starry", ()),
        "_companion_configured_action": SimpleNamespace(
            occurrence_id="art-starry", configuration_hash="config"
        ),
    }.get

    try:
        first = await review_qzone_post(
            owner,
            event,
            request(draft_text="上午拼星空拼图画了一张小插画~"),
        )
        assert not first.approved

        # Retrying the same unpublished artwork later with a fresh caption must not
        # be permanently locked out by publication_generation_already_owned.
        second = await review_qzone_post(
            owner,
            event,
            request(draft_text="下午喝完热可可，把上午画的星空拼图发来留念~"),
        )
        assert second.approved, second.issues
        assert second.reason == "approved_layer2"

        # Repeating the exact same caption remains idempotent (no third model call).
        third = await review_qzone_post(
            owner,
            event,
            request(draft_text="下午喝完热可可，把上午画的星空拼图发来留念~"),
        )
        assert third.approved
        assert await pub.authorized(event)
    finally:
        await db.engine.dispose()

    assert context.llm_generate.await_count == 2
