"""Rate-limited Gemini API key rotation for evaluation scripts."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

_T = TypeVar("_T")
logger = logging.getLogger(__name__)


class AllKeysExhausted(RuntimeError):
    """Raised when no configured key can serve a request."""


@dataclass(frozen=True)
class GeminiApiKey:
    index: int
    value: str


@dataclass
class _KeyState:
    key: GeminiApiKey
    tokens: float
    updated_at: float


class GeminiKeyPool:
    """Rotate among configured keys while enforcing a per-key token bucket."""

    def __init__(
        self,
        keys: list[GeminiApiKey],
        *,
        requests_per_minute: int = 15,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not keys:
            raise ValueError("no GEMINI_API_KEY_1 through GEMINI_API_KEY_6 keys are configured")
        if requests_per_minute <= 0:
            raise ValueError("requests_per_minute must be positive")

        now = clock()
        self._states = [
            _KeyState(key=key, tokens=float(requests_per_minute), updated_at=now)
            for key in keys
        ]
        self._capacity = float(requests_per_minute)
        self._refill_rate = requests_per_minute / 60.0
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next_index = 1
        self._last_key_index: int | None = None
        self._keys_used: set[int] = set()
        self._api_call_count = 0
        self._quota_hit_count = 0
        self._rotation_count = 0
        self._secrets = tuple(key.value for key in keys)

    @classmethod
    def from_environment(cls) -> GeminiKeyPool:
        keys = [
            GeminiApiKey(index=index, value=value)
            for index in range(1, 7)
            if (value := os.environ.get(f"GEMINI_API_KEY_{index}"))
        ]
        return cls(keys)

    def _active_states(self, excluded: set[int]) -> list[_KeyState]:
        return [state for state in self._states if state.key.index not in excluded]

    def _acquire_key(self, excluded: set[int]) -> GeminiApiKey:
        while True:
            with self._lock:
                active = self._active_states(excluded)
                if not active:
                    raise AllKeysExhausted("all Gemini API keys are exhausted or invalid")

                now = self._clock()
                for state in active:
                    elapsed = max(0.0, now - state.updated_at)
                    state.tokens = min(
                        self._capacity,
                        state.tokens + elapsed * self._refill_rate,
                    )
                    state.updated_at = now

                ready = [state for state in active if state.tokens >= 1.0]
                if ready:
                    ordered = sorted(
                        ready,
                        key=lambda state: (
                            -state.tokens,
                            (state.key.index - self._next_index) % 6,
                        ),
                    )
                    chosen = ordered[0]
                    chosen.tokens -= 1.0
                    self._next_index = chosen.key.index % 6 + 1
                    if (
                        self._last_key_index is not None
                        and self._last_key_index != chosen.key.index
                    ):
                        self._rotation_count += 1
                    self._last_key_index = chosen.key.index
                    self._keys_used.add(chosen.key.index)
                    self._api_call_count += 1
                    return chosen.key

                wait_seconds = min(
                    (1.0 - state.tokens) / self._refill_rate for state in active
                )
            self._sleep(wait_seconds)

    @staticmethod
    def _error_status(error: Exception) -> tuple[bool, bool]:
        message = str(error).upper()
        error_name = type(error).__name__.upper()
        is_unauthenticated = "UNAUTHENTICATED" in message or "UNAUTHENTICATED" in error_name
        is_quota = "RESOURCE_EXHAUSTED" in message or "RESOURCEEXHAUSTED" in error_name
        for attribute in ("status_code", "code"):
            status = getattr(error, attribute, None)
            if callable(status):
                status = status()
            status_text = str(status).upper()
            is_unauthenticated = is_unauthenticated or status_text in {
                "401",
                "HTTPSTATUS.UNAUTHORIZED",
                "STATUSCODE.UNAUTHENTICATED",
            }
            is_quota = is_quota or status_text in {
                "429",
                "HTTPSTATUS.TOO_MANY_REQUESTS",
                "STATUSCODE.RESOURCE_EXHAUSTED",
            }
        return is_unauthenticated, is_quota

    def _remove_key(self, key: GeminiApiKey) -> None:
        with self._lock:
            self._states = [
                state for state in self._states if state.key.index != key.index
            ]
        logger.error("key %d removed — invalid", key.index)

    def _record_quota_hit(self, key: GeminiApiKey) -> None:
        with self._lock:
            self._quota_hit_count += 1
            state = next(
                (item for item in self._states if item.key.index == key.index),
                None,
            )
            if state is not None:
                state.tokens = 0.0
                state.updated_at = self._clock()
        logger.warning("key %d quota hit, rotating", key.index)

    def call(self, request: Callable[[GeminiApiKey], _T]) -> _T:
        attempted: set[int] = set()
        while True:
            key = self._acquire_key(attempted)
            try:
                return request(key)
            except Exception as error:
                unauthenticated, quota_hit = self._error_status(error)
                if unauthenticated:
                    self._remove_key(key)
                    attempted.add(key.index)
                elif quota_hit:
                    self._record_quota_hit(key)
                    attempted.add(key.index)
                else:
                    raise

    async def acall(self, request: Callable[[GeminiApiKey], Any]) -> Any:
        attempted: set[int] = set()
        while True:
            key = await asyncio.to_thread(self._acquire_key, attempted)
            try:
                result = request(key)
                if inspect.isawaitable(result):
                    return await result
                return result
            except Exception as error:
                unauthenticated, quota_hit = self._error_status(error)
                if unauthenticated:
                    self._remove_key(key)
                    attempted.add(key.index)
                elif quota_hit:
                    self._record_quota_hit(key)
                    attempted.add(key.index)
                else:
                    raise

    def redact(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "[REDACTED]")
        return text

    def statistics(self) -> dict[str, Any]:
        with self._lock:
            return {
                "keys_used": sorted(self._keys_used),
                "api_call_count": self._api_call_count,
                "quota_hit_count": self._quota_hit_count,
                "rotation_count": self._rotation_count,
            }


class _KeyRedactionFilter(logging.Filter):
    def __init__(self) -> None:
        super().__init__()
        self._secrets = tuple(
            value
            for index in range(1, 7)
            if (value := os.environ.get(f"GEMINI_API_KEY_{index}"))
        )

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        for secret in self._secrets:
            message = message.replace(secret, "[REDACTED]")
        record.msg = message
        record.args = ()
        return True


def configure_key_logging() -> None:
    """Redact configured Gemini keys from records emitted by logging handlers."""

    redaction_filter = _KeyRedactionFilter()
    root_logger = logging.getLogger()
    for handler in root_logger.handlers:
        handler.addFilter(redaction_filter)
