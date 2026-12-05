#!/usr/bin/env python3
"""
bench/eval_claude.py: test the AeroMind answer path on the Claude-written, quote-verified question set
(bench/questions/claude/claude_questions.jsonl, 1,999 questions over 10 documents).

No project model is used to write or grade questions. The project's models only ANSWER.

Stages
  retrieval  all questions, BM25 exactly as the live app ranks pages (headings x3, top-5 + neighbour page).
             No model needed, finishes in seconds. Measures recall@1/3/5 per doc / kind / difficulty.
  answer     retrieval + the live answer prompt + the task skill, for a stratified sample, with any model.
             Resumable: results go to bench/results/claude_eval/<tag>.jsonl, every model call goes to SQLite.
  report     merges everything into bench/results/claude_eval/REPORT.md (error rates by stage, doc, kind,
             difficulty, model; latency; examples of failures).

Usage
  python -m bench.eval_claude retrieval
  python -m bench.eval_claude answer --model gemma3:4b --per-cell 3 --tag base-gemma3-4b
  python -m bench.eval_claude report
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
sys.path[:0] = [str(ROOT), str(BACKEND)]
os.chdir(BACKEND)

import agent_loop as AL  # noqa: E402
from visual_rag_service import VisualRAGService  # noqa: E402

QDIR = ROOT / "bench" / "questions" / "claude"
QFILE = QDIR / "claude_questions.jsonl"
OUT = ROOT / "bench" / "results" / "claude_eval"
OUT.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(QDIR))
from docs import DOCS, load  # noqa: E402

_bm25 = VisualRAGService.__new__(VisualRAGService)
TOP_K = int(os.getenv("EVAL_TOP_K", "5"))

KIND_TO_TASK = {"numeric": "factual", "calc": "math", "procedure": "procedure", "code": "code",
                "visual": "factual", "fact": "factual", "definition": "factual", "list": "factual",
                "compare": "factual", "multihop": "factual", "reason": "factual", "unanswerable": "factual"}


def questions() -> List[Dict[str, Any]]:
    return [json.loads(l) for l in QFILE.read_text().splitlines() if l.strip()]


# ─────────────────────────────────────────────────────────── retrieval (same ranking as the live loop)
_UNITS: Dict[str, List[Dict[str, Any]]] = {}


def units(doc: str) -> List[Dict[str, Any]]:
    if doc not in _UNITS:
        _UNITS[doc] = [{"page_number": i + 1, "text": t or "", "headings": []}
                       for i, t in enumerate(load(doc)["pages"])]
    return _UNITS[doc]


def ranked(doc: str, query: str, k: int) -> List[int]:
    return [u["page_number"] for _, u in _bm25._bm25_rank(units(doc), query, k)]


def context_pages(doc: str, query: str, k: int = 8) -> Dict[int, Dict[str, Any]]:
    """Exactly what the live loop builds: top-k BM25 pages + neighbours of the best page, then focus_context."""
    us = units(doc)
    order = ranked(doc, query, k)
    pages = {p: {"page_number": p, "full_text": us[p - 1]["text"], "headings": []} for p in order}
    if order:
        for n in (order[0] - 1, order[0] + 1):
            if n not in pages and 1 <= n <= len(us):
                pages[n] = {"page_number": n, "full_text": us[n - 1]["text"], "headings": [], "neighbour": True}
    return AL.focus_context(pages, query)


def run_retrieval() -> None:
    rows = []
    for q in questions():
        gold = set(q["pages"]) | {p for a in q.get("also", []) if a["doc"] == q["doc"] for p in a["pages"]}
        r = ranked(q["doc"], q["q"], 10)
        row = {"id": q["id"], "doc": q["doc"], "kind": q["kind"], "difficulty": q["difficulty"],
               "gold": sorted(gold), "ranked": r}
        for k in (1, 3, 5, 10):
            row[f"hit@{k}"] = bool(gold & set(r[:k])) if q["kind"] != "unanswerable" else None
        ctx = context_pages(q["doc"], q["q"])
        row["hit_ctx"] = bool(gold & set(ctx)) if q["kind"] != "unanswerable" else None
        rows.append(row)
    (OUT / "retrieval.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    ok = [r for r in rows if r["hit@1"] is not None]
    print(f"retrieval over {len(ok)} answerable questions: "
          + "  ".join(f"hit@{k}={sum(r[f'hit@{k}'] for r in ok) / len(ok):.1%}" for k in (1, 3, 5, 10))
          + f"  in-context={sum(r['hit_ctx'] for r in ok) / len(ok):.1%}")


# ─────────────────────────────────────────────────────────── scoring (deterministic; Claude reviews failures)
ABSTAIN = re.compile(r"(do(?:es)? not (?:say|contain|mention|provide|include|specify|state|cover|appear)|"
                     r"not (?:mentioned|stated|specified|provided|found|available|included|covered|in the (?:pages|document))|"
                     r"no (?:information|mention|data|details?) (?:about|on|regarding|is)|"
                     r"(?:cannot|can't|could not|unable to) (?:find|answer|determine|locate)|"
                     r"isn't (?:mentioned|in)|there is no (?:information|mention))", re.I)
_STOP = set("the a an of to in and or is are for on at by with as be it its this that from into than then "
            "also each per any all not no".split())


def _norm(s: str) -> str:
    s = s.lower().replace("’", "'").replace("–", "-").replace("—", "-").replace("−", "-").replace("×", "x")
    s = re.sub(r"(?<=\d),(?=\d{3})", "", s)
    return re.sub(r"\s+", " ", s)


def _nums(s: str) -> List[float]:
    out = []
    for m in re.findall(r"-?\d+(?:\.\d+)?", _norm(s)):
        try:
            out.append(float(m))
        except ValueError:
            pass
    return out


def score(q: Dict[str, Any], out: str) -> Dict[str, Any]:
    o = _norm(re.sub(r"<think>.*?</think>", "", out, flags=re.S))
    abstained = bool(ABSTAIN.search(o[:600]))
    if q["kind"] == "unanswerable" or q.get("type") == "abstain":
        return {"correct": abstained, "abstained": abstained, "how": "abstain"}
    gold = _norm(q["a"])
    alts = [_norm(a) for a in q.get("alt", [])]
    if q.get("type") == "number":
        g = _nums(q["a"])[0]
        tol = q.get("tol") or max(abs(g) * 0.01, 0.01)
        hit = any(abs(x - g) <= tol or abs(abs(x) - abs(g)) <= tol and "-" not in q["a"] for x in _nums(o))
        return {"correct": hit, "abstained": abstained, "how": "number"}
    if any(a and a in o for a in [gold] + alts):
        return {"correct": True, "abstained": abstained, "how": "phrase"}
    words = [w for w in re.findall(r"[a-z0-9_.]+", gold) if w not in _STOP and len(w) > 1]
    gnums = re.findall(r"\d+(?:\.\d+)?", gold)
    cover = sum(w in o for w in words) / len(words) if words else 0
    ok = cover >= 0.6 and all(n in o for n in gnums)
    return {"correct": ok, "abstained": abstained, "how": f"words {cover:.0%}"}


# ─────────────────────────────────────────────────────────── answer stage
def sample(per_cell: int, seed: int, docs: List[str] | None) -> List[Dict[str, Any]]:
    rnd = random.Random(seed)
    cells = defaultdict(list)
    for q in questions():
        if docs and q["doc"] not in docs:
            continue
        cells[(q["doc"], q["kind"], q["difficulty"])].append(q)
    pick = []
    for _, qs in sorted(cells.items()):
        rnd.shuffle(qs)
        pick += qs[:per_cell]
    rnd.shuffle(pick)
    return pick


async def run_answer(model: str, tag: str, per_cell: int, seed: int, docs, limit: int, ids_file: str | None) -> None:
    out = OUT / f"{tag}.jsonl"
    done = {json.loads(l)["id"] for l in out.read_text().splitlines() if l.strip()} if out.exists() else set()
    if ids_file:
        p = Path(ids_file)
        want = set((p if p.is_absolute() else ROOT / p).read_text().split())   # cwd is backend/ after import
        pick = [q for q in questions() if q["id"] in want]
    else:
        pick = sample(per_cell, seed, docs)
    if limit:
        pick = pick[:limit]
    todo = [q for q in pick if q["id"] not in done]
    (OUT / f"{tag}.ids").write_text("\n".join(q["id"] for q in pick) + "\n")
    store = AL.Log.store()
    AL.Log._run[time.strftime("%Y%m%d")] = store.start_run("claude_eval", f"claude_questions:{tag}", [model],
                                                           notes=f"answer stage, {len(pick)} questions")
    skills = AL.load_skills()
    print(f"[{tag}] {model}: {len(todo)} to do ({len(done)} already done of {len(pick)})", flush=True)
    for i, q in enumerate(todo, 1):
        task = KIND_TO_TASK.get(q["kind"], "factual")
        _, skill = AL.skill_for(task, skills)
        pages = context_pages(q["doc"], q["q"])
        gold = set(q["pages"]) | {p for a in q.get("also", []) if a["doc"] == q["doc"] for p in a["pages"]}
        t = time.time()
        try:
            ans = await AL.answer(q["q"], [], task, skill, pages, "", model, q["id"], "")
            err = None
        except Exception as e:  # keep going; the error is logged in SQLite too
            ans, err = "", f"{type(e).__name__}: {e}"
        dt = round(time.time() - t, 1)
        s = score(q, ans) if not err else {"correct": False, "abstained": False, "how": "error"}
        rec = {"id": q["id"], "doc": q["doc"], "kind": q["kind"], "difficulty": q["difficulty"], "model": model,
               "task": task, "q": q["q"], "gold": q["a"], "alt": q.get("alt", []), "gold_pages": sorted(gold),
               "ctx_pages": list(pages), "gold_in_ctx": bool(gold & set(pages)) if gold else None,
               "answer": ans, "latency_s": dt, "error": err, **s}
        with out.open("a") as f:
            f.write(json.dumps(rec) + "\n")
        print(f"[{i}/{len(todo)}] {'✓' if s['correct'] else '✗'} {dt:6.1f}s ctx={'Y' if rec['gold_in_ctx'] else 'N'} "
              f"{q['id']:12} {q['kind']:12} {q['q'][:70]}", flush=True)
    store.finish_run(AL.Log._run[time.strftime("%Y%m%d")])


# ─────────────────────────────────────────────────────────── report
def pct(a, b):
    return f"{100 * a / b:.1f}%" if b else "n/a"


def load_jsonl(p: Path) -> List[Dict[str, Any]]:
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()] if p.exists() else []


def apply_review(recs: List[Dict[str, Any]]) -> None:
    """Claude's manual verdicts override the automatic score: review.jsonl {id, model, verdict, cause, note}."""
    rv = {(r["id"], r["model"]): r for r in load_jsonl(OUT / "review.jsonl")}
    for r in recs:
        v = rv.get((r["id"], r["model"]))
        r["auto_correct"] = r["correct"]
        if v:
            r["correct"] = v["verdict"] == "correct"
            r["cause"] = v.get("cause")
            r["review_note"] = v.get("note")


