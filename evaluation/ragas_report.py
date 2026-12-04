# Requires: uv sync --extra eval-frameworks
"""Exploration-grade RAGAS report for saved development end-to-end runs."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from evaluation.gemini_key_rotation import (
    AllKeysExhausted,
    GeminiKeyPool,
    configure_key_logging,
)
from evaluation.offline_eval_adapter import load_offline_eval_data

ROOT = Path(__file__).resolve().parents[1]
RUN_FILES = tuple(
    ROOT / "evaluation" / "results" / "runs" / f"end_to_end_dev_run_{repo}_2026-11-23.json"
    for repo in ("rq", "kopf", "luigi", "client_python")
)
METRIC_NAMES = ("faithfulness", "answer_relevancy")
JUDGE_MODEL = "gemini-3.5-flash-lite"
CHECKPOINT_PATH = ROOT / "evaluation" / "results" / "ragas_checkpoint.json"
logger = logging.getLogger(__name__)


def _finite_score(value: Any) -> float | None:
    if value is None:
        return None
    try:
        score = float(value)
    except (TypeError, ValueError):
        return None
    return score if math.isfinite(score) else None


def _parse_score(response: Any) -> float | None:
    content = getattr(response, "content", response)
    if isinstance(content, list):
        content = "".join(
            block["text"]
            for block in content
            if isinstance(block, Mapping) and isinstance(block.get("text"), str)
        )
    if not isinstance(content, str):
        return None
    score = _finite_score(content.strip())
    return score if score is not None and 0 <= score <= 1 else None


def _format_table(metric_summary: dict[str, dict[str, Any]]) -> str:
    lines = ["Metric           Mean     Scored", "---------------- -------  ------"]
    lines.extend(
        f"{name:<16} {summary['mean'] if summary['mean'] is not None else 'n/a':>7}  "
        f"{summary['scored_count']:>6}"
        for name, summary in metric_summary.items()
    )
    return "\n".join(lines)


def _dataset_fingerprint(samples: list[dict[str, Any]]) -> str:
    payload = json.dumps(samples, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _load_checkpoint(
    path: Path,
    *,
    source_files: list[str],
    dataset_fingerprint: str,
    record_count: int,
) -> tuple[dict[int, dict[str, Any]], dict[str, Any], float]:
    if not path.exists():
        return (
            {},
            {
                "keys_used": [],
                "api_call_count": 0,
                "quota_hit_count": 0,
                "rotation_count": 0,
            },
            0.0,
        )

    try:
        checkpoint = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"{path}: cannot load RAGAS checkpoint: {exc}") from exc
    if not isinstance(checkpoint, Mapping):
        raise TypeError(f"{path}: RAGAS checkpoint must contain an object")
    if checkpoint.get("framework") != "ragas":
        raise ValueError(f"{path}: checkpoint framework does not match RAGAS")
    if checkpoint.get("judge_model") != JUDGE_MODEL:
        raise ValueError(f"{path}: checkpoint judge model does not match")
    if checkpoint.get("source_files") != source_files:
        raise ValueError(f"{path}: checkpoint source files do not match")
    if checkpoint.get("dataset_fingerprint") != dataset_fingerprint:
        raise ValueError(f"{path}: checkpoint source data has changed")

    raw_scores = checkpoint.get("record_scores")
    if not isinstance(raw_scores, list):
        raise TypeError(f"{path}: checkpoint record_scores must be a list")
    record_scores: dict[int, dict[str, Any]] = {}
    for row in raw_scores:
        if not isinstance(row, Mapping):
            raise TypeError(f"{path}: checkpoint score rows must be objects")
        record_index = row.get("record_index")
        if (
            not isinstance(record_index, int)
            or isinstance(record_index, bool)
            or not 0 <= record_index < record_count
        ):
            raise ValueError(f"{path}: checkpoint contains an invalid record index")
        if record_index in record_scores:
            raise ValueError(f"{path}: checkpoint contains duplicate record indices")
        if not all(name in row for name in METRIC_NAMES):
            raise ValueError(f"{path}: checkpoint score row is missing a metric")
        question = row.get("question")
        if question is not None and not isinstance(question, str):
            raise ValueError(f"{path}: checkpoint contains an invalid question")
        metrics = {name: _finite_score(row[name]) for name in METRIC_NAMES}
        if any(row[name] is not None and metrics[name] is None for name in METRIC_NAMES):
            raise ValueError(f"{path}: checkpoint contains an invalid metric score")
        record_scores[record_index] = {"question": question, **metrics}

    key_usage = checkpoint.get("key_usage")
    if not isinstance(key_usage, Mapping):
        raise TypeError(f"{path}: checkpoint key_usage must be an object")
    keys_used = key_usage.get("keys_used")
    if not isinstance(keys_used, list) or any(
        not isinstance(index, int) or isinstance(index, bool) for index in keys_used
    ):
        raise ValueError(f"{path}: checkpoint key_usage.keys_used must be integer indices")
    usage: dict[str, Any] = {"keys_used": sorted(set(keys_used))}
    for name in ("api_call_count", "quota_hit_count", "rotation_count"):
        value = key_usage.get(name)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError(f"{path}: checkpoint key_usage.{name} must be non-negative")
        usage[name] = value
    duration = checkpoint.get("duration_seconds")
    if (
        not isinstance(duration, (int, float))
        or isinstance(duration, bool)
        or not math.isfinite(duration)
        or duration < 0
    ):
        raise ValueError(f"{path}: checkpoint duration_seconds must be non-negative")
    return record_scores, usage, float(duration)


def _merge_key_usage(
    previous: Mapping[str, Any],
    current: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "keys_used": sorted(set(previous["keys_used"]) | set(current["keys_used"])),
        **{
            name: previous[name] + current[name]
            for name in ("api_call_count", "quota_hit_count", "rotation_count")
        },
    }


def _pending_record_indices(
    record_scores: Mapping[int, Mapping[str, Any]],
    record_count: int,
) -> list[int]:
    return [index for index in range(record_count) if index not in record_scores]


def _write_checkpoint(
    path: Path,
    *,
    source_files: list[str],
    dataset_fingerprint: str,
    record_scores: Mapping[int, Mapping[str, Any]],
    key_usage: Mapping[str, Any],
    duration_seconds: float,
) -> None:
    checkpoint = {
        "framework": "ragas",
        "judge_model": JUDGE_MODEL,
        "source_files": source_files,
        "dataset_fingerprint": dataset_fingerprint,
        "record_scores": [
            {"record_index": index, **scores} for index, scores in sorted(record_scores.items())
        ],
        "key_usage": key_usage,
        "duration_seconds": duration_seconds,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(checkpoint, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    os.replace(temporary, path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-files", nargs="+", type=Path, default=None)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    run_files = args.run_files if args.run_files is not None else RUN_FILES
    samples, summary = load_offline_eval_data(run_files)
    if args.dry_run:
        samples = samples[:3]
    if not samples:
        raise ValueError("no successful development answers with text were found")

    source_files = [path.name for path in run_files]
    output_path = args.output or (
        ROOT
        / "evaluation"
        / "results"
        / f"ragas_report_{datetime.now(UTC).date().isoformat()}.json"
    )
    if args.dry_run:
        record_scores: dict[int, dict[str, Any]] = {}
        previous_key_usage = {
            "keys_used": [],
            "api_call_count": 0,
            "quota_hit_count": 0,
            "rotation_count": 0,
        }
        previous_duration = 0.0
        pending_indices = list(range(len(samples)))
    else:
        if output_path.exists():
            raise FileExistsError(f"refusing to overwrite existing report: {output_path}")
        dataset_fingerprint = _dataset_fingerprint(samples)
        record_scores, previous_key_usage, previous_duration = _load_checkpoint(
            CHECKPOINT_PATH,
            source_files=source_files,
            dataset_fingerprint=dataset_fingerprint,
            record_count=len(samples),
        )
        for record_index, scores in record_scores.items():
            checkpoint_question = scores["question"]
            source_question = samples[record_index]["question"]
            if checkpoint_question is not None and checkpoint_question != source_question:
                raise ValueError(f"{CHECKPOINT_PATH}: checkpoint question does not match source")
            scores["question"] = source_question
        pending_indices = _pending_record_indices(record_scores, len(samples))

    from langchain_core.messages import HumanMessage, SystemMessage
    from langchain_google_genai import ChatGoogleGenerativeAI

    key_pool = GeminiKeyPool.from_environment()
    configure_key_logging()

    def score_with_judge(system_prompt: str, user_prompt: str) -> float | None:
        messages = [
            SystemMessage(content=system_prompt),
            HumanMessage(content=user_prompt),
        ]
        response = key_pool.call(
            lambda key: ChatGoogleGenerativeAI(
                model=JUDGE_MODEL,
                google_api_key=key.value,
                temperature=0,
                max_retries=1,
            ).invoke(messages)
        )
        return _parse_score(response)

    system_prompt = "You are an evaluation judge. Answer with a single number between 0 and 1 only."
    started_at = time.perf_counter()
    pending_indices = _pending_record_indices(record_scores, len(samples))
    for pending_position, record_index in enumerate(pending_indices):
        record = samples[record_index]
        question = record["question"]
        row = {
            "question": question,
            "answer": record["answer"],
            "contexts": record["contexts"],
        }
        context_text = "\n".join(row["contexts"])
        faith_score = None
        rel_score = None
        try:
            faith_score = score_with_judge(
                system_prompt,
                "Given these context passages:\n"
                f"{context_text}\n\n"
                "Does this answer stay faithful to the contexts? "
                f"Answer 0.0 to 1.0:\n{row['answer']}",
            )
            rel_score = score_with_judge(
                system_prompt,
                "Given this question:\n"
                f"{row['question']}\n\n"
                "How relevant is this answer? "
                f"Answer 0.0 to 1.0:\n{row['answer']}",
            )
        except AllKeysExhausted:
            raise
        except Exception as error:  # noqa: BLE001
            logger.error(
                "RAGAS record %d failed: %s",
                record_index,
                key_pool.redact(str(error)),
            )
            faith_score = None
            rel_score = None
        if args.dry_run:
            print(
                f"Dry-run record {record_index + 1}: "
                f"faithfulness={faith_score}, answer_relevancy={rel_score}"
            )
        else:
            record_scores[record_index] = {
                "question": question,
                "faithfulness": faith_score,
                "answer_relevancy": rel_score,
            }
            current_duration = previous_duration + time.perf_counter() - started_at
            _write_checkpoint(
                CHECKPOINT_PATH,
                source_files=source_files,
                dataset_fingerprint=dataset_fingerprint,
                record_scores=record_scores,
                key_usage=_merge_key_usage(previous_key_usage, key_pool.statistics()),
                duration_seconds=current_duration,
            )
        if pending_position < len(pending_indices) - 1:
            time.sleep(4)

    if args.dry_run:
        return

    record_scores, cumulative_key_usage, cumulative_duration = _load_checkpoint(
        CHECKPOINT_PATH,
        source_files=source_files,
        dataset_fingerprint=dataset_fingerprint,
        record_count=len(samples),
    )
    if _pending_record_indices(record_scores, len(samples)):
        raise ValueError(f"{CHECKPOINT_PATH}: checkpoint is missing evaluated records")
    score_rows = [
        {name: record_scores[index][name] for name in METRIC_NAMES} for index in range(len(samples))
    ]
    metric_summary = {}
    for name in METRIC_NAMES:
        values = [row[name] for row in score_rows if row[name] is not None]
        metric_summary[name] = {
            "mean": sum(values) / len(values) if values else None,
            "min": min(values) if values else None,
            "max": max(values) if values else None,
            "scored_count": len(values),
        }
    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "framework": "ragas",
        "judge": {"provider": "Gemini", "model": JUDGE_MODEL},
        "key_usage": cumulative_key_usage,
        "duration_seconds": max(
            cumulative_duration,
            previous_duration + time.perf_counter() - started_at,
        ),
        "source_files": source_files,
        "summary": summary,
        "metrics": metric_summary,
        "record_scores": [
            {"record_index": index, **scores} for index, scores in enumerate(score_rows)
        ],
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(report, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    print(f"RAGAS report: {output_path}")
    print(f"Records: {summary['success_count']} successful / {summary['total_records']} total")
    print(_format_table(metric_summary))
    if CHECKPOINT_PATH.exists():
        CHECKPOINT_PATH.unlink()


if __name__ == "__main__":
    try:
        main()
    except AllKeysExhausted:
        print("All keys exhausted.")
        raise SystemExit(1) from None
