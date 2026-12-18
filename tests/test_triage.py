"""Claude triage through the real Anthropic SDK, with the HTTP layer mocked (no network, no key)."""

import json
from collections.abc import Callable
from typing import Any

import anthropic
import httpx2
import pytest

from app.ai.rules import rules_triage
from app.ai.triage import FALLBACK_BETA, TriageService
from app.core.config import Settings
from app.modules.tickets.domain import Category, Priority

Handler = Callable[[httpx2.Request], httpx2.Response]


def _message(payload: dict[str, Any] | None, stop_reason: str = "end_turn") -> dict[str, Any]:
    content = [{"type": "text", "text": json.dumps(payload)}] if payload is not None else []
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-5-5",
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 120, "output_tokens": 40},
    }


def _service(handler: Handler, **overrides: Any) -> tuple[TriageService, list[httpx2.Request]]:
    seen: list[httpx2.Request] = []

    def record(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return handler(request)

    settings = Settings(**({"env": "test", "ai_triage_enabled": True, "ai_timeout_seconds": 5.0} | overrides))
    client = anthropic.AsyncAnthropic(
        api_key="test-key", max_retries=0, http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(record))
    )
    return TriageService(settings, client_factory=lambda: client), seen


async def _triage(service: TriageService, description: str) -> Any:
    return await service.triage(description, location_en="Unit 1204", location_ar="الوحدة 1204", month=7)


async def test_claude_result_is_used_and_request_carries_effort_and_fallbacks() -> None:
    answer = {
        "category": "ac_hvac",
        "priority": "high",
        "summary_en": "AC not cooling in July heat",
        "summary_ar": "المكيف لا يبرد في حرارة يوليو",
        "confidence": 0.93,
    }
    service, seen = _service(lambda _request: httpx2.Response(200, json=_message(answer)))
    result = await _triage(service, "The AC is running but the flat is 31 degrees")

    assert (result.source, result.category, result.priority) == ("ai", Category.AC_HVAC, Priority.HIGH)
    assert result.summary_ar == answer["summary_ar"]
    body = json.loads(seen[0].content)
    assert body["model"] == "claude-opus-5-5"
    assert body["output_config"]["effort"] == "low"
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert body["fallbacks"] == "default"
    assert FALLBACK_BETA in seen[0].headers["anthropic-beta"]

    again = await _triage(service, "The AC is running but the flat is 31 degrees")
    assert again == result
    assert len(seen) == 1  # served from the in-process cache


async def test_safety_keywords_raise_priority_even_if_the_model_does_not() -> None:
    answer = {"category": "electrical", "priority": "normal", "summary_en": "x", "summary_ar": "x", "confidence": 0.6}
    service, _ = _service(lambda _request: httpx2.Response(200, json=_message(answer)))
    result = await _triage(service, "There is smoke and a burning smell from the DB panel")
    assert result.source == "ai"
    assert result.priority == Priority.EMERGENCY


async def test_refusal_falls_back_to_rules() -> None:
    service, _ = _service(lambda _request: httpx2.Response(200, json=_message(None, stop_reason="refusal")))
    result = await _triage(service, "Water is leaking from the bathroom ceiling")
    assert result.source == "rules"
    assert result.category == Category.PLUMBING


async def test_auth_errors_open_the_breaker_for_good() -> None:
    error = {"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}}
    service, seen = _service(lambda _request: httpx2.Response(401, json=error))
    first = await _triage(service, "Lift is stuck on floor 3")
    assert first.source == "rules"
    assert service.breaker.state == "open"
    await _triage(service, "Lift is stuck on floor 9")
    assert len(seen) == 1  # no more calls once the breaker is open


@pytest.mark.parametrize("status", [500, 529])
async def test_server_errors_count_towards_the_breaker(status: int) -> None:
    error = {"type": "error", "error": {"type": "api_error", "message": "overloaded"}}
    service, seen = _service(lambda _request: httpx2.Response(status, json=error))
    for index in range(3):
        assert (await _triage(service, f"Door handle is loose number {index}")).source == "rules"
    assert service.breaker.state == "open"
    assert len(seen) == 3


async def test_timeout_falls_back_to_rules() -> None:
    def slow(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("timed out", request=request)

    service, _ = _service(slow, ai_timeout_seconds=0.5)
    result = await _triage(service, "Gas smell in the kitchen")
    assert result.source == "rules"
    assert result.priority == Priority.EMERGENCY


async def test_disabled_ai_never_calls_out() -> None:
    service, seen = _service(lambda _request: httpx2.Response(500))
    service.enabled = False
    assert (await _triage(service, "Lift is stuck")).source == "rules"
    assert seen == []


@pytest.mark.parametrize(
    ("text", "category", "priority"),
    [
        ("Water is leaking under the kitchen sink", Category.PLUMBING, None),
        ("المكيف لا يبرد والغرفة حارة جدا", Category.AC_HVAC, None),
        ("Lift B is stuck between floors with people inside", Category.LIFT, Priority.EMERGENCY),
        ("يوجد دخان ورائحة حريق من المطبخ", None, Priority.EMERGENCY),
        ("Cockroaches in the bathroom", Category.PEST_CONTROL, None),
    ],
)
def test_rules_understand_english_and_arabic(text: str, category: Category | None, priority: Priority | None) -> None:
    verdict = rules_triage(text, location_en="Unit 1204", location_ar="الوحدة 1204", month=8)
    if category is not None:
        assert verdict.category == category
    if priority is not None:
        assert verdict.priority == priority
    assert verdict.summary_en
    assert verdict.summary_ar


def test_summer_raises_ac_priority() -> None:
    july = rules_triage("The AC is making a strange noise", location_en="Unit 1", location_ar="الوحدة 1", month=7)
    january = rules_triage("The AC is making a strange noise", location_en="Unit 1", location_ar="الوحدة 1", month=1)
    order = [Priority.LOW, Priority.NORMAL, Priority.HIGH, Priority.EMERGENCY]
    assert order.index(july.priority) > order.index(january.priority)