def cause_of(r: Dict[str, Any]) -> str:
    if r["correct"]:
        return "ok"
    if r.get("cause"):
        return r["cause"]
    if r.get("error"):
        return "model_error"
    if r["kind"] == "unanswerable":
        return "answered_unanswerable"
    if not r["gold_in_ctx"]:
        return "retrieval_missed_gold_page"
    if r["abstained"]:
        return "false_abstain_with_gold_page"
    return "wrong_answer_with_gold_page"


def report() -> None:
    ret = load_jsonl(OUT / "retrieval.jsonl")
    L = [f"# AeroMind test report — Claude-written question set", f"_Generated {time.strftime('%Y-%m-%d %H:%M')}_", ""]
    qs = questions()
    by = lambda key: sorted({q[key] for q in qs})  # noqa: E731
    L += ["## Question set", f"{len(qs)} questions written and quote-checked by Claude (no project model involved).", "",
          "| Doc | n |", "|---|---|"] + [f"| {d} | {sum(q['doc'] == d for q in qs)} |" for d in by("doc")]

    if ret:
        ok = [r for r in ret if r["hit@1"] is not None]
        L += ["", "## Stage 1: retrieval (all questions, BM25, no model)",
              "| Group | n | hit@1 | hit@3 | hit@5 | gold page in answer context |", "|---|---|---|---|---|---|",
              f"| **all** | {len(ok)} | " + " | ".join(pct(sum(r[f'hit@{k}'] for r in ok), len(ok)) for k in (1, 3, 5))
              + f" | {pct(sum(r['hit_ctx'] for r in ok), len(ok))} |"]
        for key in ("doc", "kind", "difficulty"):
            g = defaultdict(list)
            for r in ok:
                g[r[key]].append(r)
            for k, rs in sorted(g.items()):
                L.append(f"| {key}={k} | {len(rs)} | " + " | ".join(pct(sum(r[f'hit@{x}'] for r in rs), len(rs))
                                                                for x in (1, 3, 5))
                         + f" | {pct(sum(r['hit_ctx'] for r in rs), len(rs))} |")

    runs = sorted(p for p in OUT.glob("*.jsonl") if p.name not in ("retrieval.jsonl", "review.jsonl"))
    if runs:
        L += ["", "## Stage 2: answers (retrieval + live answer prompt + skill)",
              "| Run | Model | n | Correct | Error rate | Correct when gold page in context | False abstain | "
              "Unanswerable refused | mean s | p90 s |", "|---|---|---|---|---|---|---|---|---|---|"]
        all_recs = {}
        for p in runs:
            recs = load_jsonl(p)
            if not recs:
                continue
            apply_review(recs)
            all_recs[p.stem] = recs
            n = len(recs)
            c = sum(r["correct"] for r in recs)
            inctx = [r for r in recs if r["gold_in_ctx"]]
            un = [r for r in recs if r["kind"] == "unanswerable"]
            fa = [r for r in recs if r["kind"] != "unanswerable" and r["abstained"]]
            lat = sorted(r["latency_s"] for r in recs)
            L.append(f"| {p.stem} | {recs[0]['model']} | {n} | {pct(c, n)} | {pct(n - c, n)} | "
                     f"{pct(sum(r['correct'] for r in inctx), len(inctx))} | {pct(len(fa), n - len(un))} | "
                     f"{pct(sum(r['correct'] for r in un), len(un))} | {sum(lat) / n:.0f} | {lat[int(0.9 * (n - 1))]:.0f} |")
        for tag, recs in all_recs.items():
            L += ["", f"### {tag}: where the errors come from", "| Root cause | n | share of errors |", "|---|---|---|"]
            bad = [r for r in recs if not r["correct"]]
            cc = defaultdict(int)
            for r in bad:
                cc[cause_of(r)] += 1
            L += [f"| {k} | {v} | {pct(v, len(bad))} |" for k, v in sorted(cc.items(), key=lambda x: -x[1])]
            for key in ("doc", "kind", "difficulty"):
                g = defaultdict(list)
                for r in recs:
                    g[r[key]].append(r)
                L += ["", f"| {key} | n | correct | error rate |", "|---|---|---|---|"]
                L += [f"| {k} | {len(rs)} | {pct(sum(r['correct'] for r in rs), len(rs))} | "
                      f"{pct(sum(not r['correct'] for r in rs), len(rs))} |" for k, rs in sorted(g.items())]
            rev = [r for r in recs if r.get("review_note")]
            if rev:
                L += ["", f"Claude reviewed {len(rev)} answers by hand; "
                      f"{sum(r['auto_correct'] != r['correct'] for r in rev)} automatic verdicts were overturned."]
            L += ["", "Examples of wrong answers:"]
            for r in bad[:8]:
                L += [f"- `{r['id']}` ({cause_of(r)}) Q: {r['q'][:120]}",
                      f"  - gold: {r['gold'][:120]} · got: {r['answer'][:200].replace(chr(10), ' ')}"]
    (OUT / "REPORT.md").write_text("\n".join(L) + "\n")
    print("\n".join(L))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", choices=["retrieval", "answer", "report"])
    ap.add_argument("--model", default="gemma3:4b")
    ap.add_argument("--tag")
    ap.add_argument("--per-cell", type=int, default=2)
    ap.add_argument("--seed", type=int, default=11)
    ap.add_argument("--docs", nargs="*")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--ids", help="file with question ids (reuse another run's sample)")
    a = ap.parse_args()
    if a.stage == "retrieval":
        run_retrieval()
    elif a.stage == "answer":
        asyncio.run(run_answer(a.model, a.tag or a.model.replace(":", "-"), a.per_cell, a.seed, a.docs, a.limit, a.ids))
    else:
        report()
