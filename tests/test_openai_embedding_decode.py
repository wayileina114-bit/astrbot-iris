"""Offline differential checks against the installed SDK's implicit decoder."""

import base64
import builtins
import json
import math
import random
import struct
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from openai import AsyncOpenAI, InternalServerError

from astrbot.core.companion import semantic
from astrbot.core.provider.sources.openai_embedding_source import (
    OpenAIEmbeddingProvider,
)


@asynccontextmanager
async def _offline(values, *, mode="never", status=200):
    requests = []

    async def respond(request):
        requests.append((request.method, request.url.path, request.content))
        if status != 200:
            return httpx.Response(status, json={"error": {"message": "offline"}})
        return httpx.Response(
            200,
            json={
                "object": "list",
                "model": "test-model",
                "data": [
                    {"index": i, "object": "embedding", "embedding": value}
                    for i, value in enumerate(values)
                ],
                "usage": {"prompt_tokens": 1, "total_tokens": 1},
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), trust_env=False
    ) as client:
        provider = OpenAIEmbeddingProvider.__new__(OpenAIEmbeddingProvider)
        provider.client = AsyncOpenAI(
            api_key="test-key",
            base_url="https://offline.invalid/v1",
            http_client=client,
            max_retries=0,
        )
        provider.provider_config = {
            "embedding_dimensions": 4096,
            "embedding_dimensions_mode": mode,
        }
        provider.model = "text-embedding-3-small"
        yield provider, requests


def _binary(values):
    return base64.b64encode(struct.pack(f"={len(values)}f", *values)).decode()


def _bits(values):
    return struct.pack(f"={len(values)}d", *values)


async def _reference(provider, text):
    response = await provider.client.embeddings.create(
        model=provider.model, input=text, **provider._embedding_kwargs()
    )
    return [item.embedding for item in response.data]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["always", "never", "auto"])
@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("binary", [False, True])
async def test_identical_wire_and_coordinate_bits(monkeypatch, mode, batch, binary):
    rng = random.Random(4385)
    values = [0.0, -0.0, 2**-149, -(2**-149), 2**-126, (2 - 2**-23) * 2**127]
    values += [rng.uniform(-0.75, 0.75) for _ in range(4096 - len(values))]
    raw = _binary(values)
    # JSON servers may return more precision than binary32.
    expected = (
        list(struct.unpack("=4096f", base64.b64decode(raw))) if binary else values
    )
    text = "hello\n\u590d\u67e5"
    inputs = [text, "second"] if batch else text
    reply = [raw if binary else values]
    if batch:
        reply.append(_binary(values[::-1]) if binary else values[::-1])
    async with _offline(reply, mode=mode) as (provider, requests):
        original_import = builtins.__import__
        imports = []

        def observe(name, *args, **kwargs):
            if name.partition(".")[0] == "numpy":
                imports.append(name)
            return original_import(name, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(builtins, "__import__", observe)
            actual = (
                await provider.get_embeddings(inputs)
                if batch
                else [await provider.get_embedding(inputs)]
            )
        assert not imports
        assert len(requests) == 1
        reference = await _reference(provider, inputs)
        assert len(requests) == 2 and requests[0] == requests[1]
        method, path, body = requests[0]
        assert (method, path) == ("POST", "/v1/embeddings")
        assert json.loads(body) == {
            "input": inputs,
            "model": provider.model,
            "encoding_format": "base64",
            **({"dimensions": 4096} if mode != "never" else {}),
        }
        assert list(map(_bits, actual)) == list(map(_bits, reference))
        assert _bits(actual[0]) == _bits(expected)
        if batch:
            assert _bits(actual[1]) == _bits(expected[::-1])


@pytest.mark.asyncio
async def test_mixed_response_keeps_full_precision_and_response_order():
    expected = [[0.1, 0.9], [-0.0, 1.5], [math.nextafter(0.34, 1), 1.0]]
    reply = [expected[0], _binary(expected[1]), expected[2]]
    async with _offline(reply) as (provider, requests):
        actual = await provider.get_embeddings(["a", "b", "c"])
        assert list(map(_bits, actual)) == list(map(_bits, expected))
        assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [[], ["AA=="], ["a"], [[1.0], "AAA="]])
