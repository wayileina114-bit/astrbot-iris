"""Unit tests for DecisionProvider integration in companion group participation."""

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace

import httpx
import pytest

from astrbot.core.companion import participation
from astrbot.core.provider.decision import DecisionService
from astrbot.core.provider.entities import (
    DecisionChoiceAnswer,
    DecisionError,
    ProviderType,
)
from astrbot.core.provider.provider import DecisionProvider
from astrbot.core.provider.sources.system_one_decision_source import (
    SystemOneDecisionProvider,
)


class _DummyRecallEvent:
    def is_set(self) -> bool:
        return False


class _FakeDecisionProvider(DecisionProvider):
    def __init__(self, choice: str | None = "JOIN", error: Exception | None = None):
        super().__init__({"id": "siliconflow_kev4b_decision", "model": "Kev-4B"}, {})
        self.set_model("Kev-4B")
        self._choice = choice
        self._error = error
        self.calls: list[dict] = []

    async def ask(self, questions, state=None, *, request_max_retries=0):
        self.calls.append({"questions": questions, "state": state})
        if self._error is not None:
            raise self._error
        head = next(iter(questions))
        option_ids = list(questions[head].criteria.keys())
        chosen_id = option_ids[0] if self._choice == "JOIN" else option_ids[1]
        probs = {
            option_ids[0]: 0.9 if self._choice == "JOIN" else 0.1,
            option_ids[1]: 0.1 if self._choice == "JOIN" else 0.9,
        }
        return {
            head: DecisionChoiceAnswer(
                choice=chosen_id,
                probability=probs[chosen_id],
                probabilities=probs,
                confidence=0.8,
            )
        }


class _FakeProviderManager:
    def __init__(
        self,
        decision_provider: DecisionProvider | None,
        by_id: dict[str, DecisionProvider] | None = None,
    ):
        self._decision_provider = decision_provider
        self._by_id = dict(by_id or {})
        self.providers_config = []
        self.inst_map = {}

    async def get_using_provider_async(self, provider_type: ProviderType):
        if provider_type == ProviderType.DECISION:
            return self._decision_provider
        return None

    async def get_provider_by_id(self, provider_id: str):
        return self._by_id.get(provider_id)


class _FakeChatProvider:
    def __init__(self, model: str = "workbuddy/kimi-k2.8-preview"):
        self._model = model
        self.provider_config = {"id": f"反代/{model}"}

    def get_model(self) -> str:
        return self._model


class _FakeEvent:
    def __init__(self, message_id: str = "m1", text: str = "这猫粮看着不错呀"):
        self.unified_msg_origin = "default:GroupMessage:123456"
        self._extras: dict = {}
        self.message_obj = SimpleNamespace(message_id=message_id, group_id="123456")
        self._text = text
        self.is_at_or_wake_command = False

    def get_self_id(self) -> str:
        return "bot-1"

    def get_sender_id(self) -> str:
        return "user-1"

    def get_group_id(self) -> str:
        return "123456"

    def get_platform_name(self) -> str:
        return "aiocqhttp"

    def is_private_chat(self) -> bool:
        return False

    def is_stopped(self) -> bool:
        return False

    def get_message_str(self) -> str:
        return self._text

    def get_messages(self) -> list:
        return []

    def get_extra(self, key: str, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key: str, value):
        self._extras[key] = value


class _FakeSources:
    def __init__(self, rows: list[tuple[str, str]], entries: dict):
        self._rows = rows
        self._entries = entries
        self.database = self

    def _scope(self, _event) -> str:
        return "group:123456"

    @asynccontextmanager
    async def get_db(self):
        class _Session:
            def __init__(self, rows):
                self._rows = rows

            async def execute(self, _stmt):
                rows = self._rows

                class _Res:
                    def all(self):
                        return rows

                return _Res()

        yield _Session(self._rows)

    async def read_many_in_session(self, _session, _event, keys, states_only=False):
        if states_only:
            return {k: {"state": self._entries[k]["state"]} for k in keys if k in self._entries}
        return {k: self._entries[k] for k in keys if k in self._entries}

    @contextmanager
    def watch_recalls(self, _watched):
        yield _DummyRecallEvent()


