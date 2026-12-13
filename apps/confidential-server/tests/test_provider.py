from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import httpx
import pytest

from simpleunmark_confidential.config import (
    DEFAULT_DEEPINFRA_MODEL,
    DEFAULT_HUMANIZE_MODEL,
    Settings,
)
from simpleunmark_confidential.provider import (
    HUMANIZE_SYSTEM_PROMPT,
    REWRITE_SYSTEM_PROMPT,
    DeepInfraProvider,
    ProviderDelta,
    ProviderError,
    ProviderFailure,
    ProviderResult,
)


def _settings(**changes: object) -> Settings:
    settings = Settings(
        shared_secret="x" * 32,
        receipt_url="https://app.example/receipt",
        allowed_origins=("https://simpleunmark.com",),
        deepinfra_api_key="provider-secret",
    )
    return replace(settings, **changes)


def _stream(*chunks: dict[str, object]) -> bytes:
    lines = [f"data: {json.dumps(chunk)}" for chunk in chunks]
    lines.append("data: [DONE]")
    return ("\n\n".join(lines) + "\n\n").encode()


async def _events(provider: DeepInfraProvider) -> list[ProviderDelta | ProviderResult]:
    return [event async for event in provider.stream("Source text")]


@pytest.mark.parametrize("humanize", [True, False])
async def test_rewrite_choice_makes_one_request_and_records_served_model(humanize: bool) -> None:
    source = "Работя със Simple Unmark."
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = json.loads(request.content)
        assert body["model"] == (DEFAULT_HUMANIZE_MODEL if humanize else DEFAULT_DEEPINFRA_MODEL)
        if humanize:
            assert body["model"] == "zai-org/GLM-5.3-Flash"
        expected_prompt = HUMANIZE_SYSTEM_PROMPT if humanize else REWRITE_SYSTEM_PROMPT
        assert body["messages"] == [
            {"role": "system", "content": expected_prompt},
            {"role": "user", "content": source},
        ]
        assert (body["temperature"], body["top_p"]) == (0.65, 0.9)
        assert "seed" not in body
        assert body["reasoning_effort"] == "low"
        return httpx.Response(200, content=_stream(
            {"choices": [{"delta": {"reasoning_content": "Internal editorial check"}}]},
            {
                "model": "served-snapshot",
                "choices": [{"delta": {"content": "Готово."}, "finish_reason": "stop"}],
            },
        ))

    provider = DeepInfraProvider(_settings(), transport=httpx.MockTransport(handler))
    events = [event async for event in provider.stream(source, humanize=humanize)]
    assert calls == 1
    assert events[:-1] == [ProviderDelta("Готово.")]
    assert isinstance(events[-1], ProviderResult)
    assert events[-1].model == "served-snapshot"


@pytest.mark.asyncio
@pytest.mark.parametrize("humanize", [True, False])
@pytest.mark.parametrize(
    ("input_length", "expected_max_tokens"),
    [(692, 8_192), (9_176, 14_584), (40_000, 32_000)],
)
async def test_rewrite_request_sets_token_budget_for_input_size(
    input_length: int, expected_max_tokens: int, humanize: bool
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["max_tokens"] == expected_max_tokens
        return httpx.Response(
            200,
            content=_stream(
                {"choices": [{"delta": {"content": "Complete"}, "finish_reason": "stop"}]}
            ),
        )

    provider = DeepInfraProvider(_settings(), transport=httpx.MockTransport(handler))
    events = [event async for event in provider.stream("x" * input_length, humanize=humanize)]
    assert isinstance(events[-1], ProviderResult)
    assert events[-1].text == "Complete"
    assert events[-1].attempts == 1


@pytest.mark.asyncio
async def test_requires_an_explicit_stop_before_charging() -> None:
    for finish_reason in (None, "length", "content_filter"):
        transport = httpx.MockTransport(
            lambda _request, reason=finish_reason: httpx.Response(
                200,
                content=_stream(
                    {
                        "id": "request-1",
                        "choices": [
                            {
                                "delta": {"content": "Partial output"},
                                "finish_reason": reason,
                            }
                        ],
                    }
                ),
            )
        )
        events = await _events(DeepInfraProvider(_settings(), transport=transport))
        assert isinstance(events[-1], ProviderResult)
        assert events[-1].text is None
        assert events[-1].finish_reason == finish_reason


@pytest.mark.asyncio
async def test_does_not_reuse_a_previous_attempt_finish_reason() -> None:
    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                200,
                content=_stream({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
            )
        return httpx.Response(
            200,
            content=_stream({"choices": [{"delta": {"content": "Incomplete"}}]}),
        )

    events = await _events(
        DeepInfraProvider(_settings(), transport=httpx.MockTransport(handler))
    )
    assert attempts == 2
    assert isinstance(events[-1], ProviderResult)
    assert events[-1].text is None
    assert events[-1].finish_reason is None


@pytest.mark.asyncio
async def test_accepts_a_normal_stop_and_preserves_usage() -> None:
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(
            200,
            content=_stream(
                {"id": "request-1", "choices": [{"delta": {"content": "Complete"}}]},
                {
                    "choices": [{"delta": {}, "finish_reason": "stop"}],
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 2,
                        "total_tokens": 12,
                        "estimated_cost": 0.000005,
                    },
                },
            ),
        )
    )
    events = await _events(DeepInfraProvider(_settings(), transport=transport))
    assert isinstance(events[-1], ProviderResult)
    assert events[-1].text == "Complete"
    assert events[-1].total_tokens == 12
    assert events[-1].cost_micros == 5


@pytest.mark.asyncio
async def test_total_deadline_bounds_a_stalled_transport() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    provider = DeepInfraProvider(
        _settings(provider_timeout_seconds=0.02),
        transport=httpx.MockTransport(handler),
    )
    events = await asyncio.wait_for(_events(provider), timeout=0.25)
    assert isinstance(events[-1], ProviderResult)
    assert events[-1].text is None
    assert events[-1].attempts == 1
    assert events[-1].failure == ProviderFailure("timeout")


@pytest.mark.asyncio
async def test_reports_an_http_failure_without_retaining_the_response_body() -> None:
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(400, text="Upstream body with user content")
    )
    events = await _events(DeepInfraProvider(_settings(), transport=transport))
    assert len(events) == 1
    assert isinstance(events[-1], ProviderResult)
    assert events[-1].text is None
    assert events[-1].attempts == 1
    assert events[-1].failure == ProviderFailure("http", 400)
    assert "user content" not in repr(events)


@pytest.mark.asyncio
async def test_never_retries_after_streaming_output() -> None:
    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        partial = _stream({"choices": [{"delta": {"content": "Partial 👋"}}]})
        return httpx.Response(200, content=partial.replace(b"[DONE]", b"not JSON"))

    with pytest.raises(ProviderError) as failed:
        await _events(DeepInfraProvider(_settings(), transport=httpx.MockTransport(handler)))
    assert attempts == 1
    assert failed.value.failure == ProviderFailure("invalid_stream")