async def test_bad_or_partial_data_is_never_retried(reply):
    async with _offline(reply) as (provider, requests):
        with pytest.raises(ValueError):
            await provider.get_embeddings(["a", "b"])
        assert len(requests) == 1
        with pytest.raises(ValueError):
            await _reference(provider, ["a", "b"])
        assert len(requests) == 2


@pytest.mark.asyncio
async def test_transport_errors_do_not_retry_with_another_format():
    async with _offline([], status=500) as (provider, requests):
        with pytest.raises(InternalServerError):
            await provider.get_embedding("a")
        assert len(requests) == 1


async def _rank(query, candidates, threshold):
    rows = [
        {
            "memory_id": f"m{i:02d}",
            "memory_revision": 1,
            "provider_id": "p",
            "configuration_hash": "cfg",
            "text_hash": str(i),
            "values": tuple(row),
        }
        for i, row in enumerate(candidates)
    ]

    class Reader:
        def __init__(self):
            self.indexer = self
            self.submitted = False

        async def available(self, event):
            # The highest scoring item is withdrawn while the query is in flight.
            return rows[1:] if self.submitted else rows

        async def query(self, event, text, **kwargs):
            self.submitted = True
            return SimpleNamespace(
                provider_id="p", configuration_hash="cfg", values=tuple(query)
            )

    _, scores = await semantic.memory_semantic_scores(
        object(),
        "test",
        Reader(),
        {
            "embedding_top_k": 32,
            "embedding_weight": 1,
            "embedding_score_threshold": threshold,
        },
    )
    return [(identity, struct.pack("=d", score)) for identity, score in scores.items()]


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["default", "cosine", "python"])
async def test_ranking_threshold_ties_top32_and_midflight_withdrawal(
    monkeypatch, backend
):
    if backend != "default":
        monkeypatch.setattr(semantic, "_shared_norm_score", None)
    if backend == "python":
        monkeypatch.setattr(semantic, "_native_cosine", None)
    query = [1.0, 0.0] + [0.0] * 4094
    scores = [1.0] + [0.8] * 29 + [0.340001, 0.339999] + [0.34] * 8
    candidates = [[s, math.sqrt(1 - s * s)] + [0.0] * 4094 for s in scores]
    encoded = [_binary(x) for x in [query, *candidates]]
    inputs = [str(i) for i in range(len(encoded))]
    async with _offline(encoded) as (provider, _):
        ref = await _reference(provider, inputs)
        actual = await provider.get_embeddings(inputs)
    cutoff = ref[33][0] / math.hypot(*ref[33][:2])
    for threshold in (
        0.34,
        math.nextafter(cutoff, 0),
        cutoff,
        math.nextafter(cutoff, 1),
    ):
        ranked = await _rank(actual[0], actual[1:], threshold)
        assert ranked == await _rank(ref[0], ref[1:], threshold)
        keys = [key[0] for key, _ in ranked]
        assert "m00" not in keys and "m31" not in keys and "m30" in keys
        assert keys[:29] == [f"m{i:02d}" for i in range(1, 30)]
        if threshold == math.nextafter(cutoff, 0):
            assert len(keys) == 32 and keys[-2:] == ["m32", "m33"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid",
    [[math.nan, 1.0], [math.inf, 1.0], [0.0, -0.0], [1.0], []],
    ids=["nan", "infinity", "zero", "dimension", "empty"],
)
async def test_decoded_values_still_pass_through_companion_validation(invalid):
    from unittest.mock import Mock

    from astrbot.core.companion.vector_reads import CompanionVectorReads

    record = Mock(return_value=True)
    context = SimpleNamespace(_db=SimpleNamespace(enqueue_provider_stat=record))
    reader = SimpleNamespace(context=context)
    event = SimpleNamespace(unified_msg_origin="synthetic")
    async with _offline([_binary(invalid)]) as (provider, requests):
        provider.provider_config.update(id="test", embedding_dimensions=2)
        provider.get_model = lambda: provider.model
        route = (provider, "fingerprint", 0)
        with pytest.raises(ValueError, match="embedding vector|Embedding vector"):
            await CompanionVectorReads._perform(
                reader, event, "embedding", route, "test", route_reader=lambda: route
            )
        assert len(requests) == 1
        record.assert_called_once()
        assert record.call_args.kwargs["status"] == "error"
