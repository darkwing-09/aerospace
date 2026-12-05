#!/usr/bin/env bash
# When the v1 instructor phase is over, stop pipeline 1 and continue with pipeline 2 (adds the v2 router
# prompt before the answer phase; finished results are reused because every stage resumes).
cd "$(dirname "$0")/.."
LOG=bench/results/routing/pipeline.log
until grep -q -- "answer qwen3:0.6b" "$LOG"; do sleep 10; done
kill -- -1840034 2>/dev/null; sleep 3
echo "--- $(date -Is) handoff: pipeline 1 stopped after instructor phase, starting pipeline 2" >> "$LOG"
exec scripts/run_routing_eval2.sh
