from __future__ import annotations

import pytest

from evaluation.ragas_report import (
    _dataset_fingerprint,
    _load_checkpoint,
    _parse_score,
    _pending_record_indices,
    _write_checkpoint,
)


def test_checkpoint_round_trip_is_atomic_and_resumes_completed_indices(tmp_path) -> None:
    path = tmp_path / "ragas_checkpoint.json"
    samples = [{"question": "q", "answer": "a", "contexts": ["c"]}]
    fingerprint = _dataset_fingerprint(samples)
    scores = {
        0: {
            "question": "first",
            "faithfulness": 0.8,
            "answer_relevancy": 0.9,
        },
        1: {
            "question": "second",
            "faithfulness": None,
            "answer_relevancy": None,
        },
    }
    key_usage = {
        "keys_used": [1, 2],
        "api_call_count": 12,
        "quota_hit_count": 1,
        "rotation_count": 4,
    }

    _write_checkpoint(
        path,
        source_files=["dev.json"],
        dataset_fingerprint=fingerprint,
        record_scores=scores,
        key_usage=key_usage,
        duration_seconds=42.5,
    )
    loaded_scores, loaded_usage, loaded_duration = _load_checkpoint(
        path,
        source_files=["dev.json"],
        dataset_fingerprint=fingerprint,
        record_count=3,
    )

    assert loaded_scores == scores
    assert loaded_usage == key_usage
    assert loaded_duration == 42.5
    assert not path.with_name(path.name + ".tmp").exists()
    assert _pending_record_indices(loaded_scores, 3) == [2]


def test_checkpoint_rejects_changed_source_data(tmp_path) -> None:
    path = tmp_path / "ragas_checkpoint.json"
    _write_checkpoint(
        path,
        source_files=["dev.json"],
        dataset_fingerprint="original",
        record_scores={},
        key_usage={
            "keys_used": [],
            "api_call_count": 0,
            "quota_hit_count": 0,
            "rotation_count": 0,
        },
        duration_seconds=0,
    )

    with pytest.raises(ValueError, match="source data has changed"):
        _load_checkpoint(
            path,
            source_files=["dev.json"],
            dataset_fingerprint="changed",
            record_count=1,
        )


def test_parse_score_accepts_valid_number_and_rejects_invalid_values() -> None:
    assert _parse_score(" 0.75\n") == 0.75
    assert _parse_score("not a number") is None
    assert _parse_score("1.2") is None
