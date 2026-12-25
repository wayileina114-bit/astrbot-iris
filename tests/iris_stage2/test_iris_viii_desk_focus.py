import pytest

from tests.iris_stage2.test_continuity_desk import channels as channels


@pytest.mark.asyncio
async def test_specific_note_does_not_drag_unrelated_notes_into_qq(channels):
    c = channels
    first = await c.drop("蓝宝石手稿V1初版_TARGET_V1")
    await c.drop("晚饭煮番茄鸡蛋面_UNREL_1")
    await c.drop("周末去超市买猫砂_UNREL_2")
    _, view = await c.ask(
        "direct-v1", text="你在书桌上有没有看到蓝宝石手稿V1初版？回条怎么说？"
    )
    assert first in str(view) and "TARGET_V1" in str(view)
    assert "UNREL_" not in str(view)
    _, both = await c.ask("both", text="书桌上那两张番茄鸡蛋面和猫砂的便签呢？")
    assert "UNREL_1" in str(both) and "UNREL_2" in str(both)
