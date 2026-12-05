# AeroMind capability benchmark

Goal: for every capability, find the **smallest local model** that matches the best one, with a fallback model for anything no small model can handle.

## Files
| File | What it is |
|---|---|
| `config/task_ladders.yaml` | Model ladders per capability group (largest → smallest), stop rule, judge model, generation settings |
| `bench/build_questions.py` | Builds the question bank: 82 capabilities mapped to public benchmarks with answer keys, plus our own generators |
| `bench/questions/bank.jsonl` | The question bank (2078 questions, 67 capabilities runnable now) |
| `bench/questions/coverage.json` | Per-capability count, source datasets, scorer, and status (`ok` / `pending` / `not_local`) |
| `bench/scorers.py` | Automatic scorers: MCQ, numeric, LaTeX maths, code execution, SQL execution, NER F1, IFEval checks, tool calls, refusals, chrF, ROUGE-L, WER, needle |
| `bench/ladder_runner.py` | Runs questions down each ladder, scores them, logs everything; `report` picks the smallest passing model |
| `bench/store.py` | SQLite metrics store: `bench/results/aeromind_bench.db` |
| `backend/agent_loop.py` | Live Instructor → retrieve → answer → Optimizer loop → suggestions (logs into the same database) |
| `backend/skills/*.md` | Skill files the answer model follows, chosen per task by the Instructor |

## Commands (run from the repo root)
```bash
PY=backend/venv/bin/python

# rebuild the question bank (cached downloads; safe to re-run)
$PY -m bench.build_questions --per-cap 31

# screening: 8 questions per capability on every model of every ladder (resumable)
$PY -m bench.ladder_runner run --screen 8

# one group / one model only
$PY -m bench.ladder_runner run --groups code --models qwen2.5-coder:1.5b

# full run of a group (all questions) for finalists
$PY -m bench.ladder_runner run --full --groups math --models qwen3:4b,qwen3:1.7b

# report: per-capability scores + smallest passing model -> bench/results/capability_picks.json
$PY -m bench.ladder_runner report
```
Once `capability_picks.json` exists, the live agent loop uses the picked model for each task automatically.

## What gets logged (bench/results/aeromind_bench.db)
- `runs` — every run, with git commit and model list
- `questions` — the bank
- `calls` — every model call: latency, time-to-first-token, prompt/output tokens, tokens/sec, model load time, Ollama RAM (MB), full output
- `scores` — per call: primary score (0–1), pass/fail, scorer detail; plus `truncated` and `confidence` (for calibration)
- `errors` — timeouts, HTTP failures, scorer crashes
- `events` — agent-loop decisions: instructor route, retrieval pages, optimizer verdict, suggestions, final latency
- views: `v_answer_scores`, `v_capability_summary`

Example query:
```bash
sqlite3 bench/results/aeromind_bench.db "select * from v_capability_summary order by capability, mean_score desc"
```

## Notes
- Thinking models run with thinking **off** (fair comparison, 5–10× faster on CPU). Change `generation.think` to compare.
- Model-written code is executed in a temporary directory with a 15 s CPU limit and 1 GB memory limit (standard for HumanEval/MBPP).
- Open-ended answers (creativity, code explanation, bash) are scored by `judge_model`. A judge can favour its own family, so treat these scores as less certain.
- Pending capabilities (speech, video, browser, computer use, agent-loop capabilities, document RAG) need their own harness. They show in `coverage.json` and are never counted as passed.
