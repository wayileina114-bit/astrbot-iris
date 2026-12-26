"""Offline regression tests for the December 26 audit repairs."""

import asyncio
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.core.companion.proactive_schedule import HostProactiveSchedule
from astrbot.core.companion.soul.service import SoulService
from astrbot.core.companion.soul.store import SoulStateStore
from astrbot.core.provider.sources import request_retry
from astrbot.core.skills.skill_manager import SkillManager
from astrbot.core.star.filter.permission import PermissionType, PermissionTypeFilter


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError, type("RateLimitError", (RuntimeError,), {})])
async def test_rem_retry_survives_cache_and_concurrent_wakes(monkeypatch, failure):
    store = SoulStateStore(":memory:")
    service = SoulService(SimpleNamespace(get_config=lambda: {"timezone": "UTC"}), store=store)
    records = [{"memory_id": "m1", "summary": "garden", "scope_tag": "owner_private"}]
    generator = AsyncMock(side_effect=[
        failure(),
        {"title": "雨后的花园", "narrative": "我走进了雨后的花园，看见花瓣上闪烁着晶莹的露珠。" * 3, "atmosphere_tags": ["雨天", "花园"]},
    ])
    monkeypatch.setattr(service, "_dream_records", AsyncMock(return_value=records))
    monkeypatch.setattr(service, "_generate_dream", generator)
    monkeypatch.setattr(service, "_auto_place_dream_on_desk", AsyncMock())
    monkeypatch.setattr(service, "_notify_living_dream_update", Mock())
    monkeypatch.setattr(service.sleep, "_validate_dreams", None)
    start = 1_800_000_000

    async def wake(dt):
        return await service.maybe_run_sleep_cycle(persona_id="cat", domain="private-test", now_ts=start+dt)

    try:
        first = await wake(0)
        assert first["state"] == "built" and first["dream"] is None
        assert (await wake(60))["state"] == "cached"
        assert generator.await_count == 1
        results = await asyncio.gather(wake(610), wake(610))
        assert sorted(item["state"] for item in results) == ["built", "cached"]
        assert len(await store.list_dream_cards("cat", now=start+615)) == 1
        assert (await wake(1800))["state"] == "cached"
        assert generator.await_count == 2
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_repeated_aesthetic_tags_preserve_provenance():
    service = SoulService(store=SoulStateStore(":memory:"))
    try:
        for pid in ("a", "b", "", "b"):
            await service.aesthetics.candidate_genes(persona_id="p", source_tags=["soft lighting"], source_pid=pid)
        rows = await service.store.list_aesthetic_genes("p")
        assert rows[0]["source_pids"] == ["a", "b"]
    finally:
        await service.close()


def test_background_failures_back_off_and_success_resets(monkeypatch):
    now = 10000.0
    monkeypatch.setattr(request_retry, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(request_retry, "_BACKGROUND_FAILURES", {})
    error = RuntimeError()
    error.status_code = 502
    for expected_delay in (15, 60, 300, 900):
        with pytest.raises(RuntimeError) as caught, request_retry.background_provider_call("a"):
            raise error
        assert caught.value is error
        with request_retry.background_provider_call("b"):
            pass
        now += expected_delay - 1
        with pytest.raises(request_retry.BackgroundProviderCoolingDown), request_retry.background_provider_call("a"):
            pytest.fail("A cooling provider must not be called")
        now += 1
    with request_retry.background_provider_call("a"):
        pass
    assert not request_retry._BACKGROUND_FAILURES


def test_proactive_route_identity_survives_reordering_and_removal():
    sched = HostProactiveSchedule.__new__(HostProactiveSchedule)
    sched._llm_call = None
    config = {"provider_id": "primary", "life_enabled": False, "life_provider_id": ""}
    sched._config = lambda: config
    sched._fallback_routes = lambda: ("other",)
    assert sched._route_current(config, "primary", "primary")
    assert sched._route_current(config, "other", "primary")
    sched._fallback_routes = lambda: ()
    assert not sched._route_current(config, "other", "primary")
    assert sched._route_current(config, "primary", "primary")


@pytest.mark.parametrize("name", [".", "..", "trailing.", "file/path", "x\\y", "con"])
def test_skill_name_checked_before_local_filesystem_operations(tmp_path, name):
    mgr = SkillManager.__new__(SkillManager)
    mgr.skills_root = str(tmp_path / "skills")
    marker = tmp_path / "skills" / "keep"
    marker.mkdir(parents=True)
    with pytest.raises(ValueError):
        mgr.delete_skill(name)
    package = tmp_path / "skill.zip"
    with zipfile.ZipFile(package, "w") as z:
        z.writestr("SKILL.md", "demo")
    with pytest.raises(ValueError):
        mgr.install_skill_from_zip(str(package), skill_name_hint=name)
    assert marker.is_dir()


def test_combined_permissions_keep_strictest_condition():
    event = SimpleNamespace(get_group_id=lambda: "g", is_admin=lambda: False, get_extra=lambda *_: True)
    p = PermissionType
    assert not PermissionTypeFilter(p.ADMIN | p.MEMBER).filter(event, {})
    assert not PermissionTypeFilter(p.GROUP_ADMIN | p.SHARED_GROUP_ADMIN).filter(event, {})
    assert not PermissionTypeFilter(p(0)).filter(event, {})
    assert PermissionTypeFilter(p.SHARED_GROUP_ADMIN).filter(event, {})


def test_windows_stdio_inherits_only_required_environment(monkeypatch):
    from astrbot.core.agent.mcp_client import _merge_environment_variables

    monkeypatch.setenv("SHIPYARD_ACCESS_TOKEN", "private")
    monkeypatch.setenv("OTHER_APPLICATION_SECRET", "private")
    env = _merge_environment_variables({"Path": "custom", "EXPLICIT_TOKEN": "server"})
    assert env["Path"] == "custom"
    assert env["EXPLICIT_TOKEN"] == "server"
    assert "SHIPYARD_ACCESS_TOKEN" not in env
    assert "OTHER_APPLICATION_SECRET" not in env
