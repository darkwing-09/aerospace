#!/usr/bin/env bash
# Complete evaluation (resumable; every stage skips what is already done):
#   1 router v2 for the largest models   2 answer-model selection (90-question sample, 9 SLMs)
#   3 optimizer selection (60 labelled answers)   4 pick → config/routing.json
#   5 FULL agent loop on all 1,999 questions with the measured routing
#   6 answer-only runs of each small SLM over all 1,999 questions (uses leftover time)
# Run detached:  setsid nohup scripts/run_full_eval.sh >/dev/null 2>&1 &
set -u
cd "$(dirname "$0")/.."
PY=backend/venv/bin/python
LOG=bench/results/full_eval.log
SAMPLE=bench/results/routing/answer_sample.ids
ALL=bench/results/routing/all.ids
ANSWERERS="qwen3:0.6b gemma3:1b qwen2.5:1.5b qwen3:1.7b qwen2.5:3b llama3.2:3b phi4-mini:latest qwen3:4b-instruct-2507-q4_K_M gemma3:4b"
OPTIMIZERS="gemma3:1b qwen3:1.7b qwen2.5:3b llama3.2:3b phi4-mini:latest qwen3:4b-instruct-2507-q4_K_M gemma3:4b"
unload() { curl -s localhost:11434/api/generate -d "{\"model\":\"$1\",\"keep_alive\":0}" >/dev/null || true; }
update() { $PY -m bench.route_eval pick >/dev/null 2>&1; $PY -m bench.eval_claude report >/dev/null 2>&1; }
{
  echo "=== $(date -Is) full evaluation start"
  for M in qwen3:4b-instruct-2507-q4_K_M gemma3:4b; do
    echo "--- $(date -Is) instructor-v2 $M"; $PY -u -m bench.route_eval instructor --prompt v2 --model "$M"; unload "$M"; update
  done
  for M in $ANSWERERS; do
    echo "--- $(date -Is) answer-select $M"
    $PY -u -m bench.eval_claude answer --model "$M" --tag "route-${M//[:\/]/-}" --ids "$SAMPLE"; unload "$M"; update
  done
  for M in $OPTIMIZERS; do
    echo "--- $(date -Is) optimizer-select $M"; $PY -u -m bench.route_eval optimizer --model "$M"; unload "$M"; update
  done
  echo "--- $(date -Is) routing: $(cat config/routing.json | tr -d '\n ')"
  echo "--- $(date -Is) FULL LOOP on all questions"
  $PY -u -m bench.loop_eval run --label full-v1
  $PY -m bench.loop_eval report --label full-v1 >/dev/null
  for M in qwen3:0.6b gemma3:1b qwen3:1.7b qwen2.5:1.5b qwen2.5:3b qwen3:4b-instruct-2507-q4_K_M; do
    echo "--- $(date -Is) answer-only all questions $M"
    $PY -u -m bench.eval_claude answer --model "$M" --tag "all-${M//[:\/]/-}" --ids "$ALL"; unload "$M"; update
  done
  echo "=== $(date -Is) full evaluation done"
} >> "$LOG" 2>&1
