#!/usr/bin/env python3
"""
bench/diagnose_system.py — put document questions through the REAL agent loop and find where it lags.

Uses backend/agent_loop.py stage functions (Instructor, skills, answer writer, Optimizer, retry loop,
fallback) with the same BM25 + neighbouring-page retrieval as the live app, over the benchmark PDFs.

For every question it records, per stage:
  instructor   routed to retrieval? which task/skill?               (doc questions should need retrieval)
  retrieval    did the gold page(s) come back? (recall, per round)
  answer       correct? strict = gold phrase present; lenient = gold numbers / most gold words present
  optimizer    verdict vs. actual correctness  → false pass (wrong answer approved) / false fail
  loop         did extra rounds / the fallback model fix a wrong first draft?
  latency      seconds per stage
and assigns ONE root cause to each wrong final answer.

Output: bench/results/diagnosis_<timestamp>.json and .md (also printed).

Usage: python -m bench.diagnose_system --per-doc 4 --unanswerable 6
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
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
sys.path[:0] = [str(ROOT), str(BACKEND)]
os.chdir(BACKEND)  # config.py resolves .env and data paths relative to backend/

import agent_loop as AL  # noqa: E402
from visual_rag_service import VisualRAGService  # noqa: E402
from bench.ladder_runner import _corpus  # noqa: E402
from bench.scorers import score_contains, strip_think  # noqa: E402

RESULTS = ROOT / "bench" / "results"
_bm25 = VisualRAGService.__new__(VisualRAGService)


# ─────────────────────────────────────────────────────────── retrieval (same logic as the live loop)
def retrieve(doc_file: str, queries: List[str], have: Dict[int, Dict[str, Any]], max_pages: int) -> Dict[int, Dict[str, Any]]:
    units = _corpus(doc_file)
    pages = dict(have)
    for q in queries:
        if len(pages) >= max_pages:
            break
        for _, u in _bm25._bm25_rank(units, q, 3):
            if u["page_number"] not in pages and len(pages) < max_pages:
                pages[u["page_number"]] = {"page_number": u["page_number"], "text": u["text"][:2500], "headings": []}
    if pages:
        top = next(iter(pages))
        for n in (top - 1, top + 1):
            if n not in pages and 1 <= n <= len(units):
                pages[n] = {"page_number": n, "text": units[n - 1]["text"][:2500], "headings": [], "neighbour": True}
    return pages


# ─────────────────────────────────────────────────────────── correctness
_STOP = {"the", "a", "an", "of", "to", "in", "and", "or", "is", "are", "for", "on", "at", "by", "with", "as"}


def correctness(output: str, gold: Dict[str, Any]) -> Dict[str, bool]:
    strict = score_contains(output, gold)[1]
    if not gold.get("answers"):                         # unanswerable → abstention is the only right answer
        return {"strict": strict, "lenient": strict}
    out = strip_think(output).lower()
    g = gold["answers"][0].lower()
    nums = re.findall(r"\d+(?:\.\d+)?", g)
    words = [w for w in re.findall(r"[a-z]+", g) if w not in _STOP and len(w) > 2]
    if nums:
        lenient = all(n in out for n in nums)
    else:
        lenient = bool(words) and sum(w in out for w in words) / len(words) >= 0.6
    return {"strict": strict, "lenient": strict or lenient}


# ─────────────────────────────────────────────────────────── one question through the loop
async def diagnose_one(qq: Dict[str, Any], skills) -> Dict[str, Any]:
    gold = qq["gold"]
    doc_file = gold["doc"]
    doc_name = Path(doc_file).stem.replace("_", " ")
    question = qq["prompt"].split("\n\n")[0]
    gold_pages = set(gold.get("pages") or [])
    qid = f"diag-{qq['qid']}"
    rec: Dict[str, Any] = {"qid": qq["qid"], "doc": doc_file, "kind": qq.get("meta", {}).get("kind"),
                           "difficulty": qq.get("difficulty"), "question": question, "gold": gold.get("answers"),
                           "gold_pages": sorted(gold_pages), "stages": {}, "rounds": []}

    t = time.time()
    route = await AL.instruct(question, doc_name, qid)
    rec["stages"]["instructor"] = {**route, "s": round(time.time() - t, 1)}
    skill_name, skill_body = AL.skill_for(route["task"], skills)
    rec["skill"] = skill_name

    pages: Dict[int, Dict[str, Any]] = {}
    if route["needs_retrieval"]:
        t = time.time()
        pages = retrieve(doc_file, [question], {}, 5)
        rec["stages"]["retrieval"] = {"pages": list(pages), "s": round(time.time() - t, 2),
                                      "recall": (len(gold_pages & set(pages)) / len(gold_pages)) if gold_pages else None}

    model = AL.model_for("answer", route["task"])
    feedback, used_fallback = "", False
    for rnd in range(AL.LOOP_MAX + 1):
        t = time.time()
        ans = await AL.answer(question, [], route["task"], skill_body, pages, feedback, model, qid, "")
        t_ans = round(time.time() - t, 1)
        corr = correctness(ans, gold)
        r = {"round": rnd + 1, "model": model, "answer": ans, "answer_s": t_ans, "correct": corr,
             "pages": list(pages),
             "recall": (len(gold_pages & set(pages)) / len(gold_pages)) if gold_pages and pages else None}
        if not pages:
            r["optimizer"] = None
            rec["rounds"].append(r)
            break
        t = time.time()
        v = await AL.optimize(question, ans, pages, qid)
        r["optimizer"] = {k: v[k] for k in ("passed", "grounded_llm", "answers_question", "unsupported", "missing",
                                             "ungrounded_numbers", "search_queries", "parse_ok")}
        r["optimizer_s"] = round(time.time() - t, 1)
        rec["rounds"].append(r)
        if v["passed"] or rnd == AL.LOOP_MAX:
            break
        pages = retrieve(doc_file, v["search_queries"] or v["missing"] or [question], pages, 6)
        feedback = "\n".join([f"- Not supported by the pages: {c}" for c in v["unsupported"]] +
                             [f"- Not answered: {c}" for c in v["missing"]] +
                             ([f"- These numbers are not in the pages: {', '.join(v['ungrounded_numbers'])}"]
                              if v["ungrounded_numbers"] else []))
        if rnd == AL.LOOP_MAX - 1 and model != AL.FALLBACK_MODEL:
            model, used_fallback = AL.FALLBACK_MODEL, True

    first, final = rec["rounds"][0], rec["rounds"][-1]
    rec["used_fallback"] = used_fallback
    rec["final_correct"] = final["correct"]["lenient"]
    rec["first_correct"] = first["correct"]["lenient"]
    rec["optimizer_final_passed"] = (final["optimizer"] or {}).get("passed")
    rec["total_s"] = round(rec["stages"]["instructor"]["s"] + sum(r["answer_s"] + r.get("optimizer_s", 0)
                                                                  for r in rec["rounds"]), 1)
    # root cause for wrong final answers
    unans = not gold.get("answers")
    if rec["final_correct"]:
        cause = "ok"
    elif not route["needs_retrieval"]:
        cause = "instructor_skipped_retrieval"
    elif unans:
        cause = "answered_unanswerable"
    elif final["recall"] is not None and final["recall"] < 1.0:
        cause = "retrieval_missed_gold_page"
    else:
        cause = "answer_wrong_with_gold_page"
    rec["root_cause"] = cause
    if not rec["final_correct"] and rec["optimizer_final_passed"]:
        rec["optimizer_false_pass"] = True
    return rec


# ─────────────────────────────────────────────────────────── report
def pct(a, b):
    return f"{(100 * a / b):.0f}%" if b else "—"


def summarize(recs: List[Dict[str, Any]]) -> str:
    n = len(recs)
    ans = [r for r in recs if r["gold"]]
    un = [r for r in recs if not r["gold"]]
    L = [f"# AeroMind system diagnosis — {time.strftime('%Y-%m-%d %H:%M')}", "",
         f"Questions: {n} ({len(ans)} answerable, {len(un)} unanswerable) · answer model: "
         f"{AL.model_for('answer', 'factual')} · fallback: {AL.FALLBACK_MODEL} · max extra rounds: {AL.LOOP_MAX}", ""]

    L += ["## Overall", "| Metric | Value |", "|---|---|",
          f"| Final answer correct (lenient) | {pct(sum(r['final_correct'] for r in recs), n)} |",
          f"| Final answer correct (strict phrase match) | {pct(sum(r['rounds'][-1]['correct']['strict'] for r in recs), n)} |",
          f"| First draft correct | {pct(sum(r['first_correct'] for r in recs), n)} |",
          f"| Unanswerable correctly refused | {pct(sum(r['final_correct'] for r in un), len(un))} |"]

    routed = [r for r in recs if r["stages"]["instructor"]["needs_retrieval"]]
    L += [f"| Instructor sent doc question to retrieval | {pct(len(routed), n)} |"]
    rec_first = [r["stages"]["retrieval"]["recall"] for r in ans if "retrieval" in r["stages"]
                 and r["stages"]["retrieval"]["recall"] is not None]
    rec_final = [r["rounds"][-1]["recall"] for r in ans if r["rounds"][-1]["recall"] is not None]
    L += [f"| Retrieval found gold page(s), first search | {pct(sum(x == 1.0 for x in rec_first), len(rec_first))} |",
          f"| Retrieval found gold page(s), after loop | {pct(sum(x == 1.0 for x in rec_final), len(rec_final))} |"]

    opt = [r for r in recs if r["rounds"][-1].get("optimizer")]
    fp = [r for r in opt if r["rounds"][-1]["optimizer"]["passed"] and not r["final_correct"]]
    ff = [r for r in opt if not r["rounds"][-1]["optimizer"]["passed"] and r["final_correct"]]
    L += [f"| Optimizer approved a WRONG answer (false pass) | {len(fp)} of {len(opt)} |",
          f"| Optimizer rejected a RIGHT answer (false fail) | {len(ff)} of {len(opt)} |"]
    looped = [r for r in recs if len(r["rounds"]) > 1]
    fixed = [r for r in looped if not r["first_correct"] and r["final_correct"]]
    broke = [r for r in looped if r["first_correct"] and not r["final_correct"]]
    L += [f"| Questions that went to extra rounds | {len(looped)} |",
          f"| …fixed by the loop | {len(fixed)} |", f"| …made worse by the loop | {len(broke)} |",
          f"| Used fallback model | {sum(r['used_fallback'] for r in recs)} |"]

    causes = Counter(r["root_cause"] for r in recs if r["root_cause"] != "ok")
    L += ["", "## Where wrong answers come from (root cause)", "| Cause | Count |", "|---|---|"]
    L += [f"| {c} | {k} |" for c, k in causes.most_common()] or ["| none | 0 |"]

    for key, title in (("kind", "By question type"), ("doc", "By document")):
        g = defaultdict(list)
        for r in recs:
            g[r[key]].append(r)
        L += ["", f"## {title}", "| Group | n | Correct | Gold page found |", "|---|---|---|---|"]
        for k, rs in sorted(g.items(), key=lambda x: str(x[0])):
            rr = [r["rounds"][-1]["recall"] for r in rs if r["rounds"][-1]["recall"] is not None]
            L.append(f"| {k} | {len(rs)} | {pct(sum(r['final_correct'] for r in rs), len(rs))} | "
                     f"{pct(sum(x == 1.0 for x in rr), len(rr))} |")

    stage = defaultdict(list)
    for r in recs:
        stage["instructor"].append(r["stages"]["instructor"]["s"])
        for x in r["rounds"]:
            stage["answer"].append(x["answer_s"])
            if x.get("optimizer_s"):
                stage["optimizer"].append(x["optimizer_s"])
        stage["total per question"].append(r["total_s"])
    L += ["", "## Latency (seconds)", "| Stage | mean | max |", "|---|---|---|"]
    L += [f"| {k} | {sum(v) / len(v):.1f} | {max(v):.1f} |" for k, v in stage.items() if v]

    bad = [r for r in recs if not r["final_correct"]][:12]
    if bad:
        L += ["", "## Wrong answers (examples)"]
        for r in bad:
            L += [f"- **{r['root_cause']}** · {r['doc']} · {r['kind']} · gold p{r['gold_pages']} · "
                  f"retrieved {r['rounds'][-1]['pages']}",
                  f"  - Q: {r['question'][:160]}", f"  - Gold: {r['gold']}",
                  f"  - Got: {strip_think(r['rounds'][-1]['answer'])[:220].replace(chr(10), ' ')}"]
    return "\n".join(L)


async def main(per_doc: int, n_unans: int, seed: int) -> None:
    bank = [json.loads(l) for l in (ROOT / "bench" / "questions" / "bank.jsonl").read_text().splitlines() if l.strip()]
    docs_q = [q for q in bank if q["task_group"] == "documents"]
    if not docs_q:
        sys.exit("No document questions in the bank — run bench.build_doc_questions first.")
    rnd = random.Random(seed)
    by_doc = defaultdict(list)
    for q in docs_q:
        if q["gold"].get("answers"):
            by_doc[q["gold"]["doc"]].append(q)
    pick = []
    for d, qs in sorted(by_doc.items()):
        by_kind = defaultdict(list)
        for q in qs:
            by_kind[q.get("meta", {}).get("kind")].append(q)
        chosen = []
        while len(chosen) < per_doc and any(by_kind.values()):       # round-robin over question types
            for k in list(by_kind):
                if by_kind[k] and len(chosen) < per_doc:
                    chosen.append(by_kind[k].pop(rnd.randrange(len(by_kind[k]))))
        pick += chosen
    unans = [q for q in docs_q if not q["gold"].get("answers")]
    pick += rnd.sample(unans, min(n_unans, len(unans)))
    print(f"Diagnosing {len(pick)} questions through the agent loop…", flush=True)

    skills = AL.load_skills()
    ts = time.strftime("%Y%m%d-%H%M")
    out_json = RESULTS / f"diagnosis_{ts}.json"
    recs = []
    for i, q in enumerate(pick, 1):
        try:
            r = await diagnose_one(q, skills)
        except Exception as e:
            print(f"[{i}/{len(pick)}] ERROR {type(e).__name__}: {e}", flush=True)
            continue
        recs.append(r)
        out_json.write_text(json.dumps(recs, indent=2, default=str))
        print(f"[{i}/{len(pick)}] {'✓' if r['final_correct'] else '✗'} {r['root_cause']:28} "
              f"rounds={len(r['rounds'])} {r['total_s']:6.1f}s  {r['doc'][:30]} · {r['question'][:60]}", flush=True)
    md = summarize(recs)
    (RESULTS / f"diagnosis_{ts}.md").write_text(md)
    print("\n" + md, flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-doc", type=int, default=4)
    ap.add_argument("--unanswerable", type=int, default=6)
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()
    asyncio.run(main(a.per_doc, a.unanswerable, a.seed))
