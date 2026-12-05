"""
bench/store.py — single source of truth for every benchmark number.

One SQLite file (bench/results/aeromind_bench.db) keeps:
  runs       one row per benchmark run (which models, which question set, git commit)
  questions  the question bank (capability, task, difficulty, gold answer, source)
  calls      one row per model call: latency, tokens, tokens/sec, RAM, raw output
  scores     one row per (call, metric): numeric score + pass/fail + scorer notes
  errors     anything that went wrong (timeouts, parse failures, crashes)
  events     free-form agent-loop events (instructor decision, optimizer verdict, loops)

All writes are append-only, so no run ever overwrites another. Safe to resume.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

DB_PATH = Path(__file__).resolve().parent / "results" / "aeromind_bench.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id        TEXT PRIMARY KEY,
    started_at    REAL NOT NULL,
    finished_at   REAL,
    kind          TEXT NOT NULL,          -- screening | full | smoke | loop
    question_set  TEXT,
    models        TEXT,                   -- JSON list
    git_commit    TEXT,
    host          TEXT,                   -- JSON hardware snapshot
    notes         TEXT
);
CREATE TABLE IF NOT EXISTS questions (
    qid           TEXT PRIMARY KEY,
    capability    TEXT NOT NULL,
    task_group    TEXT NOT NULL,
    difficulty    TEXT,
    prompt        TEXT NOT NULL,
    gold          TEXT,                   -- JSON (answer, choices, tests, ...)
    scorer        TEXT NOT NULL,
    needs_retrieval INTEGER DEFAULT 0,
    modality      TEXT DEFAULT 'text',    -- text | image | audio | video
    media_path    TEXT,
    source        TEXT,                   -- dataset id / document + page
    licence       TEXT
);
CREATE TABLE IF NOT EXISTS calls (
    call_id       TEXT PRIMARY KEY,
    run_id        TEXT NOT NULL,
    qid           TEXT,
    role          TEXT NOT NULL,          -- answer | instructor | optimizer | judge | suggester ...
    model         TEXT NOT NULL,
    started_at    REAL NOT NULL,
    latency_s     REAL,
    ttft_s        REAL,
    prompt_tokens INTEGER,
    output_tokens INTEGER,
    tokens_per_s  REAL,
    load_s        REAL,
    rss_mb        REAL,                   -- ollama process RSS after the call
    ok            INTEGER NOT NULL,
    output        TEXT,
    meta          TEXT                    -- JSON
);
CREATE TABLE IF NOT EXISTS scores (
    call_id       TEXT NOT NULL,
    metric        TEXT NOT NULL,
    value         REAL NOT NULL,          -- 0..1 unless noted
    passed        INTEGER,
    detail        TEXT,
    PRIMARY KEY (call_id, metric)
);
CREATE TABLE IF NOT EXISTS errors (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            REAL NOT NULL,
    run_id        TEXT,
    call_id       TEXT,
    model         TEXT,
    qid           TEXT,
    kind          TEXT NOT NULL,          -- timeout | http | parse | scorer | crash
    message       TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            REAL NOT NULL,
    run_id        TEXT,
    qid           TEXT,
    stage         TEXT NOT NULL,
    data          TEXT                    -- JSON
);
CREATE INDEX IF NOT EXISTS idx_calls_run   ON calls(run_id, model);
CREATE INDEX IF NOT EXISTS idx_calls_q     ON calls(qid, model, role);
CREATE INDEX IF NOT EXISTS idx_q_cap       ON questions(capability);

-- Handy views for reports
CREATE VIEW IF NOT EXISTS v_answer_scores AS
SELECT c.run_id, c.model, q.capability, q.task_group, q.difficulty, s.metric, s.value, s.passed,
       c.latency_s, c.tokens_per_s, c.output_tokens, c.rss_mb
FROM calls c JOIN questions q ON q.qid = c.qid JOIN scores s ON s.call_id = c.call_id
WHERE c.role = 'answer';

CREATE VIEW IF NOT EXISTS v_capability_summary AS
SELECT model, capability, task_group, COUNT(*) AS n,
       ROUND(AVG(value), 4) AS mean_score,
       ROUND(AVG(passed), 4) AS pass_rate,
       ROUND(AVG(latency_s), 2) AS mean_latency_s,
       ROUND(AVG(tokens_per_s), 2) AS mean_tok_s,
       ROUND(MAX(rss_mb), 0) AS peak_rss_mb
FROM v_answer_scores GROUP BY model, capability, task_group;
"""

_lock = threading.Lock()


