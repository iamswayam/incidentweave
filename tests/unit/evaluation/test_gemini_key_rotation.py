from __future__ import annotations

import logging

import pytest

from evaluation.gemini_key_rotation import (
    AllKeysExhausted,
    GeminiApiKey,
    GeminiKeyPool,
)


class _UnauthenticatedError(Exception):
    status_code = 401

    def __init__(self) -> None:
        super().__init__("UNAUTHENTICATED")


class _ResourceExhaustedError(Exception):
    status_code = 429

    def __init__(self) -> None:
        super().__init__("RESOURCE_EXHAUSTED")


def _pool(*indices: int, **kwargs: object) -> GeminiKeyPool:
    return GeminiKeyPool(
        [GeminiApiKey(index=index, value=f"secret-{index}") for index in indices],
        **kwargs,
    )


def test_from_environment_collects_available_indices(monkeypatch: pytest.MonkeyPatch) -> None:
    for index in range(1, 7):
        monkeypatch.delenv(f"GEMINI_API_KEY_{index}", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY_2", "secret-two")
    monkeypatch.setenv("GEMINI_API_KEY_5", "secret-five")

    pool = GeminiKeyPool.from_environment()

    assert pool.call(lambda key: key.index) == 2
    assert pool.call(lambda key: key.index) == 5


def test_key_rotation_waits_for_exact_token_refill() -> None:
    now = [0.0]
    waits: list[float] = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        now[0] += seconds

    pool = _pool(
        1,
        requests_per_minute=1,
        clock=lambda: now[0],
        sleep=sleep,
    )

    assert pool.call(lambda key: key.index) == 1
    assert pool.call(lambda key: key.index) == 1
    assert waits == [60.0]


def test_quota_error_rotates_to_next_key_and_tracks_usage() -> None:
    pool = _pool(1, 2)

    def request(key: GeminiApiKey) -> int:
        if key.index == 1:
            raise _ResourceExhaustedError
        return key.index

    assert pool.call(request) == 2
    assert pool.statistics() == {
        "keys_used": [1, 2],
        "api_call_count": 2,
        "quota_hit_count": 1,
        "rotation_count": 1,
    }


def test_unauthenticated_key_is_removed_permanently_and_logged(caplog) -> None:
    pool = _pool(1, 2)

    def request(key: GeminiApiKey) -> int:
        if key.index == 1:
            raise _UnauthenticatedError
        return key.index

    with caplog.at_level(logging.ERROR, logger="evaluation.gemini_key_rotation"):
        assert pool.call(request) == 2
        assert pool.call(request) == 2

    assert "key 1 removed — invalid" in caplog.text
    assert "secret-1" not in caplog.text
    assert pool.statistics()["keys_used"] == [1, 2]


def test_all_unauthenticated_keys_raise_exhausted() -> None:
    pool = _pool(1)

    with pytest.raises(AllKeysExhausted):
        pool.call(lambda _key: (_ for _ in ()).throw(_UnauthenticatedError()))

    with pytest.raises(AllKeysExhausted):
        pool.call(lambda key: key.index)
