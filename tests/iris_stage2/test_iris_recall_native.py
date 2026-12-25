"""Differential tests for optional native retrieval and temporal attribution."""

import math
import os
import random
from types import SimpleNamespace

import pytest

from astrbot.core.companion import semantic, turn_timeline


def test_iris_shared_norm():
    score = semantic._shared_norm_score
    if score is None:
        assert os.environ.get("IRIS_REQUIRE_RECALL") != "1"
        pytest.skip("optional extension not built")
    r = random.Random(367)
    for n in [1, 3, 64, 127, 768, 1024, 4096]:
        for _ in range(30):
            q = tuple(r.uniform(-3, 3) for _ in range(n))
            v = tuple(r.uniform(-5, 5) for _ in range(n))
            norm = math.sqrt(sum(x * x for x in q))
            assert (
                score(q, v, norm)
                == semantic._cosine(q, v, norm)
                == sum(a * b for a, b in zip(q, v, strict=True))
                / (norm * math.sqrt(sum(b * b for b in v)))
            )
    assert score((1.0,), (float("nan"),), 1.0) is None
    assert score((1.0,), (1e308,), 1.0) is None
    assert score((1.0,), (), 1.0) is None
    assert score((1.0,), (0.0,), 1.0) is None
    assert score((1.0,), (True,), 1.0) is NotImplemented
    assert score((1.0,), [1.0], 1.0) is NotImplemented


def test_iris_ambiguity_and_order(monkeypatch):
    matches = turn_timeline._native_matches
    if matches is None:
        assert os.environ.get("IRIS_REQUIRE_RECALL") != "1"
        pytest.skip("optional extension not built")
    r = random.Random(329)
    prep = SimpleNamespace(domain="owner", current_id="now")
    view = ["owner", "now", [], True]
    event = SimpleNamespace(get_extra=lambda _: view)
    for count in [1, 2, 8, 60, 160, 257]:
        for i in range(12):
            words = [
                "".join(r.choices("昨日的花开了月亮猫猫好呀_abc１é👀𠀀²，\n", k=45))
                for _ in range(count)
            ]
            words[0] = "甜点咖啡" + " " * 595 + "越界文字"
            if count > 1:
                words[1] = "甜点咖啡"
            view[2] = [
                (j, (str(j if i or j > 1 else 0), "r"), body, j)
                for j, body in enumerate(words)
            ]
            narration = " ".join(words[:18]) + "。" * 1200 + "越界文字"
            with monkeypatch.context() as m:
                m.setattr(turn_timeline, "_native_matches", None)
                expected = turn_timeline.recalled(event, prep, narration)
            assert turn_timeline.recalled(event, prep, narration) == expected
    assert matches("甜点咖啡", ("甜点咖啡", "甜点咖啡")) == ()
    assert matches("昨日的花", ("昨日的花开了", "昨天")) == (0,)