def _build_harness(
    monkeypatch,
    *,
    decision_provider: DecisionProvider | None,
    chat_reply: str = "LISTEN",
    text: str = "这猫粮看着不错呀",
):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    monkeypatch.setattr(
        participation,
        "_resolve_local_now",
        lambda _ctx, _evt: datetime(2026, 12, 17, 14, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
    )

    chat_calls: list[dict] = []

    async def _llm_generate(**kwargs):
        chat_calls.append(kwargs)
        return SimpleNamespace(
            completion_text=chat_reply,
            finish_reason="stop",
            role="assistant",
        )

    event = _FakeEvent(message_id="m2", text=text)
    rows = [("m1", "r1"), ("m2", "r1")]
    entries = {
        ("m1", "r1"): {
            "state": "available",
            "source_kind": "platform_message",
            "delivery_kind": "text",
            "sender_id": "bot-1",
            "text": "我刚刚在看窗外的晚霞喵",
            "occurred_at": 1765951190.0,
            "mentions": (),
            "reply_to": (),
            "assets": (),
        },
        ("m2", "r1"): {
            "state": "available",
            "source_kind": "platform_message",
            "delivery_kind": "text",
            "sender_id": "user-1",
            "text": text,
            "occurred_at": 1765951200.0,
            "mentions": (),
            "reply_to": (),
            "assets": (),
        },
    }
    sources = _FakeSources(rows, entries)
    manager = _FakeProviderManager(decision_provider)
    context = SimpleNamespace(
        sources=sources,
        companion_configuration={},
        decision=DecisionService(manager),
        provider_manager=manager,
        llm_generate=_llm_generate,
        get_all_providers=lambda: [_FakeChatProvider()],
    )
    owner = SimpleNamespace(context=context, active=True)
    context.companion_hooks = owner
    admission = participation.GroupAdmission(
        owner=owner,
        scope="group:123456",
        origin="default:GroupMessage:123456",
        source_id="m2",
        revision="r1",
    )
    event.set_extra("_companion_group_admission", admission)
    return event, admission, chat_calls


@pytest.mark.asyncio
async def test_group_participation_prefers_decision_provider_join(monkeypatch):
    decision_provider = _FakeDecisionProvider(choice="JOIN")
    event, admission, chat_calls = _build_harness(
        monkeypatch, decision_provider=decision_provider, chat_reply="LISTEN"
    )

    joined = await participation.should_join_group(event, admission)

    assert joined is True
    assert len(decision_provider.calls) == 1
    assert chat_calls == []
    state = decision_provider.calls[0]["state"]
    assert isinstance(state, dict)
    assert isinstance(state.get("messages"), list)
    assert any(msg.get("new") is True for msg in state["messages"])


@pytest.mark.asyncio
async def test_group_participation_prefers_decision_provider_listen(monkeypatch):
    decision_provider = _FakeDecisionProvider(choice="LISTEN")
    event, admission, chat_calls = _build_harness(
        monkeypatch, decision_provider=decision_provider, chat_reply="JOIN"
    )

    joined = await participation.should_join_group(event, admission)

    assert joined is False
    assert len(decision_provider.calls) == 1
    assert chat_calls == []


@pytest.mark.asyncio
async def test_group_participation_falls_back_to_chat_llm_on_decision_error(monkeypatch):
    decision_provider = _FakeDecisionProvider(error=DecisionError("upstream 503"))
    event, admission, chat_calls = _build_harness(
        monkeypatch, decision_provider=decision_provider, chat_reply="JOIN"
    )

    joined = await participation.should_join_group(event, admission)

    assert joined is True
    assert len(decision_provider.calls) == 1
    assert len(chat_calls) == 1


@pytest.mark.asyncio
async def test_system_one_decision_provider_siliconflow_contract():
    seen: list[dict] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            {
                "url": str(request.url),
                "auth": request.headers.get("authorization"),
                "body": request.read().decode("utf-8"),
            }
        )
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

    provider = SystemOneDecisionProvider(
        {
            "id": "siliconflow_kev4b_decision",
            "api_base": "https://api.siliconflow.cn/v1/systemone",
            "model": "Kev-4B",
            "key": "test-key",
            "timeout": 2,
            "total_timeout": 4,
        },
        {},
        transport=httpx.MockTransport(_handler),
    )
    service = DecisionService(_FakeProviderManager(provider))
    answer = await service.choose(
        participation._GROUP_JOIN_DECISION_QUESTION,
        participation._GROUP_JOIN_DECISION_CRITERIA,
        state={"messages": [{"line": 1, "text": "hello", "new": True}]},
    )
    await provider.terminate()

    assert answer.choice == "JOIN"
    assert seen[0]["url"] == "https://api.siliconflow.cn/v1/systemone"
    assert seen[0]["auth"] == "Bearer test-key"


