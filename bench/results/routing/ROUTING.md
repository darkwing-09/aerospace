# AeroMind role routing — measured
_Generated 2026-12-02 12:10_

Rule: for each role, take the best score, then pick the **smallest** model within 5% of it.

## Instructor / router
Route correct = retrieval decision right AND task acceptable. '+ gate' = after the BM25 relevance gate the live loop applies (lo 0.3 / hi 1.0 per query term).

| Model | GB | Route correct + gate | Route correct (model alone) | Valid JSON | Doc→retrieve | General→skip | Task correct (doc) | mean s |
|---|---|---|---|---|---|---|---|---|
| **qwen3:4b-instruct-2507-q4_K_M@v2** | 2.5 | 88% | 86% | 100% | 89% | 98% | 86% | 16.8 |
| gemma3:4b@v2 | 3.4 | 87% | 87% | 99% | 100% | 79% | 92% | 18.0 |
| qwen3:4b-instruct-2507-q4_K_M | 2.5 | 87% | 86% | 100% | 93% | 93% | 85% | 6.4 |
| qwen2.5:1.5b@v2 | 1.0 | 85% | 61% | 99% | 53% | 98% | 54% | 2.0 |
| qwen3:1.7b@v2 | 1.4 | 83% | 81% | 99% | 100% | 57% | 92% | 3.0 |
| qwen3:0.6b@v2 | 0.5 | 80% | 75% | 98% | 96% | 48% | 90% | 1.5 |
| qwen2.5:3b@v2 | 1.9 | 78% | 73% | 94% | 92% | 0% | 76% | 5.5 |
| qwen3:1.7b | 1.4 | 77% | 71% | 100% | 95% | 57% | 82% | 2.9 |
| gemma3:4b | 3.4 | 76% | 68% | 100% | 99% | 57% | 82% | 9.7 |
| gemma3:1b@v2 | 0.8 | 75% | 70% | 99% | 99% | 33% | 88% | 5.5 |
| qwen2.5:3b | 1.9 | 66% | 58% | 99% | 92% | 89% | 53% | 5.4 |
| qwen2.5:1.5b | 1.0 | 59% | 41% | 99% | 87% | 21% | 53% | 1.7 |
| qwen3:0.6b | 0.5 | 57% | 46% | 98% | 87% | 36% | 52% | 1.4 |
| gemma3:1b | 0.8 | 51% | 45% | 75% | 100% | 7% | 68% | 3.8 |
| llama3.2:3b | 2.0 | 49% | 33% | 81% | 69% | 87% | 22% | 3.1 |
| phi4-mini:latest | 2.5 | 49% | 34% | 100% | 94% | 46% | 37% | 6.0 |
| qwen2.5:0.5b | 0.4 | 44% | 27% | 85% | 72% | 46% | 31% | 3.0 |
| gemma3:270m | 0.3 | 0% | 0% | 0% | 100% | 0% | 0% | 0.9 |

## Answer model per task (accuracy on Claude-verified questions, gold page in context)
| Model | GB | factual | math | procedure | code | abstain | median s |
|---|---|---|---|---|---|---|---|
| qwen3:0.6b | 0.5 | 46% (n=28) | 25% (n=20) | 88% (n=16) | 56% (n=16) | 90% (n=10) | 14 |
| gemma3:1b | 0.8 | 61% (n=28) | 30% (n=20) | 81% (n=16) | 56% (n=16) | 100% (n=10) | 22 |
| qwen2.5:1.5b | 1.0 | 89% (n=28) | 55% (n=20) | 88% (n=16) | 81% (n=16) | 40% (n=10) | 22 |
| qwen3:1.7b | 1.4 | 86% (n=28) | 65% (n=20) | 94% (n=16) | 81% (n=16) | 100% (n=10) | 32 |
| qwen2.5:3b | 1.9 | 79% (n=28) | 60% (n=20) | 100% (n=16) | 88% (n=16) | 100% (n=10) | 63 |
| llama3.2:3b | 2.0 | 68% (n=28) | 55% (n=20) | 81% (n=16) | 81% (n=16) | 100% (n=10) | 62 |
| qwen3:4b-instruct-2507-q4_K_M | 2.5 | 82% (n=28) | 90% (n=20) | 94% (n=16) | 88% (n=16) | 100% (n=10) | 77 |
| phi4-mini:latest | 2.5 | 82% (n=28) | 85% (n=20) | 94% (n=16) | 88% (n=16) | 100% (n=10) | 51 |
| gemma3:4b | 3.4 | 86% (n=28) | 85% (n=20) | 94% (n=16) | 81% (n=16) | 100% (n=10) | 52 |

_factual pick scored on factual + abstain questions combined (same model answers both live)._
- **factual** → `qwen3:1.7b` (89%; best 89%)
- **math** → `phi4-mini:latest` (85%; best 90%)
- **procedure** → `qwen2.5:3b` (100%; best 100%)
- **code** → `qwen2.5:3b` (88%; best 88%)

## Optimizer (verifier)
| Model | GB | Balanced accuracy | Approves right answers | Rejects wrong answers | Valid JSON | mean s |
|---|---|---|---|---|---|---|
| qwen3:4b-instruct-2507-q4_K_M | 2.5 | 63% | 63% | 63% | 93% | 65 |
| phi4-mini:latest | 2.5 | 62% | 80% | 43% | 100% | 36 |
| **qwen2.5:3b** | 1.9 | 62% | 80% | 43% | 100% | 33 |
| llama3.2:3b | 2.0 | 58% | 73% | 43% | 100% | 48 |
| gemma3:4b | 3.4 | 57% | 80% | 33% | 100% | 50 |
| gemma3:1b | 0.8 | 52% | 80% | 23% | 97% | 17 |
| qwen3:1.7b | 1.4 | 52% | 80% | 23% | 100% | 20 |

```json
{
  "generated": "2026-12-02 12:10",
  "tolerance": 0.05,
  "answer": {
    "factual": "qwen3:1.7b",
    "math": "phi4-mini:latest",
    "procedure": "qwen2.5:3b",
    "code": "qwen2.5:3b"
  },
  "instructor": "qwen3:4b-instruct-2507-q4_K_M",
  "instructor_prompt": "v2",
  "optimizer": "qwen2.5:3b"
}
```
