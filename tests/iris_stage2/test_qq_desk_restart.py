"""Resume actual QQ and desk turns across fresh Python hosts, without seeding memories."""

import asyncio
import json
import os
import subprocess
import sys
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from tests.iris_stage2.test_detail_contract import call_real_page
from tests.iris_stage2.test_qq_scheduler import scheduled_dialogue

ORIGINAL = "桂花画册最早我选甲，银杏叶这版。"
REPLY = "我想搭配乙，深蓝的窗框。"
NOTE = "扉页换成乙，先用雾蓝的压纹纸。"
DERIVED = "好，我把压纹纸的事记在窗边了。"
INDEPENDENT = "我在印刷店重新看了两张，亲自定了乙，印章用朱红。"
FOLLOW = "我后来独立定下了什么？"


async def _turn(runtime, scheduler, provider, mid, text, answer="", images=()):
    provider.response = {
        "choice": "continue" if answer else "silent",
        "delivery": "text",
        "reply": answer,
        "private": {},
    }
    count = len(runtime.generations)
    turn = await runtime.incoming_event(mid, text, images)
    await asyncio.wait_for(scheduler.execute(turn), 18)
    assert len(runtime.generations) == count + 1
    assert bool(turn.get_extra("_host_conversation_reply_accepted")) == bool(answer)
    return turn, str(runtime.generations[-1])


async def _start_album(root, patch, independent):
    async with scheduled_dialogue(root, patch, stream=False) as (
        runtime,
        scheduler,
        provider,
        _times,
    ):
        images = []
        for name in ("gold", "blue"):
            path = root / (name + ".png")
            Image.new("RGB", (9, 8), name).save(path)
            images.append(
                {"type": "image", "data": {"file": str(path), "url": path.as_uri()}}
            )
        provider.provider_config["modalities"] = ["text", "image"]
        first, request = await _turn(
            runtime, scheduler, provider, 7821, ORIGINAL, REPLY, images
        )
        assert request.count("data:image/") >= 2
        (sent,) = first.get_extra("_host_reply_text_ids")
        page = runtime.page
        code, choices = await call_real_page(page.page_desk_qq_references)
        assert code == 200 and len(choices["messages"]) == 2
        selected = {row["source_id"]: row for row in choices["messages"]}
        assert selected[sent]["text"] == REPLY
        origin = selected["7821"]
        assert origin["parts"][1]["kind"] == "image"
        refs = [
            {
                "namespace": "qq",
                **{
                    key: selected[mid][key] for key in ("source_id", "revision", "role")
                },
            }
            for mid in ("7821", sent)
        ]
        refs[0]["part_index"] = origin["parts"][1]["position"]
        code, created = await call_real_page(
            page.page_desk_drop,
            body={
                "kind": "note",
                "text": NOTE,
                "source_refs": refs,
                "qq_session": choices["qq_session"],
            },
        )
        assert code == 201
        note_id = created["item"]["id"]
        failed = AsyncMock(side_effect=TimeoutError("Synthetic desk model unavailable"))
        with patch.context() as local:
            local.setattr(provider, "text_chat", failed)
            code, unavailable = await call_real_page(
                page.page_desk_cat_reply, body={"note_id": note_id}
            )
            assert code == 503 and unavailable["note_saved"] and failed.await_count == 1
        assert len(runtime.bot.sends) == 1
        derived, before = await _turn(
            runtime, scheduler, provider, 7822, "后来我在桌上换成了哪张？", DERIVED
        )
        assert all(value in before for value in (ORIGINAL, REPLY, NOTE))
        (derived_id,) = derived.get_extra("_host_reply_text_ids")
        if independent:
            # The owner's explicit new decision was made while the note was visible.
            # It must survive independently. Silence must not invent an assistant line.
            third, seen = await _turn(runtime, scheduler, provider, 7823, INDEPENDENT)
            assert INDEPENDENT in seen
            assert NOTE in str((await call_real_page(page.page_desk_state))[1])
            assert (await runtime.sources.read(third, "7823"))["text"] == INDEPENDENT
        assert len(runtime.bot.sends) == 2
        return {
            "cid": runtime.cid,
            "note_id": note_id,
            "derived_id": derived_id,
            "independent": independent,
        }


