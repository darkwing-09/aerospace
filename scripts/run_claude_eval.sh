#!/usr/bin/env bash
# Put the Claude-written question sample through the answer path, one model after another (largest first),
# on the SAME questions, rebuilding bench/results/claude_eval/REPORT.md after each model.
#   scripts/run_claude_eval.sh <run-label> <model> [<model> ...]
# Example: setsid nohup scripts/run_claude_eval.sh v1 gemma3:4b qwen3:1.7b gemma3:1b >/dev/null 2>&1 &
set -u
cd "$(dirname "$0")/.."
PY=backend/venv/bin/python
LABEL=$1; shift
LOG=bench/results/claude_eval/pipeline.log
IDS=bench/results/claude_eval/sample.ids
mkdir -p bench/results/claude_eval
{
  echo "=== $(date -Is) run $LABEL start: $*"
  for M in "$@"; do
    TAG="$LABEL-${M//[:\/]/-}"
    echo "--- $(date -Is) $M → $TAG"
    if [ -f "$IDS" ]; then
      $PY -u -m bench.eval_claude answer --model "$M" --tag "$TAG" --ids "$IDS"
    else
      $PY -u -m bench.eval_claude answer --model "$M" --tag "$TAG" --per-cell 2
      cp "bench/results/claude_eval/$TAG.ids" "$IDS"
    fi
    curl -s localhost:11434/api/generate -d "{\"model\":\"$M\",\"keep_alive\":0}" >/dev/null || true
    $PY -m bench.eval_claude report > /dev/null
  done
  echo "=== $(date -Is) run $LABEL done"
} >> "$LOG" 2>&1
