#!/usr/bin/env python3
"""
bench/loop_eval.py: the FULL agent loop (same steps as backend/agent_loop.run_loop) over all Claude-written
questions, with the measured routing in config/routing.json.

Per question:  relevance gate → instructor (router) → retrieval (focused context) → answer (per-task SLM,
skill) → optimizer → retry with new searches → fallback model on the last round.
Every stage is recorded: route, relevance, gold page in context (first/final round), rounds, optimizer verdicts,
models used, latency per stage; final answer scored against the verified gold (Claude reviews failures).

  python -m bench.loop_eval run --label full-v1 [--limit N] [--docs faa rp2040]
  python -m bench.loop_eval report --label full-v1
Output: bench/results/loop_eval/<label>.jsonl and <label>.md (resumable, append-only).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time
import zlib
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List

from bench import eval_claude as EC  # sets sys.path and cwd like the app

import agent_loop as AL  # noqa: E402

OUT = EC.ROOT / "bench" / "results" / "loop_eval"
OUT.mkdir(parents=True, exist_ok=True)


def relevance(doc: str, q: str) -> float | None:
    us = EC.units(doc)
    if sum(len(u["text"].strip()) for u in us) < 200 * len(us):
        return None
    qq = q[:600]
    n = max(len(set(EC._bm25._tokenize(qq))), 1)
    hits = EC._bm25._bm25_rank(us, qq, 1)
    return (hits[0][0] if hits else 0.0) / n


def extend(doc: str, pages: Dict[int, Dict[str, Any]], queries: List[str], question: str) -> Dict[int, Dict[str, Any]]:
    """Retry retrieval: add the top-3 pages for every new search query, then refocus (as the live loop does)."""
    us = EC.units(doc)
    full = {p: {**h, "full_text": h.get("full_text") or us[p - 1]["text"]} for p, h in pages.items()}
    for qtext in queries:
        for p in EC.ranked(doc, qtext, 3):
            if p not in full:
                full[p] = {"page_number": p, "full_text": us[p - 1]["text"], "headings": []}
    return AL.focus_context(full, " ".join([question] + queries))


def gold_pages(q: Dict[str, Any]) -> set:
    return set(q["pages"]) | {p for a in q.get("also", []) if a["doc"] == q["doc"] for p in a["pages"]}


async def one(q: Dict[str, Any], skills) -> Dict[str, Any]:
    qid = f"loop-{q['id']}"
    gold = gold_pages(q)
    rec: Dict[str, Any] = {"id": q["id"], "doc": q["doc"], "kind": q["kind"], "difficulty": q["difficulty"],
                           "q": q["q"], "gold": q["a"], "gold_pages": sorted(gold), "rounds": []}
    t0 = time.time()
    rel = relevance(q["doc"], q["q"])
    route = await AL.instruct(q["q"], EC.DOCS[q["doc"]].replace("_", " "), qid, relevance=rel)
    rec["route"] = {k: route.get(k) for k in ("needs_retrieval", "task", "model", "reason", "relevance")}
    rec["t_instructor"] = round(time.time() - t0, 1)
    skill_name, skill_body = AL.skill_for(route["task"], skills)
    rec["skill"] = skill_name

    pages: Dict[int, Dict[str, Any]] = {}
    if route["needs_retrieval"]:
        pages = EC.context_pages(q["doc"], q["q"])
    rec["gold_in_ctx_first"] = bool(gold & set(pages)) if gold and q["kind"] != "unanswerable" else None

    model = AL.model_for("answer", route["task"])
    feedback, used_fallback = "", False
    for rnd in range(AL.LOOP_MAX + 1):
        t = time.time()
        ans = await AL.answer(q["q"], [], route["task"], skill_body, pages, feedback, model, qid, "")
        r = {"round": rnd + 1, "model": model, "answer": ans, "t_answer": round(time.time() - t, 1),
             "pages": list(pages), "ctx_chars": sum(len(h.get("text", "")) for h in pages.values()),
             "score": EC.score(q, ans)}
        if not pages:
            rec["rounds"].append(r)
            break
        t = time.time()
        v = await AL.optimize(q["q"], ans, pages, qid)
        r["t_optimizer"] = round(time.time() - t, 1)
        r["optimizer"] = {k: v.get(k) for k in ("model", "passed", "grounded_llm", "answers_question", "unsupported",
                                                 "missing", "ungrounded_numbers", "search_queries", "parse_ok")}
        rec["rounds"].append(r)
        if v["passed"] or rnd == AL.LOOP_MAX:
            break
        pages = extend(q["doc"], pages, v["search_queries"] or v["missing"] or [q["q"]], q["q"])
        feedback = "\n".join([f"- Not supported by the pages: {c}" for c in v["unsupported"]] +
                             [f"- Not answered: {c}" for c in v["missing"]] +
                             ([f"- These numbers are not in the pages: {', '.join(v['ungrounded_numbers'])}"]
                              if v["ungrounded_numbers"] else []))
        if rnd == AL.LOOP_MAX - 1 and model != AL.FALLBACK_MODEL:
            model, used_fallback = AL.FALLBACK_MODEL, True

    first, final = rec["rounds"][0], rec["rounds"][-1]
    rec.update(first_correct=first["score"]["correct"], correct=final["score"]["correct"],
               abstained=final["score"]["abstained"], used_fallback=used_fallback, n_rounds=len(rec["rounds"]),
               optimizer_passed=(final.get("optimizer") or {}).get("passed"),
               gold_in_ctx=bool(gold & set(final["pages"])) if gold and q["kind"] != "unanswerable" else None,
               answer=final["answer"], total_s=round(time.time() - t0, 1))
    return rec


def cause_of(r: Dict[str, Any]) -> str:
    if r["correct"]:
        return "ok"
    if r.get("cause"):
        return r["cause"]
    if r["kind"] == "unanswerable":
        return "answered_unanswerable"
    if not r["route"]["needs_retrieval"]:
        return "router_skipped_retrieval"
    if not r["gold_in_ctx"]:
        return "retrieval_missed_gold_page"
    if r["abstained"]:
        return "false_abstain_with_gold_page"
    return "wrong_answer_with_gold_page"


async def run(label: str, limit: int, docs: List[str] | None) -> None:
    out = OUT / f"{label}.jsonl"
    done = {json.loads(l)["id"] for l in out.read_text().splitlines() if l.strip()} if out.exists() else set()
    qs = [q for q in EC.questions() if (not docs or q["doc"] in docs) and q["id"] not in done]
    qs.sort(key=lambda q: (zlib.crc32(q["id"].encode()) % 997, q["id"]))       # interleave docs/kinds so partial runs are fair
    if limit:
        qs = qs[:limit]
    routing = AL._routing()
    AL.Log._run[time.strftime("%Y%m%d")] = AL.Log.store().start_run(
        "loop_eval", f"claude_questions:{label}", sorted({v for v in [routing.get("instructor"), routing.get("optimizer")]
                                                         + list(routing.get("answer", {}).values()) if v}),
        notes=json.dumps(routing))
    skills = AL.load_skills()
    print(f"[{label}] {len(qs)} to do, {len(done)} done · routing {json.dumps(routing)}", flush=True)
    for i, q in enumerate(qs, 1):
        try:
            rec = await one(q, skills)
        except Exception as e:
            print(f"[{i}/{len(qs)}] ERROR {q['id']} {type(e).__name__}: {e}", flush=True)
            continue
        with out.open("a") as f:
            f.write(json.dumps(rec, default=str) + "\n")
        print(f"[{i}/{len(qs)}] {'✓' if rec['correct'] else '✗'} {rec['total_s']:6.1f}s r={rec['n_rounds']} "
              f"{rec['route']['task']:9} ctx={'Y' if rec['gold_in_ctx'] else 'N'} {q['id']:12} {q['q'][:60]}", flush=True)
        if i % 50 == 0:
            report(label, quiet=True)
    report(label, quiet=True)


def pct(a, b):
    return f"{100 * a / b:.1f}%" if b else "n/a"


def report(label: str, quiet: bool = False) -> None:
    recs = EC.load_jsonl(OUT / f"{label}.jsonl")
    if not recs:
        return
    rv = {r["id"]: r for r in EC.load_jsonl(OUT / f"{label}.review.jsonl")}
    for r in recs:
        if r["id"] in rv:
            r["auto_correct"], r["correct"] = r["correct"], rv[r["id"]]["verdict"] == "correct"
            r["cause"] = rv[r["id"]].get("cause")
    n = len(recs)
    ans = [r for r in recs if r["kind"] != "unanswerable"]
    un = [r for r in recs if r["kind"] == "unanswerable"]
    L = [f"# Full agent loop on the Claude question set: `{label}`", f"_Updated {time.strftime('%Y-%m-%d %H:%M')}_", "",
         f"{n} of {len(EC.questions())} questions done.", "",
         "| Metric | Value |", "|---|---|",
         f"| **Final answer correct** | **{pct(sum(r['correct'] for r in recs), n)}** |",
         f"| Error rate | {pct(sum(not r['correct'] for r in recs), n)} |",
         f"| First draft correct (before optimizer loop) | {pct(sum(r['first_correct'] for r in recs), n)} |",
         f"| Unanswerable correctly refused | {pct(sum(r['correct'] for r in un), len(un))} |",
         f"| Answerable but model refused | {pct(sum(r['abstained'] for r in ans), len(ans))} |",
         f"| Router sent doc question to retrieval | {pct(sum(bool(r['route']['needs_retrieval']) for r in recs), n)} |",
         f"| Gold page in context, first round | {pct(sum(bool(r['gold_in_ctx_first']) for r in ans), len(ans))} |",
         f"| Gold page in context, final round | {pct(sum(bool(r['gold_in_ctx']) for r in ans), len(ans))} |"]
    opt = [r for r in recs if r["optimizer_passed"] is not None]
    fp = sum(r["optimizer_passed"] and not r["correct"] for r in opt)
    ff = sum((not r["optimizer_passed"]) and r["correct"] for r in opt)
    looped = [r for r in recs if r["n_rounds"] > 1]
    L += [f"| Optimizer approved a wrong answer | {fp} of {len(opt)} ({pct(fp, len(opt))}) |",
          f"| Optimizer rejected a right answer | {ff} of {len(opt)} ({pct(ff, len(opt))}) |",
          f"| Went to extra rounds | {len(looped)} |",
          f"| …fixed by the loop | {sum(r['correct'] and not r['first_correct'] for r in looped)} |",
          f"| …broken by the loop | {sum(r['first_correct'] and not r['correct'] for r in looped)} |",
          f"| Used fallback model | {sum(r['used_fallback'] for r in recs)} |",
          f"| Mean / p90 seconds per question | {sum(r['total_s'] for r in recs) / n:.0f} / "
          f"{sorted(r['total_s'] for r in recs)[int(0.9 * (n - 1))]:.0f} |"]
    bad = [r for r in recs if not r["correct"]]
    cc = Counter(cause_of(r) for r in bad)
    L += ["", "## Where the errors come from", "| Root cause | n | share of errors |", "|---|---|---|"]
    L += [f"| {k} | {v} | {pct(v, len(bad))} |" for k, v in cc.most_common()]
    for key in ("doc", "kind", "difficulty"):
        g = defaultdict(list)
        for r in recs:
            g[r[key]].append(r)
        L += ["", f"## By {key}", "| " + key + " | n | correct | error rate | gold in context | mean s |",
              "|---|---|---|---|---|---|"]
        for k, rs in sorted(g.items()):
            gc = [r for r in rs if r["gold_in_ctx"] is not None]
            L.append(f"| {k} | {len(rs)} | {pct(sum(r['correct'] for r in rs), len(rs))} | "
                     f"{pct(sum(not r['correct'] for r in rs), len(rs))} | "
                     f"{pct(sum(r['gold_in_ctx'] for r in gc), len(gc))} | {sum(r['total_s'] for r in rs) / len(rs):.0f} |")
    g = defaultdict(list)
    for r in recs:
        g[(r["route"]["task"], r["rounds"][0]["model"])].append(r)
    L += ["", "## By routed task and answer model", "| task | model | n | correct |", "|---|---|---|---|"]
    L += [f"| {t} | {m} | {len(rs)} | {pct(sum(r['correct'] for r in rs), len(rs))} |" for (t, m), rs in sorted(g.items(), key=str)]
    (OUT / f"{label}.md").write_text("\n".join(L) + "\n")
    if not quiet:
        print("\n".join(L))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", choices=["run", "report"])
    ap.add_argument("--label", default="full")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--docs", nargs="*")
    a = ap.parse_args()
    if a.stage == "run":
        asyncio.run(run(a.label, a.limit, a.docs))
    else:
        report(a.label)
