import base64
import io
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from astrbot.core.companion.actions import HostActions
from astrbot.core.companion.consolidation_schedule import _is_timeout_error
from astrbot.core.companion.evidence import PreparedCompanionInput
from astrbot.core.companion.life import _react
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.external_parser import service as parser_service_mod
from astrbot.core.external_parser.service import HostParser
from astrbot.core.external_pixiv import lolicon as pixiv_lolicon_mod
from astrbot.core.external_pixiv import service as pixiv_service_mod
from astrbot.core.external_pixiv.media import _compact_life_image
from astrbot.core.external_pixiv.protocol import PixivError
from astrbot.core.external_pixiv.service import HostPixivService
from astrbot.core.message.components import Plain
from astrbot.core.message.message_event_result import MessageChain


class _DummyEvent:
    def __init__(self, group_id="655127877", sender_id="100000001", self_id="100000002"):
        self._group_id = group_id
        self._sender_id = sender_id
        self._self_id = self_id
        self.bot = SimpleNamespace()
        self._extras = {}

    def get_group_id(self):
        return self._group_id

    def get_sender_id(self):
        return self._sender_id

    def get_self_id(self):
        return self._self_id

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value


@pytest.mark.asyncio
async def test_parser_send_chain_settles_as_acknowledged_through_host_actions(
    monkeypatch, tmp_path
):
    db = SQLiteDatabase(str(tmp_path / "test.db"))
    await db.initialize()
    try:
        scope = '["aiocqhttp","default","100000002","GroupMessage","655127877"]'
        domain = '["aiocqhttp","default","100000002","Gemini","GroupMessage","655127877"]'
        recorded = []

        class _FakeSources:
            def _scope(self, _e):
                return scope

            def freeze_delivery(self, sc, mid, components, **kwargs):
                return {"scope": sc, "message_id": mid, "components": components, **kwargs}

            async def record(self, obs):
                recorded.append(obs)

            async def read_in_session(self, _session, _event, _identity, revision=None):
                return {"state": "available"}

        class _FakeAuthority:
            def __init__(self):
                self.database = db
                self.sources = _FakeSources()

            def domain(self, _e):
                return domain

            @asynccontextmanager
            async def _feedback_transaction(self, _event, _prepared, _extra):
                async with self.database.get_db() as session:
                    yield session, {}
                    await session.commit()

            async def _authorized_sources_in_session(self, _session, _event, refs):
                return list(refs)

        authority = _FakeAuthority()
        actions = HostActions(authority)

        parser = HostParser.__new__(HostParser)
        parser.sources = authority.sources
        parser.actions = actions

        async def fake_send_message(
            *,
            bot,
            message_chain,
            event,
            is_group,
            session_id,
            receipt_callback=None,
            before_send=None,
        ):
            if before_send is not None:
                await before_send()
            if receipt_callback is not None:
                receipt_callback({"message_id": -938174405}, [{"type": "text", "data": {"text": "card"}}])

        monkeypatch.setattr(
            parser_service_mod.AiocqhttpMessageEvent, "send_message", staticmethod(fake_send_message)
        )

        event = _DummyEvent()
        prepared = PreparedCompanionInput(
            domain=domain,
            current_id="-661488401",
            sources=(
                SimpleNamespace(
                    message_id="-661488401",
                    revision="rev-1",
                    sender_id="100000001",
                ),
            ),
        )
        event.set_extra("_companion_prepared", prepared)

        result = await parser._send_chain(
            event,
            {
                "trigger": "-661488401",
                "url": "https://www.bilibili.com/video/BV1YJwWzyEM1",
                "part": "text",
                "position": None,
                "send_group": 0,
                "destination": scope,
            },
            MessageChain([Plain("card")], type="parser"),
            AsyncMock(return_value=True),
        )
        assert result["state"] == "acknowledged"
        assert result["protocol_accepted"] is True
        assert result["message_ids"] == ["-938174405"]
        assert result["recipient_delivery_confirmed"] is False
        assert len(recorded) == 1
    finally:
        await db.engine.dispose()


def test_compact_life_image_shrinks_large_artwork_and_preserves_small():
    # Large 2000x1600 noisy RGBA PNG > 220 KiB should be downscaled to <=1024 JPEG
    large = Image.effect_noise((2000, 1600), 60).convert("RGBA")
    buf = io.BytesIO()
    large.save(buf, format="PNG")
    raw_large = buf.getvalue()
    assert len(raw_large) > 220 * 1024

    out_bytes, out_mime = _compact_life_image(raw_large, "image/png")
    assert out_mime == "image/jpeg"
    assert len(out_bytes) < len(raw_large)
    with Image.open(io.BytesIO(out_bytes)) as checked:
        assert max(checked.size) <= 1024
        assert checked.mode == "RGB"

    # Small 320x240 PNG stays untouched
    small = Image.new("RGB", (320, 240), (120, 80, 200))
    buf2 = io.BytesIO()
    small.save(buf2, format="PNG")
    raw_small = buf2.getvalue()
    same_bytes, same_mime = _compact_life_image(raw_small, "image/png")
    assert same_mime == "image/png"
    assert same_bytes == raw_small

    # Verify output is valid base64 data URL compatible with store_life_preview_image
    data_url = f"data:{out_mime};base64,{base64.b64encode(out_bytes).decode('ascii')}"
    assert data_url.startswith("data:image/jpeg;base64,")