def _git_commit() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
            cwd=Path(__file__).resolve().parent.parent, timeout=5,
        ).stdout.strip()
    except Exception:
        return ""


def ollama_rss_mb() -> Optional[float]:
    """Sum RSS of the ollama server plus its model runners (llama-server / ollama runner), in MB."""
    try:
        out = subprocess.run(["ps", "-eo", "comm=,rss="], capture_output=True, text=True, timeout=5).stdout
        vals = []
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[-1].isdigit() and ("ollama" in parts[0] or "llama" in parts[0]):
                vals.append(int(parts[-1]))
        return round(sum(vals) / 1024, 1) if vals else None
    except Exception:
        return None


class Store:
    def __init__(self, path: Path = DB_PATH):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)

    # ── runs ───────────────────────────────────────────────────
    def start_run(self, kind: str, question_set: str, models: Iterable[str],
                  host: Optional[Dict[str, Any]] = None, notes: str = "") -> str:
        run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        with _lock:
            self.conn.execute(
                "INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?)",
                (run_id, time.time(), None, kind, question_set, json.dumps(list(models)),
                 _git_commit(), json.dumps(host or {}), notes),
            )
        return run_id

    def finish_run(self, run_id: str) -> None:
        with _lock:
            self.conn.execute("UPDATE runs SET finished_at=? WHERE run_id=?", (time.time(), run_id))

    # ── questions ──────────────────────────────────────────────
    def upsert_questions(self, rows: Iterable[Dict[str, Any]]) -> int:
        n = 0
        with _lock:
            for q in rows:
                self.conn.execute(
                    """INSERT OR REPLACE INTO questions
                       (qid,capability,task_group,difficulty,prompt,gold,scorer,needs_retrieval,
                        modality,media_path,source,licence) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (q["qid"], q["capability"], q["task_group"], q.get("difficulty"), q["prompt"],
                     json.dumps(q.get("gold")), q["scorer"], int(bool(q.get("needs_retrieval"))),
                     q.get("modality", "text"), q.get("media_path"), q.get("source"), q.get("licence")),
                )
                n += 1
        return n

    # ── calls / scores / errors / events ───────────────────────
    def log_call(self, run_id: str, role: str, model: str, qid: Optional[str], started_at: float,
                 ok: bool, output: str = "", metrics: Optional[Dict[str, Any]] = None,
                 meta: Optional[Dict[str, Any]] = None) -> str:
        m = metrics or {}
        call_id = uuid.uuid4().hex
        with _lock:
            self.conn.execute(
                """INSERT INTO calls VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (call_id, run_id, qid, role, model, started_at, m.get("latency_s"), m.get("ttft_s"),
                 m.get("prompt_tokens"), m.get("output_tokens"), m.get("tokens_per_s"), m.get("load_s"),
                 m.get("rss_mb"), int(ok), output, json.dumps(meta or {})),
            )
        return call_id

    def log_score(self, call_id: str, metric: str, value: float, passed: Optional[bool] = None,
                  detail: str = "") -> None:
        with _lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO scores VALUES (?,?,?,?,?)",
                (call_id, metric, float(value), None if passed is None else int(passed), detail[:2000]),
            )

    def log_error(self, kind: str, message: str, run_id: str = None, call_id: str = None,
                  model: str = None, qid: str = None) -> None:
        with _lock:
            self.conn.execute(
                "INSERT INTO errors (ts,run_id,call_id,model,qid,kind,message) VALUES (?,?,?,?,?,?,?)",
                (time.time(), run_id, call_id, model, qid, kind, str(message)[:4000]),
            )

    def log_event(self, stage: str, data: Dict[str, Any], run_id: str = None, qid: str = None) -> None:
        with _lock:
            self.conn.execute(
                "INSERT INTO events (ts,run_id,qid,stage,data) VALUES (?,?,?,?,?)",
                (time.time(), run_id, qid, stage, json.dumps(data, default=str)),
            )

    # ── resume support ─────────────────────────────────────────
    def done_pairs(self, model: str, role: str = "answer") -> set:
        """(qid) already answered successfully by this model in ANY run — lets runs resume."""
        cur = self.conn.execute("SELECT DISTINCT qid FROM calls WHERE model=? AND role=? AND ok=1", (model, role))
        return {r[0] for r in cur.fetchall()}

    def query(self, sql: str, params: tuple = ()):
        cur = self.conn.execute(sql, params)
        cols = [d[0] for d in cur.description] if cur.description else []
        return [dict(zip(cols, r)) for r in cur.fetchall()]