@pytest.mark.asyncio
async def test_group_participation_disabled_in_config_skips_classifiers(monkeypatch):
    decision_provider = _FakeDecisionProvider(choice="JOIN")
    event, admission, chat_calls = _build_harness(
        monkeypatch, decision_provider=decision_provider, chat_reply="JOIN"
    )
    admission.owner.context.companion_configuration = {
        "proactive": {"group_participation": {"enabled": False}}
    }

    joined = await participation.should_join_group(event, admission)

    assert joined is False
    assert decision_provider.calls == []
    assert chat_calls == []


@pytest.mark.asyncio
async def test_group_participation_respects_explicit_decision_and_fallback_ids(
    monkeypatch,
):
    default_dp = _FakeDecisionProvider(choice="LISTEN")
    custom_dp = _FakeDecisionProvider(error=DecisionError("custom 503"))
    event, admission, chat_calls = _build_harness(
        monkeypatch, decision_provider=default_dp, chat_reply="JOIN"
    )
    custom_chat = _FakeChatProvider(model="ai-studio/gemini-4-carbon")
    custom_chat.provider_config = {"id": "custom_fallback_chat"}
    admission.owner.context.get_all_providers = lambda: [
        _FakeChatProvider(),
        custom_chat,
    ]
    admission.owner.context.provider_manager._by_id["custom_dp"] = custom_dp
    admission.owner.context.companion_configuration = {
        "proactive": {
            "group_participation": {
                "enabled": True,
                "decision_provider_id": "custom_dp",
                "fallback_provider_id": "custom_fallback_chat",
            }
        }
    }

    joined = await participation.should_join_group(event, admission)

    assert joined is True
    assert default_dp.calls == []
    assert len(custom_dp.calls) == 1
    assert len(chat_calls) == 1
    assert chat_calls[0]["chat_provider_id"] == "custom_fallback_chat"


@pytest.mark.asyncio
async def test_model_routes_exposes_group_participation_decision_and_fallback():
    from astrbot.core.companion.model_routes import read_model_routes

    dp = _FakeDecisionProvider(choice="JOIN")
    manager = _FakeProviderManager(dp)
    manager.inst_map = {"siliconflow_kev4b_decision": dp}
    context = SimpleNamespace(provider_manager=manager, get_all_stars=lambda: [])
    companion_config = {
        "proactive": {
            "group_participation": {
                "enabled": True,
                "decision_provider_id": "siliconflow_kev4b_decision",
                "fallback_provider_id": "",
            }
        }
    }

    result = await read_model_routes(context, companion_config)
    proactive_group = next(g for g in result["groups"] if g["name"] == "主动思考")
    routes_by_path = {r["path"]: r for r in proactive_group["routes"]}

    assert "proactive.group_participation.decision_provider_id" in routes_by_path
    assert "proactive.group_participation.fallback_provider_id" in routes_by_path
    dec_route = routes_by_path["proactive.group_participation.decision_provider_id"]
    assert dec_route["task"] == "群聊插话决策模型"
    assert dec_route["provider"] == "siliconflow_kev4b_decision"
    assert dec_route["model"] == "Kev-4B"
    assert dec_route["state"] == "loaded"
    fb_route = routes_by_path["proactive.group_participation.fallback_provider_id"]
    assert fb_route["task"] == "群聊插话兜底模型"
    assert fb_route["state"] == "automatic"
    assert fb_route["note"] == "按内置轻量分类列表回退"