@pytest.mark.asyncio
async def test_explore_for_life_retries_transient_lolicon_http_503(monkeypatch):
    calls = []

    class _FakeLolicon:
        def __init__(self, client, *, timeout, exclude_ai=True):
            pass

        async def fetch(self, *, tag, count, r18=0):
            calls.append(tag)
            if len(calls) == 1:
                raise PixivError("lolicon_http_503")
            return [
                {
                    "pid": "72561310",
                    "page": 0,
                    "title": "winter art",
                    "author": "artist",
                    "tags": ["winter"],
                }
            ]

    monkeypatch.setattr(pixiv_lolicon_mod, "LoliconProtocol", _FakeLolicon)
    monkeypatch.setattr(pixiv_service_mod.asyncio, "sleep", AsyncMock())

    svc = HostPixivService.__new__(HostPixivService)
    svc.client = SimpleNamespace()
    svc.media = SimpleNamespace(life_image=AsyncMock(return_value="data:image/jpeg;base64,abc"))
    svc.sources = SimpleNamespace(
        database=SimpleNamespace(get_preference=AsyncMock(return_value=None))
    )
    svc._protocols = {}
    svc._closed = False
    svc._active = True
    svc.context = SimpleNamespace(
        companion_pixiv=svc,
        companion_configuration={
            "capability_activation": {"pixiv": True},
            "proactive": {"life_enabled": True, "life_allow_pixiv_explore": True},
            "pixiv": {
                "pixiv_source": {"lolicon_exclude_ai": True, "pixiv_refresh_token": ""},
                "runtime": {"request_timeout": 30},
            },
        },
    )

    rows = await svc.explore_for_life("winter", limit=1)
    assert len(calls) == 2
    assert len(rows) == 1
    assert rows[0]["pid"] == "72561310"


@pytest.mark.asyncio
async def test_life_react_logs_warning_on_timeout(caplog):
    async def slow_react(_prompt, **_kw):
        raise TimeoutError("timed out")

    with caplog.at_level("WARNING"):
        res = await _react(slow_react, "explore_pixiv", [{"pid": "1"}], ["data:image/jpeg;base64,a"])
    assert res == {}
    assert any("explore_pixiv" in r.getMessage() and "TimeoutError" in r.getMessage() for r in caplog.records)


def test_consolidation_timeout_error_recognition():
    class APITimeoutError(Exception):
        pass

    class ReadTimeout(Exception):
        pass

    assert _is_timeout_error(TimeoutError())
    assert _is_timeout_error(APITimeoutError("Request timed out."))
    wrapped = RuntimeError("outer")
    wrapped.__cause__ = ReadTimeout("read timed out")
    assert _is_timeout_error(wrapped)
    assert not _is_timeout_error(ValueError("bad json"))


@pytest.mark.asyncio
async def test_llm_generate_forwards_request_timeout_only_when_provider_supports_it():
    from astrbot.core.provider.provider import Provider
    from astrbot.core.star.context import Context

    seen_openai = {}
    seen_other = {}

    class _FakeOpenAIProvider(Provider):
        default_params = frozenset({"messages", "model", "timeout"})

        def __init__(self):
            pass

        def get_current_key(self):
            return ""

        def set_key(self, key):
            pass

        async def get_models(self):
            return []

        async def text_chat(self, **kwargs):
            seen_openai.update(kwargs)
            return SimpleNamespace(completion_text="ok", usage=None)

    class _FakeOtherProvider(Provider):
        def __init__(self):
            pass

        def get_current_key(self):
            return ""

        def set_key(self, key):
            pass

        async def get_models(self):
            return []

        async def text_chat(self, **kwargs):
            seen_other.update(kwargs)
            return SimpleNamespace(completion_text="ok", usage=None)

    providers = {
        "p_openai": _FakeOpenAIProvider(),
        "p_other": _FakeOtherProvider(),
    }

    ctx = Context.__new__(Context)
    ctx.provider_manager = SimpleNamespace(
        get_provider_by_id=AsyncMock(side_effect=lambda pid: providers.get(pid))
    )

    await ctx.llm_generate(
        chat_provider_id="p_openai",
        umo="default:GroupMessage:655127877",
        prompt="hi",
        request_timeout=180.0,
    )
    assert seen_openai.get("timeout") == 180.0
    assert "request_timeout" not in seen_openai

    await ctx.llm_generate(
        chat_provider_id="p_other",
        umo="default:GroupMessage:655127877",
        prompt="hi",
        request_timeout=180.0,
    )
    assert "timeout" not in seen_other
    assert "request_timeout" not in seen_other


