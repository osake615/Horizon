"""Shared AI utility functions."""

import asyncio
import json
import re
from typing import Optional

from tenacity import wait_exponential


_RETRY_AFTER_RE = re.compile(r"retry in (\d+(?:\.\d+)?)s", re.IGNORECASE)
_DEFAULT_BACKOFF = wait_exponential(min=2, max=10)


def is_rate_limit_error(exc: Optional[BaseException]) -> bool:
    """Return whether an exception indicates an HTTP 429 / rate-limit condition."""
    if exc is None:
        return False
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if status == 429:
        return True
    msg = str(exc).lower()
    return (
        "429" in msg
        or "rate limit" in msg
        or "resource_exhausted" in msg
        or "too many requests" in msg
    )


def wait_for_ai_retry(retry_state) -> float:
    """Use longer backoff for 429 rate-limit errors while keeping standard backoff otherwise."""
    outcome = getattr(retry_state, "outcome", None)
    exc = outcome.exception() if outcome is not None and outcome.failed else None
    if is_rate_limit_error(exc):
        match = _RETRY_AFTER_RE.search(str(exc))
        if match:
            return min(max(float(match.group(1)) + 1.0, 15.0), 65.0)
        attempt = max(getattr(retry_state, "attempt_number", 1), 1)
        return min(20.0 * attempt, 60.0)
    return float(_DEFAULT_BACKOFF(retry_state))


async def gather_ai_tasks(coros):
    """Drain cancelled siblings when a batch cannot continue."""
    tasks = [asyncio.create_task(coro) for coro in coros]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def parse_json_response(response: str) -> Optional[dict]:
    """Try multiple strategies to extract a JSON object from an AI response.

    Returns the parsed dict, or None if all strategies fail.
    """
    text = response.strip()

    def load_object(candidate: str) -> Optional[dict]:
        parsed = json.loads(candidate)
        return parsed if isinstance(parsed, dict) else None

    try:
        return load_object(text)
    except ValueError:
        pass

    # Prefer fenced JSON over examples in the surrounding prose.
    for fence in ("```json", "```"):
        _, found, body = text.partition(fence)
        if not found:
            continue
        try:
            return load_object(body.partition("```")[0].strip())
        except ValueError:
            pass

    # raw_decode understands braces in strings and lets us skip non-JSON
    # brace groups in prose (e.g. "{0-10}").
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start != -1:
        try:
            obj, _ = decoder.raw_decode(text, start)
        except ValueError:
            pass
        else:
            if isinstance(obj, dict):
                return obj
        start = text.find("{", start + 1)

    return None