@pytest.mark.asyncio
async def test_group_participation_three_tier_fallback_kev_to_kimi_to_carbon(
    monkeypatch,
):
    decision_provider = _FakeDecisionProvider(error=DecisionError("kev 503"))
    event, admission, _ = _build_harness(
        monkeypatch, decision_provider=decision_provider, chat_reply="LISTEN"
    )
    kimi = _FakeChatProvider(model="workbuddy/kimi-k2.8-preview")
    kimi.provider_config = {"id": "反代/workbuddy/kimi-k2.8-preview"}
    carbon = _FakeChatProvider(model="ai-studio/gemini-4-carbon")
    carbon.provider_config = {"id": "反代/ai-studio/gemini-4-carbon"}
    admission.owner.context.get_all_providers = lambda: [kimi, carbon]
    admission.owner.context.companion_configuration = {
        "proactive": {
            "group_participation": {
                "enabled": True,
                "decision_provider_id": "",
                "fallback_provider_id": "反代/workbuddy/kimi-k2.8-preview",
            }
        }
    }

    called: list[str] = []

    async def _llm_generate(**kwargs):
        called.append(kwargs["chat_provider_id"])
        if kwargs["chat_provider_id"] == "反代/workbuddy/kimi-k2.8-preview":
            raise DecisionError("temporary upstream failure", status_code=502, category="upstream_unavailable",retryable=True)
        return SimpleNamespace(
            completion_text="JOIN", finish_reason="stop", role="assistant"
        )

    admission.owner.context.llm_generate = _llm_generate

    joined = await participation.should_join_group(event, admission)

    assert joined is True
    assert len(decision_provider.calls) == 1
    assert called == [
        "反代/workbuddy/kimi-k2.8-preview",
        "反代/ai-studio/gemini-4-carbon",
    ]


def test_provider_manager_suppresses_pre_init_not_found_warning(caplog):
    from astrbot.core.provider.manager import ProviderManager

    pm = ProviderManager.__new__(ProviderManager)
    pm._initialized = False
    pm.inst_map = {}
    pm.provider_insts = []
    pm.stt_provider_insts = []
    pm.tts_provider_insts = []
    pm.decision_provider_insts = []
    pm.curr_decision_provider_inst = None
    pm.acm = SimpleNamespace(
        get_conf=lambda _umo: {
            "provider_stt_settings": {
                "enable": True,
                "provider_id": "siliconflow_qwen3_asr_1_7b",
            }
        }
    )

    with caplog.at_level("WARNING"):
        res = pm._resolve_using_provider(ProviderType.SPEECH_TO_TEXT, None, None)
    assert res is None
    assert "was not found" not in caplog.text

    pm._initialized = True
    with caplog.at_level("WARNING"):
        res2 = pm._resolve_using_provider(ProviderType.SPEECH_TO_TEXT, None, None)
    assert res2 is None
    assert "siliconflow_qwen3_asr_1_7b was not found" in caplog.text


@pytest.mark.asyncio
async def test_group_participation_recognizes_kimi_k32_flash_as_reasoning_classifier(
    monkeypatch,
):
    k28 = _FakeChatProvider(model="workbuddy/kimi-k2.8-preview")
    k32 = _FakeChatProvider(model="workbuddy/kimi-k3.2-flash")
    carbon = _FakeChatProvider(model="ai-studio/gemini-4-carbon")

    assert participation._uses_reasoning_classifier(k32) is True
    chain = participation._select_group_join_fallback_chain([k28, k32, carbon])
    assert [p.get_model() for p in chain] == [
        "workbuddy/kimi-k3.2-flash",
        "ai-studio/gemini-4-carbon",
    ]

    event, admission, _ = _build_harness(
        monkeypatch, decision_provider=None, chat_reply="JOIN"
    )
    admission.owner.context.get_all_providers = lambda: [k32, carbon]
    admission.owner.context.companion_configuration = {
        "proactive": {
            "group_participation": {
                "enabled": True,
                "decision_provider_id": "",
                "fallback_provider_id": "反代/workbuddy/kimi-k3.2-flash",
            }
        }
    }

    captured: list[dict] = []

    async def _llm_generate(**kwargs):
        captured.append(kwargs)
        return SimpleNamespace(
            completion_text="JOIN", finish_reason="stop", role="assistant"
        )

    admission.owner.context.llm_generate = _llm_generate

    joined = await participation.should_join_group(event, admission)

    assert joined is True
    assert len(captured) == 1
    assert captured[0]["chat_provider_id"] == "反代/workbuddy/kimi-k3.2-flash"
    assert captured[0]["max_tokens"] == participation._REASONING_CLASSIFIER_MAX_TOKENS

