"""Exercise canonical-to-wire timestamps through actual provider serialization."""

import copy
from types import SimpleNamespace

import pytest

from astrbot.core.agent.message import HistorySourceBinding, Message
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.companion.turn_timeline import project, stamp
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.provider.provider import Provider


@pytest.mark.parametrize("count", [2, 4])
def test_prefix_preserves_timeline_and_exact_roles(count):
    def msg(role, text):
        return Message(role=role, content=text)

    def inactive(role, text):
        item = msg(role, text)
        item._no_save = True
        return item

    prefix = [inactive("user", "<reborn_route offline>"), inactive("assistant", "ack")]
    if count == 4:
        prefix.extend([inactive("user", "fixture"), inactive("assistant", "ack2")])
    history = [msg("system", "offline")] + [
        msg("user" if i % 2 == 0 else "assistant", str(i)) for i in range(160)
    ]
    history[-1] = msg("user", "now")
    history[-1]._current_model_turn = True
    pair = ("m", "1" * 64)
    history[1]._source_binding = HistorySourceBinding("scope", "actor", (pair,))
    saved = copy.deepcopy(history)
    runner = ToolLoopAgentRunner()
    runner.req = ProviderRequest()
    runner.provider = SimpleNamespace(
        provider_config={"modalities": ["text"]},
        _ensure_message_to_dicts=lambda rows: Provider._ensure_message_to_dicts(
            None, rows
        ),
    )
    runner._synthetic_prefix_turns = tuple(prefix)
    inserted = []
    wire = runner._sanitize_contexts_for_provider(
        history, current_visual_text="now", inserted_rows=inserted
    )
    assert len(inserted) == count
    assert len(wire) == 161 + count and isinstance(wire[0], dict)
    earlier = 1797800000
    source = SimpleNamespace(
        message_id="now",
        occurred_at=earlier + 600,
        sender_id="owner",
        reply_to=(),
        media_parts=(),
        text="now",
    )
    prepared = SimpleNamespace(
        domain="d", execution=None, current_id="now", sources=[source]
    )
    state = {
        "_trace_persona_id": "actor",
        "_timeline_owner": "d",
        "_companion_prepared": prepared,
        "_timeline_verified": ("scope", "actor", {pair: ("user", "0", earlier, None)}),
    }
    event = SimpleNamespace(
        get_extra=state.get, set_extra=state.__setitem__, get_sender_id=lambda: "owner"
    )
    proof = state["_timeline_verified"]
    assert project(event, wire, history) is wire
    state["_timeline_verified"] = proof
    assert project(event, wire, history, inserted_rows=copy.deepcopy(inserted)) is wire
    state["_timeline_verified"] = proof
    sent = project(event, wire, history, inserted_rows=inserted)
    assert sent[: count + 1] == wire[: count + 1]
    assert stamp(earlier) in str(sent[1 + count])
    assert stamp(earlier + 600) in str(sent[-1])
    assert history == saved
    assert stamp(earlier) not in str(wire)
