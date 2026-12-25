"""Regressions ensuring REM dreams and shared desk text respect companion model routing."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from astrbot.core.companion.soul.service import SoulService
from astrbot.core.provider.entities import LLMResponse
from data.plugins.astrbot_plugin_cat_companion.desk_mri_api import DeskMriApiMixin


def _provider(name: str):
    p = MagicMock()
    p.name = name
    p.text_chat = AsyncMock(
        return_value=LLMResponse(
            role="assistant",
            completion_text='{"title":"星河晚梦","narrative":"我窝在窗边听雨，梦见猫耳沾了一点暖黄灯光。","atmosphere_tags":["暖灯","冬雨"]}',
        )
    )
    return p


def _context(*, proactive_cfg: dict, providers: dict, default_provider, use_sync_default: bool = False):
    ctx = SimpleNamespace(
        companion_configuration={"proactive": proactive_cfg},
        get_provider_by_id=MagicMock(side_effect=lambda pid: providers.get(pid)),
        persona_manager=SimpleNamespace(get_persona_v3_by_id=lambda _pid: {"prompt": "你是猫猫。"}),
    )
    if use_sync_default:
        ctx.get_using_provider = MagicMock(return_value=default_provider)
    else:
        ctx.get_using_provider_async = AsyncMock(return_value=default_provider)
        ctx.get_using_provider = MagicMock(return_value=default_provider)
    return ctx


@pytest.mark.asyncio
async def test_dream_provider_prefers_life_then_proactive_then_default():
    life_p = _provider("life-neon")
    pro_p = _provider("proactive-neon")
    default_p = _provider("default-helium")
    providers = {"neon-life": life_p, "neon-pro": pro_p}

    # 1. Both configured -> life_provider_id wins, default never touched.
    ctx1 = _context(
        proactive_cfg={"life_provider_id": "neon-life", "provider_id": "neon-pro"},
        providers=providers,
        default_provider=default_p,
    )
    assert await SoulService._resolve_dream_provider(ctx1) is life_p
    ctx1.get_using_provider_async.assert_not_awaited()
    ctx1.get_using_provider.assert_not_called()

    # 2. life_provider_id unset -> proactive.provider_id wins, default never touched.
    ctx2 = _context(
        proactive_cfg={"life_provider_id": "", "provider_id": "neon-pro"},
        providers=providers,
        default_provider=default_p,
    )
    assert await SoulService._resolve_dream_provider(ctx2) is pro_p
    ctx2.get_using_provider_async.assert_not_awaited()
    ctx2.get_using_provider.assert_not_called()

    # 3. life_provider_id unavailable -> falls back to provider_id.
    ctx3 = _context(
        proactive_cfg={"life_provider_id": "missing", "provider_id": "neon-pro"},
        providers=providers,
        default_provider=default_p,
    )
    assert await SoulService._resolve_dream_provider(ctx3) is pro_p
    ctx3.get_using_provider_async.assert_not_awaited()

    # 4. Neither configured/available -> falls back to async default provider.
    ctx4 = _context(
        proactive_cfg={"life_provider_id": "missing", "provider_id": "also-missing"},
        providers=providers,
        default_provider=default_p,
    )
    assert await SoulService._resolve_dream_provider(ctx4) is default_p
    ctx4.get_using_provider_async.assert_awaited_once()

    # 5. No async getter -> falls back to sync get_using_provider.
    ctx5 = _context(
        proactive_cfg={},
        providers={},
        default_provider=default_p,
        use_sync_default=True,
    )
    assert await SoulService._resolve_dream_provider(ctx5) is default_p
    ctx5.get_using_provider.assert_called_once()


@pytest.mark.asyncio
async def test_generate_dream_calls_configured_life_provider_not_default():
    life_p = _provider("life-neon")
    default_p = _provider("default-helium")
    ctx = _context(
        proactive_cfg={"life_provider_id": "neon-life", "provider_id": ""},
        providers={"neon-life": life_p},
        default_provider=default_p,
    )
    soul = object.__new__(SoulService)
    soul.context = ctx
    soul.store = SimpleNamespace(
        get_mood_state=AsyncMock(return_value={"warmth": 0.8}),
        list_active_obsessions=AsyncMock(return_value=[]),
        list_aesthetic_genes=AsyncMock(return_value=[]),
    )

    result = await soul._generate_dream(
        {
            "persona_id": "gemini",
            "digest": "今天雨停了，窗边有暖阳。",
            "desk_clues": (),
            "previous_titles": (),
        },
        now=1_700_000_000.0,
    )
    assert isinstance(result, str) and "星河晚梦" in result
    life_p.text_chat.assert_awaited_once()
    default_p.text_chat.assert_not_awaited()
    ctx.get_using_provider_async.assert_not_awaited()


@pytest.mark.asyncio
async def test_desk_text_provider_prefers_life_then_proactive_then_default():
    life_p = _provider("life-neon")
    pro_p = _provider("proactive-neon")
    default_p = _provider("default-helium")
    providers = {"neon-life": life_p, "neon-pro": pro_p}

    ctx1 = _context(
        proactive_cfg={"life_provider_id": "neon-life", "provider_id": "neon-pro"},
        providers=providers,
        default_provider=default_p,
    )
    assert await DeskMriApiMixin._desk_text_provider(ctx1) is life_p
    ctx1.get_using_provider_async.assert_not_awaited()
    ctx1.get_using_provider.assert_not_called()

    ctx2 = _context(
        proactive_cfg={"life_provider_id": "  ", "provider_id": "neon-pro"},
        providers=providers,
        default_provider=default_p,
    )
    assert await DeskMriApiMixin._desk_text_provider(ctx2) is pro_p
    ctx2.get_using_provider_async.assert_not_awaited()

    ctx3 = _context(
        proactive_cfg={},
        providers=providers,
        default_provider=default_p,
    )
    assert await DeskMriApiMixin._desk_text_provider(ctx3) is default_p
    ctx3.get_using_provider_async.assert_awaited_once()

    ctx4 = _context(
        proactive_cfg={"life_provider_id": "missing"},
        providers=providers,
        default_provider=default_p,
        use_sync_default=True,
    )
    assert await DeskMriApiMixin._desk_text_provider(ctx4) is default_p
    ctx4.get_using_provider.assert_called_once()
