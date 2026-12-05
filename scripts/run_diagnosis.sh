#!/usr/bin/env bash
# Generate verified questions from the PDFs, then put a sample through the real agent loop.
set -u
cd "$(dirname "$0")/.."
PY=backend/venv/bin/python
LOG=bench/results/diagnosis.log
{
  echo "=== $(date -Is) diagnosis start"
  echo "--- step 1: verified document questions"
  $PY -u -m bench.build_doc_questions --per-doc 6 --model qwen3:4b
  echo "--- step 2: agent-loop diagnosis"
  $PY -u -m bench.diagnose_system --per-doc 4 --unanswerable 6
  echo "=== $(date -Is) diagnosis done"
} >> "$LOG" 2>&1