async def _check_after_withdrawal(host, scheduler, provider, part, mid):
    turn, seen = await _turn(host, scheduler, provider, mid, FOLLOW)
    assert ORIGINAL in seen and REPLY in seen
    assert "压纹纸" not in seen and NOTE not in seen and DERIVED not in seen
    assert (INDEPENDENT in seen) == part["independent"]
    assert (await host.sources.read(turn, part["derived_id"]))["state"] != "available"
    assert len(host.bot.sends) == 2
    page = host.page
    code, desk = await call_real_page(page.page_desk_state)
    assert code == 200 and "压纹纸" not in str(desk)
    code, choices = await call_real_page(page.page_desk_qq_references)
    assert code == 200 and ORIGINAL in str(choices) and REPLY in str(choices)
    assert "压纹纸" not in str(choices)
    assert (INDEPENDENT in str(choices)) == part["independent"]


async def _new_process(root):
    part = json.loads((root / "wire-ids.json").read_text(encoding="utf-8"))
    with pytest.MonkeyPatch.context() as patch:
        async with scheduled_dialogue(root, patch, stream=False, resume=True) as (
            host,
            scheduler,
            provider,
            _times,
        ):
            assert host.cid == part["cid"]
            provider.provider_config["modalities"] = ["text", "image"]
            _turn_event, seen = await _turn(
                host, scheduler, provider, 7824, "我把画册的便签放哪儿了？"
            )
            missing = [
                key
                for key, value in zip(
                    ("original", "reply", "note", "derived"),
                    (ORIGINAL, REPLY, NOTE, DERIVED),
                    strict=True,
                )
                if value not in seen
            ]
            assert not missing, (
                missing,
                NOTE in str((await call_real_page(host.page.page_desk_state))[1]),
                "desk_notes" in seen,
            )
            assert (INDEPENDENT in seen) == part["independent"]
            page = host.page
            code, _result = await call_real_page(
                page.page_desk_item_action,
                body={"action": "dismiss", "id": part["note_id"]},
            )
            assert code == 200
            await _check_after_withdrawal(host, scheduler, provider, part, 7825)
    print("IRIS_RESUMED", os.getpid(), part["independent"])


@pytest.mark.asyncio
@pytest.mark.parametrize("independent", [False, True])
async def test_resume_pipeline_again_after_other_host_dismisses_the_note(
    tmp_path, monkeypatch, independent
):
    with monkeypatch.context() as patch:
        part = await _start_album(tmp_path, patch, independent)
    (tmp_path / "wire-ids.json").write_text(json.dumps(part), encoding="utf-8")
    code = (
        "from tests.iris_stage2.test_qq_desk_restart import _new_process; "
        "import asyncio, sys, pathlib; "
        "asyncio.run(_new_process(pathlib.Path(sys.argv[1])))"
    )
    proc = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-B", "-X", "utf8", "-c", code, str(tmp_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=100,
        check=False,
    )
    assert proc.returncode == 0, (proc.stdout[-600:], proc.stderr[-1800:])
    marker = next(
        line for line in proc.stdout.splitlines() if line.startswith("IRIS_RESUMED ")
    )
    assert int(marker.split()[1]) != os.getpid()
    print(marker)
    with monkeypatch.context() as patch:
        async with scheduled_dialogue(tmp_path, patch, stream=False, resume=True) as (
            host,
            scheduler,
            provider,
            _times,
        ):
            assert host.cid == part["cid"]
            provider.provider_config["modalities"] = ["text", "image"]
            await _check_after_withdrawal(host, scheduler, provider, part, 7826)
