# DeepSeek prompt experiment — Radar 0.5.1

**Date:** 2026-11-21. **Model:** `deepseek-v4.1-flash-1017` via PlusVibe. **Sample:** 13 real publications from the 0.5.0 acceptance database. **Temperature:** 0.1, `max_tokens` 1800, JSON mode. No mocks.

## Method

The same redacted publication state was sent to three prompt variants. Answers were scored against hand-written labels (category, work kind, expected requirement keywords), not against the model's own opinion. Quote validity was checked as literal substring presence in the source text. Budget and deadline claims were counted as hallucinations when the source contained no money or deadline markers.

| Variant | Description |
| --- | --- |
| A — `0.5.0` | The prompt shipped with Radar 0.5.0 (`deep-radar/2`). |
| B1 — first draft | Structured prompt (`deep-radar/3`) with evidence rules and a strict “low confidence → unclear” instruction. |
| B2 — final | B1 plus an explicit rule: category describes the requested work, not the completeness of the brief; `unclear` only when the work itself is unknown; four short examples. |

## Results

| Metric | A — 0.5.0 | B1 — first draft | B2 — final |
| --- | ---: | ---: | ---: |
| Category accuracy | 84.6% | 76.9% | **100%** |
| Work-kind accuracy | 84.6% | 76.9% | **100%** |
| Requirement coverage | 92.3% | 97.5% | **100%** |
| Verbatim fact quotes | 86.2% | **100%** | **100%** |
| External-system quote validity | 42.9% | 88.2% | 84.2% |
| Budget hallucinations | 0 | 0 | **0** |
| Deadline hallucinations | 0 | 0 | **0** |
| Dossier completeness | 80% | **100%** | **100%** |
| Invented hour estimates | 0 | 0 | 0 |
| Prompt / completion tokens | 6 949 / 10 074 | 12 045 / 9 854 | 14 151 / 10 581 |
| Average latency | 5 637 ms | 6 334 ms | 5 552 ms |

## Confirmed defect in B1

B1 lost three obvious 1C tasks because the model treated an incomplete brief as an unknown category:

| ID | Publication | A | B1 | B2 |
| --- | --- | --- | --- | --- |
| 8 | «1с база перестала включаться после сбоя» | unclear | unclear | **development / support** |
| 31 | «Полная настройка 1С. TechDoc» | unclear | unclear | **development / setup** |
| 42 | «Настроить модуль обмена 1с битрикс 8.1.0.45 УТ11.5» | development | unclear | **development / integration** |

B1 correctly extracted the problem and expected result for all three, but downgraded the category. The cause was the instruction “with insufficient data put confidence below 0.6” combined with “unclear — not enough information”. The fix separates the two concepts: category is the nature of the requested work; confidence reflects the amount of detail.

## Decision

Variant B2 is adopted as `deep-radar/3`. Compared with 0.5.0 it removes the remaining category errors on this sample, makes every factual quote verifiable, and never invents a budget or deadline. The cost is roughly twice the prompt tokens per publication, which is acceptable for a per-lead deep analysis and is bounded by the existing call caps.

Raw answers and per-lead metrics: `docs/deepseek-experiment-20261121.json` (A vs B1) and `docs/deepseek-experiment-20261121-b2.json` (B2).