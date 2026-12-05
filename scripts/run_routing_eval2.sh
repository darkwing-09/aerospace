#!/usr/bin/env bash
# Measure every local SLM in every agent-loop role, then write config/routing.json from the results.
#   phase 1  instructor/router  (181 labelled questions, all candidates, fast)
#   phase 2  answer model       (90 Claude-verified questions: factual/math/procedure/code/abstain)
#   phase 3  optimizer          (60 answers Claude labelled right/wrong, balanced)
# After every model: bench.route_eval pick → bench/results/routing/ROUTING.md + config/routing.json,
# and bench.eval_claude report → bench/results/claude_eval/REPORT.md.
# Run detached:  setsid nohup scripts/run_routing_eval.sh >/dev/null 2>&1 &
set -u
cd "$(dirname "$0")/.."
PY=backend/venv/bin/python
LOG=bench/results/routing/pipeline.log
IDS=bench/results/routing/answer_sample.ids
mkdir -p bench/results/routing

INSTRUCTORS="gemma3:270m qwen2.5:0.5b qwen3:0.6b gemma3:1b qwen2.5:1.5b qwen3:1.7b qwen2.5:3b llama3.2:3b phi4-mini:latest qwen3:4b-instruct-2507-q4_K_M gemma3:4b"
INSTRUCTORS_V2="qwen3:0.6b gemma3:1b qwen2.5:1.5b qwen3:1.7b qwen2.5:3b llama3.2:3b phi4-mini:latest qwen3:4b-instruct-2507-q4_K_M gemma3:4b"
ANSWERERS="qwen3:0.6b gemma3:1b qwen2.5:1.5b qwen3:1.7b qwen2.5:3b llama3.2:3b phi4-mini:latest qwen3:4b-instruct-2507-q4_K_M gemma3:4b"
OPTIMIZERS="gemma3:1b qwen3:1.7b qwen2.5:3b llama3.2:3b phi4-mini:latest qwen3:4b-instruct-2507-q4_K_M gemma3:4b"

unload() { curl -s localhost:11434/api/generate -d "{\"model\":\"$1\",\"keep_alive\":0}" >/dev/null || true; }
update() { $PY -m bench.route_eval pick >/dev/null 2>&1; $PY -m bench.eval_claude report >/dev/null 2>&1; }

{
  echo "=== $(date -Is) routing eval start"
  for M in $INSTRUCTORS; do
    echo "--- $(date -Is) instructor $M"; $PY -u -m bench.route_eval instructor --model "$M"; unload "$M"; update
  done
  for M in $INSTRUCTORS_V2; do
    echo "--- $(date -Is) instructor-v2 $M"; $PY -u -m bench.route_eval instructor --prompt v2 --model "$M"; unload "$M"; update
  done
  for M in $ANSWERERS; do
    echo "--- $(date -Is) answer $M"
    $PY -u -m bench.eval_claude answer --model "$M" --tag "route-${M//[:\/]/-}" --ids "$IDS"; unload "$M"; update
  done
  for M in $OPTIMIZERS; do
    echo "--- $(date -Is) optimizer $M"; $PY -u -m bench.route_eval optimizer --model "$M"; unload "$M"; update
  done
  echo "=== $(date -Is) routing eval done"
} >> "$LOG" 2>&1
