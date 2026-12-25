"""Test the complete projected message sequence against independent expectations."""

import hashlib
import json
import time
from pathlib import Path

import pytest

from astrbot.core.agent.message import SourceReference, bind_checkpoint_messages
from astrbot.core.companion.evidence import PreparedCompanionInput, PreparedSource
from astrbot.core.companion.history import HistorySources
from tests.iris_stage2 import swarm_scale as gpd
from tests.iris_stage2.test_qq_turn import (
    OWNER_DM,
    OWNER_ID,
    PERSONA,
    SELF_ID,
    _make_qq_event,
    build_real_qq_runtime,
    seed_real_source,
)


def _tc_norm(tcs):
    if not tcs:
        return None
    out = []
    for tc in tcs:
        if isinstance(tc, dict):
            out.append(tc)
        elif hasattr(tc, "model_dump"):
            out.append(tc.model_dump())
        elif hasattr(tc, "__dict__"):
            out.append({k: v for k, v in vars(tc).items() if not k.startswith("_")})
        else:
            out.append(str(tc))
    return out


def _proj_digest(view):
    norm = []
    for m in view:
        if isinstance(m, dict):
            norm.append(
                {
                    "role": m.get("role"),
                    "content": m.get("content"),
                    "tool_calls": _tc_norm(m.get("tool_calls")),
                    "tool_call_id": m.get("tool_call_id"),
                }
            )
        else:
            norm.append(
                {
                    "role": getattr(m, "role", None),
                    "content": getattr(m, "content", None),
                    "tool_calls": _tc_norm(getattr(m, "tool_calls", None)),
                    "tool_call_id": getattr(m, "tool_call_id", None),
                }
            )
    raw = json.dumps(
        norm, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest(), len(norm)


@pytest.mark.asyncio
async def test_authorized_projection(tmp_path, monkeypatch):
    work = tmp_path
    mp = monkeypatch
    (work / "rt").mkdir(parents=True, exist_ok=True)
    db, sources, comp, soul, hooks, refs = await build_real_qq_runtime(work / "rt", mp)
    try:
        ev = _make_qq_event(
            comp.context, OWNER_DM, message_id="ts_cur", sender_id=OWNER_ID, text="cur"
        )
        scope = sources._scope(ev)
        rev_cur = await seed_real_source(
            db,
            sources,
            ev,
            "ts_cur",
            sender_id=OWNER_ID,
            text="cur",
            occurred_at=1797399999.0,
        )
        ev.set_extra(
            "_companion_prepared",
            PreparedCompanionInput(
                domain=comp.domain(ev),
                current_id="ts_cur",
                sources=(
                    PreparedSource(
                        message_id="ts_cur",
                        revision=rev_cur,
                        sender_id=OWNER_ID,
                        mentions=(),
                        text="cur",
                        occurred_at=1797399999.0,
                    ),
                ),
            ),
        )

        ds = gpd.build_valid_scale_payload(
            scope=scope, persona_id=PERSONA, owner_id=OWNER_ID, self_id=SELF_ID
        )
        dbf = Path(str(db.engine.url.database))
        seed_meta = gpd.seed_valid_sources_and_dag(dbf, ds, diamond_layers=11)

        # MANDATORY ASSERTION 1: Verify ALL 890 native sources decode via real SourceManager._decode_native_source!
        decoded_ok = sum(
            1
            for _, rev, raw in ds["native_pool"]
            if sources._decode_native_source(raw, rev) is not None
        )
        assert decoded_ok == 890, f"HARD_FAIL: native decoded {decoded_ok}/890 != 890!"

        # MANDATORY ASSERTION 2: Verify ALL 266 external sources authorize via real SourceManager!
        def allow(event, result, grant):
            return result.get("state") == "available"

        sources.external_source_policies["desk_synth"] = allow
        sources.external_source_policies["diary_synth"] = allow
        refs_all = [
            SourceReference(
                scope=scope,
                persona_id=PERSONA,
                namespace=x["namespace"],
                source_id=x["source_id"],
                revision=x["revision"],
            )
            for x in ds["ext_pool"]
        ]
        refs_all.extend(SourceReference.model_validate(x) for x in seed_meta["refs"])
        assert len(set(refs_all)) == 289
        async with db.get_db() as s, s.begin():
            sources.share_source_validation_rows(s)
            ok = await sources.external_revision_access_in_session(s, ev, refs_all)
            assert {r for r, allowed in ok.items() if allowed} == set(refs_all)
        ds["messages"][680]["_source_binding"]["external_refs"].append(
            seed_meta["diamond_root"]
        )
        gpd.validate_tool_pairing(ds["messages"])
        messages = bind_checkpoint_messages(ds["messages"])
        conv = await db.create_conversation(
            user_id=OWNER_DM, platform_id="default", content=ds["messages"]
        )
        ev.set_extra("_companion_conversation_id", conv.conversation_id)
        history = HistorySources(comp)
        # Expected window starts at user message 525. Independently enumerated
        # from roles, grant ranges and complete call pairs, not another client.
        for mode, n, expected in [
            (
                "valid_history",
                158,
                "7ff0b48fc10c5ed63aa6d48e1ac10b73a2ed7ef7b37ce3ee10271264852a5fe5",
            ),
            (
                "partial_revocation",
                60,
                "09d5665cf5a9e1a49ba7599fe7c39096f6fb01effc7246de209c4d9c1f4663cd",
            ),
            ("all_denied", 0, hashlib.sha256(b"[]").hexdigest()),
        ]:
            gpd.apply_revocation_state(dbf, ds, mode=mode)
            for i in range(2 if n else 1):
                times = []
                for final in (False, True):
                    t = time.perf_counter()
                    view = await history.provider_view(
                        ev, messages, record_exposure=final, max_messages=160
                    )
                    times.append(round((time.perf_counter() - t) * 1000, 2))
                    assert _proj_digest(view) == (expected, n)
                    if n == 158:
                        assert "msg_0680" in str(view[-3])
                print("IRIS_AB", mode, i, n, times, flush=True)
            if mode == "valid_history":
                # A provider is free to mutate its copy. This must not mutate
                # the canonical history; use an independent input on resubmit.
                import copy

                fresh = [m.model_copy(deep=True) for m in messages]
                view[-1].content = "downstream mutation"
                result = await history.provider_view(ev, fresh, max_messages=160)
                assert _proj_digest(result) == (expected, n)
                messages = fresh
                changed = copy.deepcopy(ds["messages"][680])
                changed["_source_binding"].pop("base", None)
                changed["_source_binding"]["external_refs"][-1]["revision"] = "stale"
                rebound = list(messages)
                rebound[680] = bind_checkpoint_messages([changed])[0]
                result = await history.provider_view(ev, rebound, max_messages=160)
                assert _proj_digest(result) == (
                    "924ec65d5762f2b135bc2633ed7ad654d2778449ec5b49948aa75d52d8f0d702",
                    157,
                )
                restored = await history.provider_view(ev, messages, max_messages=160)
                assert _proj_digest(restored) == (expected, 158)
                from sqlalchemy import update

                from astrbot.core.db.po import ExternalSourceHead

                async with db.get_db() as s, s.begin():
                    await s.execute(
                        update(ExternalSourceHead)
                        .where(ExternalSourceHead.source_id == "dag_L00_B0")
                        .values(allowed=False)
                    )
                result = await history.provider_view(ev, messages, max_messages=160)
                assert _proj_digest(result) == (
                    "924ec65d5762f2b135bc2633ed7ad654d2778449ec5b49948aa75d52d8f0d702",
                    157,
                )
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_delivery_rechecked_for_repeated_read(tmp_path, monkeypatch):
    """A live desk withdrawal must reach derived history even within a shared read."""

    class Desk:
        visible = True

        async def delivery_still_visible(self, session, event, refs):
            return self.visible

    db, sources, comp, soul, hooks, refs = await build_real_qq_runtime(
        tmp_path, monkeypatch
    )
    try:
        ev = _make_qq_event(
            comp.context, OWNER_DM, message_id="801", sender_id=OWNER_ID, text="hi"
        )
        scope = sources._scope(ev)
        desk = Desk()
        sources.external_source_policies["desk_synth"] = desk
        sources.external_source_policies["diary_synth"] = lambda e, s, g: True
        sent = sources.freeze_delivery(
            scope,
            "803",
            [{"type": "text", "data": {"text": "desk reply"}}],
            persona_id=PERSONA,
            withdrawal_refs=[
                {"namespace": "desk_synth", "source_id": "card", "revision": "abc"}
            ],
        )
        await sources.record(sent)
        receipt = await sources.observe_external_source(
            ev,
            "diary_synth",
            "reply",
            {"topic": "album"},
            grant_source=("803", sent.revision),
        )
        ref = SourceReference(
            scope=scope,
            persona_id=PERSONA,
            namespace="diary_synth",
            source_id="reply",
            revision=receipt["revision"],
        )
        async with db.get_db() as s, s.begin():
            sources.share_source_validation_rows(s)
            read = sources.external_revision_access_in_session
            assert (await read(s, ev, [ref])).get(ref)
            desk.visible = False
            assert not (await read(s, ev, [ref])).get(ref)
            desk.visible = True
            assert (await read(s, ev, [ref])).get(ref)
    finally:
        await hooks.close()
        await refs.close()
        await soul.close()
        await db.close()