@pytest.mark.asyncio
async def test_consolidation_normalizes_empty_and_int_dossier_source_ids(caplog):
    import json
    from astrbot.core.companion.consolidation import CompanionConsolidator

    domain = '["aiocqhttp","default","100000002","Gemini","GroupMessage","655127877"]'
    src = SimpleNamespace(message_id="674117955", revision="r1", sender_id="100000001")
    prepared = PreparedCompanionInput(domain=domain, current_id="674117955", sources=(src,))
    batch_items = [
        {"message_id": "674117955", "sender_id": "100000001", "sender_name": "u", "occurred_at": 1796700000, "text": "hello"}
    ]

    calls = []

    async def fake_update(_event, _prep, **kwargs):
        calls.append(kwargs["source_ids"])
        sids = kwargs["source_ids"]
        if sids is not None and any(s != "674117955" for s in sids):
            return {"ok": False, "code": "invalid_source_ids"}
        return {"ok": True, "revision": 9}

    authority = SimpleNamespace(
        dossier=SimpleNamespace(
            consolidation_snapshot=AsyncMock(return_value=({"revision": 8, "content": "## old"}, 8)),
            update=fake_update,
        ),
        recall=AsyncMock(return_value=[]),
        journal=SimpleNamespace(consolidation_diary=AsyncMock(return_value=None)),
        remember=AsyncMock(return_value=[]),
        context=SimpleNamespace(
            companion_configuration={},
            get_config=lambda _umo=None: {"timezone": "Asia/Shanghai"},
        ),
    )
    consolidator = CompanionConsolidator(authority)
    consolidator.select_pending_batch = AsyncMock(return_value=(prepared, batch_items))

    event = _DummyEvent()
    event.message_obj = SimpleNamespace(message_id="", sender=SimpleNamespace(user_id="655127877"))
    event.unified_msg_origin = "default:GroupMessage:655127877"

    # 1. Empty source_ids [] -> safely falls back to None (prepared.current_id)
    out1 = await consolidator.consolidate(
        event,
        llm_call=AsyncMock(
            return_value=json.dumps(
                {"memories": [], "dossier": {"content": "## new", "source_ids": []}, "memory_reviewed": True}
            )
        ),
    )
    assert out1["state"] == "completed"
    assert calls[-1] is None

    # 2. Integer source_ids [674117955] -> coerced to ["674117955"]
    out2 = await consolidator.consolidate(
        event,
        llm_call=AsyncMock(
            return_value=json.dumps(
                {"memories": [], "dossier": {"content": "## new", "source_ids": [674117955]}, "memory_reviewed": True}
            )
        ),
    )
    assert out2["state"] == "completed"
    assert calls[-1] == ["674117955"]

    # 3. Unknown out-of-batch source_id -> still rejected and logs safe count diagnostic
    with caplog.at_level("WARNING"):
        out3 = await consolidator.consolidate(
            event,
            llm_call=AsyncMock(
                return_value=json.dumps(
                    {"memories": [], "dossier": {"content": "## new", "source_ids": ["999999"]}, "memory_reviewed": True}
                )
            ),
        )
    assert out3["state"] == "partial"
    assert "dossier_rejected: invalid_source_ids" in out3["errors"]
    assert any("provided=1, matched=0" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_probe_media_and_assemble_video_succeed_with_real_ffprobe(tmp_path):
    import shutil
    import subprocess
    from astrbot.core.external_parser.media import assemble_video
    from astrbot.core.utils.source_media_probe import probe_media

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe unavailable")

    video_only = tmp_path / "video.m4s"
    audio_only = tmp_path / "audio.m4s"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=32x32:d=0.4",
            "-c:v",
            "libx264",
            "-f",
            "mp4",
            str(video_only),
        ],
        check=True,
    )
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=0.4",
            "-c:a",
            "aac",
            "-f",
            "mp4",
            str(audio_only),
        ],
        check=True,
    )

    assembled = tmp_path / "complete.mp4"
    result = await assemble_video(
        [video_only],
        audio_only,
        assembled,
        max_bytes=10 * 1024 * 1024,
        timeout=30,
    )
    assert result == assembled
    assert assembled.exists() and assembled.stat().st_size > 0

    meta = await probe_media(assembled, kind="video")
    assert meta["kind"] == "video"
    assert meta["has_audio"] is True
    assert meta["duration_ms"] is not None and meta["duration_ms"] > 0
    stream_kinds = {s["kind"] for s in meta["streams"]}
    assert stream_kinds == {"video", "audio"}
