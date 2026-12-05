# Full agent loop on the Claude question set: `full-v1`
_Updated 2026-12-02 18:06_

200 of 1999 questions done.

| Metric | Value |
|---|---|
| **Final answer correct** | **81.0%** |
| Error rate | 19.0% |
| First draft correct (before optimizer loop) | 80.5% |
| Unanswerable correctly refused | 75.0% |
| Answerable but model refused | 4.6% |
| Router sent doc question to retrieval | 98.0% |
| Gold page in context, first round | 91.8% |
| Gold page in context, final round | 91.8% |
| Optimizer approved a wrong answer | 27 of 193 (14.0%) |
| Optimizer rejected a right answer | 5 of 193 (2.6%) |
| Went to extra rounds | 18 |
| …fixed by the loop | 3 |
| …broken by the loop | 2 |
| Used fallback model | 11 |
| Mean / p90 seconds per question | 107 / 144 |

## Where the errors come from
| Root cause | n | share of errors |
|---|---|---|
| wrong_answer_with_gold_page | 24 | 63.2% |
| retrieval_missed_gold_page | 7 | 18.4% |
| false_abstain_with_gold_page | 3 | 7.9% |
| router_skipped_retrieval | 3 | 7.9% |
| answered_unanswerable | 1 | 2.6% |

## By doc
| doc | n | correct | error rate | gold in context | mean s |
|---|---|---|---|---|---|
| da | 1 | 0.0% | 100.0% | 0.0% | 24 |
| faa | 85 | 82.4% | 17.6% | 96.4% | 97 |
| flt | 4 | 25.0% | 75.0% | 0.0% | 26 |
| intern | 2 | 0.0% | 100.0% | 50.0% | 43 |
| mig | 32 | 93.8% | 6.2% | 96.8% | 129 |
| naca | 3 | 66.7% | 33.3% | 100.0% | 84 |
| nasa | 3 | 66.7% | 33.3% | 50.0% | 68 |
| req | 18 | 100.0% | 0.0% | 88.2% | 98 |
| rp2040 | 50 | 74.0% | 26.0% | 94.0% | 128 |
| sih | 2 | 100.0% | 0.0% | 100.0% | 77 |

## By kind
| kind | n | correct | error rate | gold in context | mean s |
|---|---|---|---|---|---|
| calc | 16 | 43.8% | 56.2% | 93.8% | 251 |
| code | 11 | 81.8% | 18.2% | 100.0% | 112 |
| compare | 9 | 100.0% | 0.0% | 100.0% | 95 |
| definition | 13 | 92.3% | 7.7% | 84.6% | 90 |
| fact | 60 | 81.7% | 18.3% | 91.7% | 91 |
| list | 19 | 94.7% | 5.3% | 94.7% | 84 |
| multihop | 15 | 93.3% | 6.7% | 93.3% | 85 |
| numeric | 24 | 87.5% | 12.5% | 95.8% | 107 |
| procedure | 5 | 100.0% | 0.0% | 100.0% | 129 |
| reason | 16 | 81.2% | 18.8% | 100.0% | 98 |
| unanswerable | 4 | 75.0% | 25.0% | n/a | 148 |
| visual | 8 | 25.0% | 75.0% | 37.5% | 51 |

## By difficulty
| difficulty | n | correct | error rate | gold in context | mean s |
|---|---|---|---|---|---|
| easy | 32 | 81.2% | 18.8% | 84.4% | 92 |
| hard | 62 | 77.4% | 22.6% | 98.3% | 136 |
| medium | 106 | 83.0% | 17.0% | 90.6% | 94 |

## By routed task and answer model
| task | model | n | correct |
|---|---|---|---|
| factual | qwen3:1.7b | 173 | 83.8% |
| general | qwen3:1.7b | 1 | 0.0% |
| math | phi4-mini:latest | 13 | 46.2% |
| procedure | qwen2.5:3b | 12 | 83.3% |
| visual | qwen3:1.7b | 1 | 100.0% |
