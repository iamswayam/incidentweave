# Eval Summary — 2026-12-04

## RAGAS (gemini-3.5-flash-lite judge)
- Records evaluated: 235 / 480 (245 skipped — generation_unavailable)
- Faithfulness: mean=0.991, 235 scored
- Answer Relevancy: mean=0.963, 235 scored

## Notes
- Judge model: gemini-3.5-flash-lite
- 5 keys active (key 4 invalid/removed)
- 6 records failed with 503 UNAVAILABLE (scored as null, excluded from mean)
- DeepEval: skipped — RAGAS covers the same metrics; DeepEval reserved for future cross-validation run
- Full DeepEval baseline can be run any time with: uv run --no-sync python evaluation/deepeval_report.py
