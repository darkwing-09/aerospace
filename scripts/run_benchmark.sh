#!/usr/bin/env bash
# Full benchmark pipeline: document questions -> screening of every ladder -> report.
# Detached so it survives terminal/session exit. Resumable: re-running skips finished (model, question) pairs.
set -u
cd "$(dirname "$0")/.."
PY=backend/venv/bin/python
LOG=bench/results/pipeline.log
mkdir -p bench/results
{
  echo "=== $(date -Is) pipeline start"
  echo "--- step 1: document questions"
  $PY -u -m bench.build_doc_questions --per-doc 12 --model qwen3:4b
  echo "--- step 2: screening (8 questions per capability, every model in every ladder)"
  $PY -u -m bench.ladder_runner run --screen 8 --notes "screening v1"
  echo "--- step 3: report"
  $PY -u -m bench.ladder_runner report
  echo "=== $(date -Is) pipeline done"
} >> "$LOG" 2>&1
