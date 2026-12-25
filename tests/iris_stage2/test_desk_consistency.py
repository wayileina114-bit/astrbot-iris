"""Regression checks for the shared desk's production readers, receipts and writers."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
import pytest_asyncio

from data.plugins.astrbot_plugin_cat_companion import desk_mri_api as desk
from tests.iris_stage2.test_detail_contract import (
    PERSONA,
    call_real_page,
    make_real_page_api,
)


@pytest_asyncio.fixture
async def runtime(tmp_path, monkeypatch):
    page, soul = make_real_page_api(tmp_path, monkeypatch)
    prompts = []

    async def generate(**kwargs):
        prompts.append(kwargs["prompt"])
        return f"UNIQUE-REPLY-{len(prompts)}"

    page.plugin.context.get_using_provider = lambda: SimpleNamespace(text_chat=generate)
    try:
        yield page, soul, prompts
    finally:
        await soul.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query_type", ["unbound", "unknown", "same-group", "empty", "other-user"]
)
async def test_strict_selectors_and_scoped_counts(runtime, query_type):
    page, _, _ = runtime
    ids = []
    for key in ("", "two", "two"):
        status, saved = await call_real_page(
            page.page_desk_drop,
            body={"kind": "note", "text": f"ITEM-{len(ids)}", "experience_key": key},
        )
        assert status == 201
        ids.append(saved["item"]["id"])
    query = {
        "unbound": {"item_id": ids[0], "experience_key": "two"},
        "unknown": {"item_id": "unknown", "experience_key": "two"},
        "same-group": {"item_id": ids[1], "experience_key": "two"},
        "empty": {"experience_key": "never-there"},
    }
    if query_type == "other-user":
        status, state = await call_real_page(page.page_desk_state, username="other")
        assert status == 200
        assert "ITEM-" not in json.dumps(state)
        assert state["unread_inbox"] == 0
        return
    status, detail = await call_real_page(
        page.page_experience_detail, query=query[query_type]
    )
    if query_type != "same-group":
        assert "ITEM-2" not in json.dumps(detail)
    if query_type in {"unbound", "unknown"}:
        assert status == 400
        assert detail["error"] == "conflicting_identifiers"
    elif query_type == "same-group":
        assert [v["id"] for v in detail["versions"]] == ids[1:]
        assert "ITEM-0" not in json.dumps(detail)
        _, single = await call_real_page(
            page.page_experience_detail, query={"item_id": ids[1]}
        )
        assert [v["id"] for v in single["versions"]] == [ids[1]]
        assert detail["timeline"]["current_state"]["unread_inbox"] == 1
    else:
        assert detail["match_state"] == "not_found"
        assert detail["timeline"]["current_state"]["unread_inbox"] == 0
        assert detail["timeline"]["current_state"]["delivery_state"] != "unread"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "consumer",
    [
        "list",
        "cached",
        "cold",
        "generate",
        "restore",
        "mirror",
        "action",
        "drop",
        "long",
    ],
)
async def test_dismissed_parent_invalidates_every_projection(runtime, consumer):
    page, soul, prompts = runtime
    drop = {"kind": "note", "text": "DISMISSED-NOTE", "client_receipt_id": "drop-one"}
    _, first = await call_real_page(page.page_desk_drop, body=drop)
    parent = first["item"]["id"]
    request = {"request_id": "repeat-1", "note_id": parent}
    status, reply = await call_real_page(page.page_desk_cat_reply, body=request)
    assert status == 201 and "DISMISSED-NOTE" in prompts[0]
    child = reply["item"]["id"]
    _, second = await call_real_page(
        page.page_desk_drop, body={"kind": "note", "text": "LEGITIMATE-SIBLING"}
    )
    other = second["item"]["id"]
    st, listing = await call_real_page(page.page_desk_state)
    assert st == 200 and "UNIQUE-REPLY-1" in json.dumps(listing)
    st, replay = await call_real_page(page.page_desk_cat_reply, body=request)
    assert st == 200 and replay["item"]["id"] == child
    assert len(prompts) == 1

    status, _ = await call_real_page(
        page.page_desk_item_action, body={"id": parent, "action": "dismiss"}
    )
    assert status == 200
    if consumer in ("cold", "restore", "long"):
        cache = page._hub_paths()[2]
        if consumer == "long":
            # Model tombstone rotation while the pinned derived object is retained.
            state = cache.load_readonly()
            state["revoked_ids"] = [{"id": f"other-{i}"} for i in range(500)]
            cache.save(state)
        page._desk_hub_state = desk._HubState(cache.directory)
    st, detail = await call_real_page(
        page.page_experience_detail, query={"item_id": child}
    )
    assert st == 403 and "UNIQUE-REPLY-1" not in json.dumps(detail)
    if consumer in ("list", "restore", "long"):
        st, response = await call_real_page(page.page_desk_state)
        assert st == 200 and "LEGITIMATE-SIBLING" in json.dumps(response)
        assert response["inbox_summary"]["owner_notes"] == 1
    elif consumer in ("cached", "cold"):
        st, response = await call_real_page(page.page_desk_cat_reply, body=request)
        assert st in {403, 409} and len(prompts) == 1
    elif consumer == "drop":
        st, response = await call_real_page(page.page_desk_drop, body=drop)
        assert st in {403, 409}
    elif consumer == "action":
        st, response = await call_real_page(
            page.page_desk_item_action, body={"id": child, "action": "pin"}
        )
        assert st in {403, 404, 409}
    elif consumer == "mirror":
        response = await soul.store.list_desk_inbox(PERSONA)
        assert other in {row["item_id"] for row in response}
    else:
        st, generated = await call_real_page(
            page.page_desk_cat_reply, body={"note_id": other, "request_id": "two"}
        )
        assert st == 201 and "UNIQUE-REPLY-2" in json.dumps(generated)
        assert len(prompts) == 2 and "LEGITIMATE-SIBLING" in prompts[1]
        response = prompts[1]
    assert "UNIQUE-REPLY-1" not in json.dumps(response)
    assert "DISMISSED-NOTE" not in json.dumps(response)


@pytest.mark.asyncio
async def test_late_reply_cannot_use_withdrawn_context(runtime):
    page, _, _ = runtime
    _, first = await call_real_page(
        page.page_desk_drop, body={"kind": "note", "text": "OTHER-CONTEXT"}
    )
    _, second = await call_real_page(
        page.page_desk_drop, body={"kind": "note", "text": "CURRENT-TARGET"}
    )
    started, finish = asyncio.Event(), asyncio.Event()

    async def provider(**kwargs):
        assert "OTHER-CONTEXT" in kwargs["prompt"]
        started.set()
        await finish.wait()
        return "MUST-NOT-SAVE"

    page.plugin.context.get_using_provider = lambda: SimpleNamespace(text_chat=provider)
    task = asyncio.create_task(
        call_real_page(page.page_desk_cat_reply, body={"note_id": second["item"]["id"]})
    )
    try:
        await asyncio.wait_for(started.wait(), 5)
        st, _ = await call_real_page(
            page.page_desk_item_action,
            body={"id": first["item"]["id"], "action": "dismiss"},
        )
        assert st == 200
    finally:
        finish.set()
    st, result = await task
    assert st == 409 and "MUST-NOT-SAVE" not in json.dumps(result)
    _, state = await call_real_page(page.page_desk_state)
    assert "MUST-NOT-SAVE" not in json.dumps(state)
    assert "CURRENT-TARGET" in json.dumps(state)


@pytest.mark.asyncio
async def test_same_request_replay_cold_and_wrong_scope(runtime):
    page, _, prompts = runtime
    _, first = await call_real_page(
        page.page_desk_drop, body={"kind": "note", "text": "ORIGINAL-NOTE"}
    )
    _, second = await call_real_page(
        page.page_desk_drop, body={"kind": "note", "text": "SIBLING-NOTE"}
    )
    req = {"request_id": "replay", "note_id": first["item"]["id"]}
    st, result = await call_real_page(page.page_desk_cat_reply, body=req)
    assert st == 201
    reply_id = result["item"]["id"]
    cache = page._hub_paths()[2]
    page._desk_hub_state = desk._HubState(cache.directory)
    st, replayed = await call_real_page(page.page_desk_cat_reply, body=req)
    assert st == 200 and replayed["item"]["id"] == reply_id
    assert len(prompts) == 1
    st, refused = await call_real_page(
        page.page_desk_cat_reply, body={**req, "note_id": second["item"]["id"]}
    )
    assert st == 409 and "UNIQUE-REPLY-1" not in str(refused)
    st, refused = await call_real_page(
        page.page_desk_cat_reply, body=req, username="other"
    )
    assert st == 409 and "UNIQUE-REPLY-1" not in str(refused)
    assert len(prompts) == 1
    # Even when the primary target survives, an input to the reply was withdrawn.
    st, _ = await call_real_page(
        page.page_desk_item_action,
        body={"id": second["item"]["id"], "action": "dismiss"},
    )
    assert st == 200
    st, state = await call_real_page(page.page_desk_state)
    assert "ORIGINAL-NOTE" in str(state) and "UNIQUE-REPLY-1" not in str(state)
    st, refused = await call_real_page(page.page_desk_cat_reply, body=req)
    assert st == 409 and "UNIQUE-REPLY-1" not in str(refused)
    assert len(prompts) == 1


@pytest.mark.asyncio
async def test_desk_rotated_replies_do_not_revoke_live_followups(runtime):
    page, _, prompts = runtime
    _, original = await call_real_page(
        page.page_desk_drop, body={"kind": "note", "text": "UNCHANGED-NOTE"}
    )
    for idx in range(desk.CAT_REPLY_DESK_LIMIT + 2):
        st, result = await call_real_page(
            page.page_desk_cat_reply,
            body={"note_id": original["item"]["id"], "request_id": f"new-{idx}"},
        )
        assert st == 201
        assert result["item"]["payload"]["text"] == f"UNIQUE-REPLY-{idx + 1}"
    st, state = await call_real_page(page.page_desk_state)
    replies = [i for i in state["items"] if i["kind"] == "cat_reply"]
    assert len(replies) == desk.CAT_REPLY_DESK_LIMIT
    assert len(prompts) == desk.CAT_REPLY_DESK_LIMIT + 2


@pytest.mark.asyncio
async def test_desk_delivery_revoked_before_generation(runtime, monkeypatch):
    page, _, prompts = runtime
    _, first = await call_real_page(
        page.page_desk_drop, body={"kind": "note", "text": "LATE-ORIGINAL"}
    )
    entered, released = asyncio.Event(), asyncio.Event()
    orig = page._desk_text_provider

    async def gated(ctx):
        entered.set()
        await released.wait()
        return await orig(ctx)

    monkeypatch.setattr(page, "_desk_text_provider", gated)
    task = asyncio.create_task(
        call_real_page(page.page_desk_cat_reply, body={"note_id": first["item"]["id"]})
    )
    try:
        await asyncio.wait_for(entered.wait(), 5)
        status, _ = await call_real_page(
            page.page_desk_item_action,
            body={"id": first["item"]["id"], "action": "dismiss"},
        )
        assert status == 200
    finally:
        released.set()
    st, response = await task
    assert st == 409 and "LATE-ORIGINAL" not in str(response)
    assert not prompts


@pytest.mark.asyncio
async def test_revocation_survives_context_rotation(runtime, monkeypatch):
    page, _, _ = runtime
    monkeypatch.setitem(desk._UNPINNED_KIND_CAPS, "cat_reply", 2)
    _, first = await call_real_page(
        page.page_desk_drop,
        body={"kind": "link", "url": "https://example.com/a", "title": "ROOT-SOURCE"},
    )
    _, second = await call_real_page(
        page.page_desk_drop,
        body={
            "kind": "link",
            "url": "https://example.com/b",
            "title": "UNRELATED-TARGET",
        },
    )
    st, reply = await call_real_page(
        page.page_desk_cat_reply, body={"note_id": first["item"]["id"]}
    )
    assert st == 201
    # Keep the original visible to the first reply only. Other replies receive
    # text via the reply chain and their intermediate cards later rotate out.
    for i in range(4):
        await call_real_page(
            page.page_desk_drop,
            body={
                "kind": "link",
                "url": f"https://example.com/other-{i}",
                "title": f"OTHER-{i}",
            },
        )
    for i in range(4):
        st, latest = await call_real_page(
            page.page_desk_cat_reply,
            body={"note_id": second["item"]["id"], "request_id": f"again-{i}"},
        )
        assert st == 201
    reply_id = latest["item"]["id"]
    st, state = await call_real_page(page.page_desk_state)
    assert reply_id in {item["id"] for item in state["items"]}
    assert reply["item"]["id"] not in {item["id"] for item in state["items"]}
    st, _ = await call_real_page(
        page.page_desk_item_action,
        body={"id": first["item"]["id"], "action": "dismiss"},
    )
    assert st == 200
    st, state = await call_real_page(page.page_desk_state)
    assert "UNRELATED-TARGET" in str(state)
    assert reply_id not in {item["id"] for item in state["items"]}
    st, _ = await call_real_page(
        page.page_experience_detail, query={"item_id": reply_id}
    )
    assert st == 403


@pytest.mark.asyncio
async def test_requested_id_must_never_fall_back_to_unrelated_latest(runtime):
    page, _, prompts = runtime
    _, older = await call_real_page(
        page.page_desk_drop, body={"kind": "note", "text": "OLDER"}
    )
    _, latest = await call_real_page(
        page.page_desk_drop, body={"kind": "note", "text": "LATEST"}
    )
    target = older["item"]["id"]
    st, reply = await call_real_page(page.page_desk_cat_reply, body={"id": target})
    assert st == 201
    assert reply["item"]["payload"]["reply_to"] == target
    st, _ = await call_real_page(
        page.page_desk_cat_reply, body={"id": target, "note_id": latest["item"]["id"]}
    )
    assert st == 400
    st, _ = await call_real_page(
        page.page_desk_item_action, body={"action": "dismiss", "id": target}
    )
    assert st == 200
    st, _ = await call_real_page(page.page_desk_cat_reply, body={"id": target})
    assert st == 409 and len(prompts) == 1


@pytest.mark.asyncio
async def test_media_requires_visible_card_even_when_file_still_exists(runtime):
    import base64
    import hashlib

    page, _, _ = runtime
    raw = b"\x89PNG\r\n\x1a\n" + b"\0" * 16
    encoded = base64.b64encode(raw).decode("ascii")
    st, result = await call_real_page(
        page.page_desk_drop, body={"kind": "photo", "data_base64": encoded}
    )
    assert st == 201
    digest = hashlib.sha256(raw).hexdigest()
    query = {"format": "json", "sha256": digest}
    st, data = await call_real_page(page.page_desk_media, query=query)
    assert st == 200 and encoded in data["image"]
    st, data = await call_real_page(page.page_desk_media, query=query, username="other")
    assert st == 404 and encoded not in str(data)
    st, _ = await call_real_page(
        page.page_desk_item_action,
        body={"action": "dismiss", "id": result["item"]["id"]},
    )
    assert st == 200
    # Simulate delayed media cleanup or a stale restored blob.
    media = page._hub_paths()[2].directory / "desk_media" / f"{digest}.png"
    media.write_bytes(raw)
    st, data = await call_real_page(page.page_desk_media, query=query)
    assert st == 404 and encoded not in str(data)
