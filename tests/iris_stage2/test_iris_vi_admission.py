import asyncio

import httpx
import pytest

from tests.test_participation_decision_provider import (
    SystemOneDecisionProvider,
    _build_harness,
    participation,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["stable", "disable", "gen", "stop", "expiry"])
async def test_queued(mode, monkeypatch):
    sent = []

    async def transfer(r):
        sent.append("QUEUEFLAG" in r.content.decode())
        return httpx.Response(
            200,
            json={
                "model": "Kev-4B",
                "answers": {
                    "answer": {
                        "type": "choice",
                        "choice": "o1",
                        "confidence": 0.8,
                        "probabilities": {"o1": 0.9, "o2": 0.1},
                    }
                },
            },
        )

    p = SystemOneDecisionProvider(
        {
            "id": "chosen",
            "api_base": "https://offline.invalid/v1/systemone",
            "model": "Kev-4B",
            "key": "fake",
            "timeout": 2,
            "total_timeout": 4,
        },
        {},
        transport=httpx.MockTransport(transfer),
    )
    try:
        e, ad, chat = _build_harness(
            monkeypatch,
            decision_provider=p,
            chat_reply="JOIN",
            text="这猫粮看着不错呀QUEUEFLAG",
        )
        ctx = ad.owner.context
        cfg = {"enabled": True}
        ctx.companion_configuration = {"proactive": {"group_participation": cfg}}
        p.request_semaphore = asyncio.Semaphore(0)
        loop = asyncio.get_running_loop()
        task = asyncio.create_task(
            participation.should_join_group(
                e, ad, deadline=loop.time() + (0.1 if mode == "expiry" else 2)
            )
        )
        for _ in range(1000):
            if p.request_semaphore._waiters:
                break
            await asyncio.sleep(0.001)
        assert p.request_semaphore._waiters
        if mode == "disable":
            cfg["enabled"] = False
        if mode == "gen":
            ctx.decision.provider_manager._registration_generation = 999
        if mode == "stop":
            ad.owner.active = False
        if mode == "expiry":
            await asyncio.sleep(0.2)
        p.request_semaphore.release()
        ans = await task
        print("QUEUED", mode, sent, ans, len(chat))
        assert sent == ([True] if mode == "stable" else []) and ans == (
            mode == "stable"
        )
    finally:
        await p.client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TypeError, ValueError])
async def test_adapter_exception_does_not_resubmit(monkeypatch, failure):
    from tests.test_participation_decision_provider import (
        DecisionService,
        _FakeDecisionProvider,
        _FakeProviderManager,
    )

    p = _FakeDecisionProvider()
    calls = []

    async def broken(*args, timeout=None, **kwargs):
        calls.append(timeout)
        raise failure("after submission")

    monkeypatch.setattr(p, "ask", broken)
    with pytest.raises(failure):
        await DecisionService(_FakeProviderManager(p)).ask({}, provider=p, timeout=1)
    assert calls == [1]


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("unknown"),
        ValueError("bad output"),
        participation.DecisionError(
            "partial", category="timeout", retryable=True, has_partial_output=True
        ),
    ],
)
def test_ambiguous_or_partial_provider_result_stops(failure):
    assert participation._classify_participation_error(failure)[0] is False
