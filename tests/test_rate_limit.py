"""Tests for global AI request rate limiting and 429 retry backoff."""

import asyncio
from pathlib import Path
from types import SimpleNamespace

from src.ai.client import AIClient, AsyncRateLimiter, ChainedAIClient
from src.ai.enricher import ContentEnricher
from src.ai.utils import is_rate_limit_error, wait_for_ai_retry
from src.models import AIConfig, AIProvider
from src.processing import ProfileRegistry
from src.storage.manager import StorageManager


class _FakeProviderClient(AIClient):
    def __init__(self, result: str = "ok", exc: Exception | None = None):
        self.result = result
        self.exc = exc

    async def complete(self, system: str, user: str, temperature=None, max_tokens=None) -> str:
        await self._acquire_rate_limit()
        if self.exc is not None:
            raise self.exc
        return self.result


def test_async_rate_limiter_enforces_minimum_interval(monkeypatch):
    clock = [100.0]
    slept: list[float] = []

    def fake_monotonic() -> float:
        return clock[0]

    async def fake_sleep(seconds: float) -> None:
        slept.append(round(seconds, 4))
        clock[0] += seconds

    monkeypatch.setattr("src.ai.client._monotonic", fake_monotonic)
    monkeypatch.setattr("src.ai.client._async_sleep", fake_sleep)

    limiter = AsyncRateLimiter(5.0)

    async def run():
        await limiter.acquire()  # t=100.0 -> immediate
        clock[0] += 1.2          # API call took 1.2s (t=101.2)
        await limiter.acquire()  # must sleep 3.8s -> t=105.0
        clock[0] += 6.0          # caller already waited 6.0s (t=111.0)
        await limiter.acquire()  # elapsed >= 5.0 -> no extra sleep

    asyncio.run(run())
    assert slept == [3.8]


def test_chained_client_shares_rate_limiter_across_fallback_models(monkeypatch):
    clock = [50.0]
    slept: list[float] = []

    def fake_monotonic() -> float:
        return clock[0]

    async def fake_sleep(seconds: float) -> None:
        slept.append(round(seconds, 4))
        clock[0] += seconds

    monkeypatch.setattr("src.ai.client._monotonic", fake_monotonic)
    monkeypatch.setattr("src.ai.client._async_sleep", fake_sleep)

    cfg1 = AIConfig(provider=AIProvider.GEMINI, model="gemini-3.5-flash-lite", api_key_env="G", throttle_sec=5.0)
    cfg2 = AIConfig(provider=AIProvider.GEMINI, model="gemini-2.5-flash-lite", api_key_env="G", throttle_sec=5.0)

    primary = _FakeProviderClient(exc=RuntimeError("429 RESOURCE_EXHAUSTED"))
    backup = _FakeProviderClient(result='{"ok": true}')
    chained = ChainedAIClient([cfg1, cfg2], clients=[primary, backup])

    result = asyncio.run(chained.complete("sys", "usr"))
    assert result == '{"ok": true}'
    assert slept == [5.0]


def test_wait_for_ai_retry_uses_extended_backoff_on_429():
    rate_err = RuntimeError("429 RESOURCE_EXHAUSTED: Quota exceeded. Please retry in 28.5s.")
    generic_err = RuntimeError("500 Internal Server Error")

    assert is_rate_limit_error(rate_err) is True
    assert is_rate_limit_error(generic_err) is False

    state_429_hint = SimpleNamespace(
        attempt_number=1,
        outcome=SimpleNamespace(failed=True, exception=lambda: rate_err),
    )
    assert wait_for_ai_retry(state_429_hint) == 29.5

    state_429_plain = SimpleNamespace(
        attempt_number=2,
        outcome=SimpleNamespace(failed=True, exception=lambda: RuntimeError("429 Too Many Requests")),
    )
    assert wait_for_ai_retry(state_429_plain) == 40.0

    state_500 = SimpleNamespace(
        attempt_number=1,
        outcome=SimpleNamespace(failed=True, exception=lambda: generic_err),
    )
    assert 2.0 <= wait_for_ai_retry(state_500) <= 10.0


def test_deployed_config_and_custom_profiles_validate(tmp_path):
    root = Path(__file__).resolve().parents[1]
    storage = StorageManager(
        data_dir=str(tmp_path),
        config_path=str(root / "data" / "config.json"),
    )
    config = storage.load_config()
    registry = ProfileRegistry.from_config(config, base_dir=root)
    assert "crypto-macro" in registry.ids
    ContentEnricher(SimpleNamespace(), registry, config.ai.languages)
