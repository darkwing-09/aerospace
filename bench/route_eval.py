#!/usr/bin/env python3
"""
bench/route_eval.py: choose the model for every role of the agent loop from measurements, not defaults.

  build       make the labelled sets (once): instructor set (doc + general questions with gold route/task)
              and the per-task answer sample (questions whose gold page reaches the context).
  instructor  --model M   route every instructor-set question with M; logs JSON validity, retrieval
              decision, task choice, latency.               → bench/results/routing/instructor-<M>.jsonl
  answer      (uses bench.eval_claude answer --ids ...)     → bench/results/claude_eval/route-<M>.jsonl
  optimizer   --model M   judge answers Claude has labelled right/wrong. → routing/optimizer-<M>.jsonl
  pick        rank models per role and per task, pick the smallest model within the tolerance of the best,
              write config/routing.json (read by agent_loop.model_for) and bench/results/routing/ROUTING.md.

Question labels come from Claude's question set and the public bank; no project model labels anything.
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
sys.path[:0] = [str(ROOT), str(ROOT / "backend")]
os.chdir(ROOT / "backend")

import agent_loop as AL  # noqa: E402
from bench import eval_claude as EC  # noqa: E402

RD = ROOT / "bench" / "results" / "routing"
RD.mkdir(parents=True, exist_ok=True)
ROUTING = ROOT / "config" / "routing.json"

# Acceptable instructor tasks for each question kind (a numeric fact lookup is still "factual").
OK_TASKS = {"fact": {"factual"}, "definition": {"factual"}, "list": {"factual", "summary"},
            "compare": {"factual"}, "multihop": {"factual"}, "reason": {"factual"},
            "numeric": {"factual", "table"}, "calc": {"math"}, "procedure": {"procedure", "factual"},
            "code": {"code", "factual"}, "visual": {"visual", "table", "factual"},
            "unanswerable": {"factual"}}
GENERAL = {"General Knowledge": {"general", "factual"}, "Mathematical Reasoning": {"math"},
           "Code Generation": {"code"}, "Text Summarization": {"summary"}}
GREETINGS = ["hi", "hello there", "thanks, that helps!", "good morning", "who are you?"]
ANSWER_TASKS = {"factual": ["fact", "definition", "list", "compare", "multihop", "reason", "numeric"],
                "math": ["calc"], "procedure": ["procedure"], "code": ["code"], "abstain": ["unanswerable"]}
PER_TASK = {"factual": 28, "math": 20, "procedure": 16, "code": 16, "abstain": 10}


def jl(p: Path) -> List[Dict[str, Any]]:
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()] if p.exists() else []


def doc_name(key: str) -> str:
    return EC.DOCS[key].replace("_", " ")


# ─────────────────────────────────────────────────────────── build labelled sets
def build(seed: int) -> None:
    rnd = random.Random(seed)
    qs = EC.questions()
    ret = {r["id"]: r for r in jl(EC.OUT / "retrieval.jsonl")}
    by_kind = defaultdict(list)
    for q in qs:
        by_kind[q["kind"]].append(q)
    inst = []
    for kind, lst in sorted(by_kind.items()):
        for q in rnd.sample(lst, min(10, len(lst))):
            inst.append({"id": q["id"], "q": q["q"], "doc": doc_name(q["doc"]), "needs_retrieval": True,
                         "ok_tasks": sorted(OK_TASKS[kind]), "group": f"doc:{kind}"})
    bank = [json.loads(l) for l in (ROOT / "bench" / "questions" / "bank.jsonl").read_text().splitlines()]
    docs = list(EC.DOCS)
    for cap, ok in GENERAL.items():
        lst = [b for b in bank if b["capability"] == cap]
        for b in rnd.sample(lst, min(14, len(lst))):
            inst.append({"id": b["qid"], "q": b["prompt"][:1500], "doc": doc_name(rnd.choice(docs)),
                         "needs_retrieval": False, "ok_tasks": sorted(ok), "group": f"general:{cap}"})
    for i, g in enumerate(GREETINGS):
        inst.append({"id": f"greet-{i}", "q": g, "doc": doc_name(rnd.choice(docs)), "needs_retrieval": False,
                     "ok_tasks": ["general"], "group": "general:greeting"})
    (RD / "instructor_set.jsonl").write_text("\n".join(json.dumps(x) for x in inst) + "\n")

    pick = []
    for task, kinds in ANSWER_TASKS.items():
        pool = [q for q in qs if q["kind"] in kinds and
                (task == "abstain" or (ret.get(q["id"], {}).get("hit_ctx")))]
        rnd.shuffle(pool)
        # spread over documents so one manual does not dominate
        by_doc = defaultdict(list)
        for q in pool:
            by_doc[q["doc"]].append(q)
        chosen = []
        while len(chosen) < PER_TASK[task] and any(by_doc.values()):
            for d in sorted(by_doc):
                if by_doc[d] and len(chosen) < PER_TASK[task]:
                    chosen.append(by_doc[d].pop())
        pick += chosen
    (RD / "answer_sample.ids").write_text("\n".join(q["id"] for q in pick) + "\n")
    print(f"instructor set: {len(inst)}  answer sample: {len(pick)}")


# ─────────────────────────────────────────────────────────── instructor
async def run_instructor(model: str, prompt: str = "v1") -> None:
    sfx = "" if prompt == "v1" else f"@{prompt}"
    out = RD / f"instructor-{model.replace(':', '-').replace('/', '-')}{sfx}.jsonl"
    template = AL.INSTRUCTOR_PROMPT_V2 if prompt == "v2" else AL.INSTRUCTOR_PROMPT
    done = {r["id"] for r in jl(out)}
    items = [x for x in jl(RD / "instructor_set.jsonl") if x["id"] not in done]
    AL.Log._run[time.strftime("%Y%m%d")] = AL.Log.store().start_run("route_eval", "instructor", [model])
    print(f"[instructor] {model}: {len(items)} to do", flush=True)
    for i, x in enumerate(items, 1):
        t = time.time()
        rule = AL.pre_route(x["q"]) if prompt == "v2" else None
        try:
            raw = json.dumps(rule) if rule else await AL.call_model(model, [{"role": "user", "content": template.format(
                doc=x["doc"], tasks=", ".join(AL.TASKS), q=x["q"])}], role="instructor", qid=x["id"],
                json_mode=True, num_predict=120)
            err = None
        except Exception as e:
            raw, err = "", f"{type(e).__name__}: {e}"
        d = AL.parse_json(raw)
        task = d.get("task") if d.get("task") in AL.TASKS else None
        nr = d.get("needs_retrieval") if isinstance(d.get("needs_retrieval"), bool) else None
        if task == "general":
            nr = False if nr is not None else nr
        rec = {**x, "model": model + sfx, "raw": raw[:300], "rule": bool(rule), "error": err, "parse_ok": task is not None and nr is not None,
               "pred_nr": nr, "pred_task": task, "latency_s": round(time.time() - t, 2)}
        rec["nr_ok"] = nr == x["needs_retrieval"]
        rec["task_ok"] = task in x["ok_tasks"]
        rec["route_ok"] = rec["nr_ok"] and rec["task_ok"]
        with out.open("a") as f:
            f.write(json.dumps(rec) + "\n")
        print(f"[{i}/{len(items)}] {'✓' if rec['route_ok'] else '✗'} {rec['latency_s']:5.1f}s {x['group']:28} "
              f"nr={nr} task={task}", flush=True)


# ─────────────────────────────────────────────────────────── optimizer
def optimizer_items(n_each: int = 30, seed: int = 5) -> List[Dict[str, Any]]:
    """Balanced right/wrong answers, labelled by the deterministic scorer + Claude's manual review."""
    rnd = random.Random(seed)
    recs = []
    for p in sorted(EC.OUT.glob("route-*.jsonl")):
        recs += jl(p)
    EC.apply_review(recs)
    recs = [r for r in recs if r["answer"] and not r.get("error") and r["kind"] != "unanswerable"]
    good = [r for r in recs if r["correct"]]
    bad = [r for r in recs if not r["correct"]]
    rnd.shuffle(good)
    rnd.shuffle(bad)
    seen, items = set(), []
    for pool in (bad, good):
        k = 0
        for r in pool:
            if (r["id"], r["model"]) in seen or k >= n_each:
                continue
            seen.add((r["id"], r["model"]))
            items.append(r)
            k += 1
    return items


async def run_optimizer(model: str) -> None:
    items_file = RD / "optimizer_set.jsonl"
    if not items_file.exists():
        items_file.write_text("\n".join(json.dumps(r) for r in optimizer_items()) + "\n")
    out = RD / f"optimizer-{model.replace(':', '-').replace('/', '-')}.jsonl"
    done = {(r["id"], r["answer_model"]) for r in jl(out)}
    items = [r for r in jl(items_file) if (r["id"], r["model"]) not in done]
    AL.Log._run[time.strftime("%Y%m%d")] = AL.Log.store().start_run("route_eval", "optimizer", [model])
    saved = AL.model_for
    AL.model_for = lambda role, task=None: model if role == "optimizer" else saved(role, task)  # noqa: E731
    print(f"[optimizer] {model}: {len(items)} to do", flush=True)
    for i, r in enumerate(items, 1):
        pages = EC.context_pages(r["doc"], r["q"])
        t = time.time()
        try:
            v = await AL.optimize(r["q"], r["answer"], pages, r["id"])
            err = None
        except Exception as e:
            v, err = {"passed": None, "parse_ok": False}, f"{type(e).__name__}: {e}"
        rec = {"id": r["id"], "answer_model": r["model"], "model": model, "truth_correct": r["correct"],
               "passed": v.get("passed"), "parse_ok": v.get("parse_ok"), "grounded": v.get("grounded_llm"),
               "answers_question": v.get("answers_question"), "bad_numbers": v.get("ungrounded_numbers"),
               "latency_s": round(time.time() - t, 1), "error": err}
        rec["agree"] = rec["passed"] == r["correct"]
        with out.open("a") as f:
            f.write(json.dumps(rec) + "\n")
        print(f"[{i}/{len(items)}] {'✓' if rec['agree'] else '✗'} {rec['latency_s']:6.1f}s truth={r['correct']} "
              f"passed={rec['passed']}", flush=True)
    AL.model_for = saved


# ─────────────────────────────────────────────────────────── pick
SIZE_GB = {}
MIN_SCORE = 0.6   # a model must reach this before it can be routed to at all


def model_size(m: str) -> float:
    m = m.split("@")[0]
    if not SIZE_GB:
        import subprocess
        for line in subprocess.run(["ollama", "list"], capture_output=True, text=True).stdout.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 4 and parts[3] in ("GB", "MB"):
                SIZE_GB[parts[0]] = float(parts[2]) / (1 if parts[3] == "GB" else 1024)
    return SIZE_GB.get(m, 99.0)


_REL: Dict[str, float] = {}


def relevance_map() -> Dict[str, float]:
    """BM25 relevance of every instructor-set question to its active document (same formula as the live gate)."""
    if not _REL:
        inv = {v.replace("_", " "): k for k, v in EC.DOCS.items()}
        for x in jl(RD / "instructor_set.jsonl"):
            us = EC.units(inv[x["doc"]])
            q = x["q"][:600]
            n = max(len(set(EC._bm25._tokenize(q))), 1)
            hits = EC._bm25._bm25_rank(us, q, 1)
            text_ok = sum(len(u["text"].strip()) for u in us) >= 200 * len(us)
            _REL[x["id"]] = ((hits[0][0] if hits else 0.0) / n) if text_ok else (AL.GATE_LO + AL.GATE_HI) / 2  # gate off
    return _REL


def pick(tol: float) -> None:
    L = ["# AeroMind role routing — measured", f"_Generated {time.strftime('%Y-%m-%d %H:%M')}_", "",
         f"Rule: for each role, take the best score, then pick the **smallest** model within {tol:.0%} of it.", ""]
    routing: Dict[str, Any] = {"generated": time.strftime("%Y-%m-%d %H:%M"), "tolerance": tol, "answer": {}}

    # instructor
    rows = []
    for p in sorted(RD.glob("instructor-*.jsonl")):
        rs = jl(p)
        if len(rs) < 20:
            continue
        n = len(rs)
        rel = relevance_map()
        for r in rs:
            r["ok_tasks"] = sorted(OK_TASKS[r["group"].split(":")[1]]) if r["group"].startswith("doc:") else r["ok_tasks"]
            r["task_ok"] = r["pred_task"] in r["ok_tasks"]
            r["route_ok"] = r["pred_nr"] == r["needs_retrieval"] and r["task_ok"]
            g = AL.apply_relevance_gate({"needs_retrieval": r["pred_nr"], "task": r["pred_task"]}, rel[r["id"]]) \
                if r["pred_nr"] is not None and r["pred_task"] else {"needs_retrieval": None, "task": None}
            r["gated_ok"] = g["needs_retrieval"] == r["needs_retrieval"] and (
                g["task"] in r["ok_tasks"] or not r["needs_retrieval"])
        doc = [r for r in rs if r["needs_retrieval"]]
        gen = [r for r in rs if not r["needs_retrieval"]]
        lat = sorted(r["latency_s"] for r in rs)
        rows.append({"model": rs[0]["model"], "n": n, "plain": sum(r["route_ok"] for r in rs) / n,
                     "route": sum(r["gated_ok"] for r in rs) / n,
                     "json": sum(r["parse_ok"] for r in rs) / n,
                     "doc_retrieve": sum(r["pred_nr"] is True for r in doc) / max(len(doc), 1),
                     "general_skip": sum(r["pred_nr"] is False for r in gen) / max(len(gen), 1),
                     "task": sum(r["task_ok"] for r in doc) / max(len(doc), 1),
                     "lat": sum(lat) / n, "size": model_size(rs[0]["model"])})
    if rows:
        best = max(r["route"] for r in rows)
        best_plain = max(r["plain"] for r in rows)
        # within tolerance WITH the gate, and not leaning on the gate: model alone within 10 points of the best
        ok = [r for r in rows if r["route"] >= best - tol and r["route"] >= MIN_SCORE and r["json"] >= 0.9
              and r["plain"] >= best_plain - 0.10]
        ch = min(ok, key=lambda r: (r["size"], -r["route"])) if ok else None
        if ch:
            routing["instructor"], _, pv = ch["model"].partition("@")
            routing["instructor_prompt"] = pv or "v1"
        L += ["## Instructor / router", "Route correct = retrieval decision right AND task acceptable. "
              "'+ gate' = after the BM25 relevance gate the live loop applies (lo 0.3 / hi 1.0 per query term).", "",
              "| Model | GB | Route correct + gate | Route correct (model alone) | Valid JSON | Doc→retrieve | "
              "General→skip | Task correct (doc) | mean s |", "|---|---|---|---|---|---|---|---|---|"]
        for r in sorted(rows, key=lambda r: -r["route"]):
            L.append(f"| {'**' + r['model'] + '**' if r is ch else r['model']} | {r['size']:.1f} | {r['route']:.0%} | "
                     f"{r['plain']:.0%} | {r['json']:.0%} | {r['doc_retrieve']:.0%} | {r['general_skip']:.0%} | {r['task']:.0%} | "
                     f"{r['lat']:.1f} |")
        L.append("")

    # answer, per task
    per = defaultdict(dict)
    for p in sorted(EC.OUT.glob("route-*.jsonl")):
        rs = jl(p)
        if not rs:
            continue
        EC.apply_review(rs)
        m = rs[0]["model"]
        for task, kinds in ANSWER_TASKS.items():
            sub = [r for r in rs if r["kind"] in kinds]
            if sub:
                lat = sorted(r["latency_s"] for r in sub)
                per[task][m] = (sum(r["correct"] for r in sub) / len(sub), len(sub),
                                lat[len(lat) // 2])   # median: immune to suspend/stall outliers
    if per:
        models = sorted({m for t in per.values() for m in t}, key=model_size)
        L += ["## Answer model per task (accuracy on Claude-verified questions, gold page in context)",
              "| Model | GB | " + " | ".join(per) + " | median s |", "|---|---|" + "---|" * len(per) + "---|"]
        for m in models:
            cells = [f"{per[t][m][0]:.0%} (n={per[t][m][1]})" if m in per[t] else "—" for t in per]
            lat = [per[t][m][2] for t in per if m in per[t]]
            L.append(f"| {m} | {model_size(m):.1f} | " + " | ".join(cells) + f" | {sum(lat) / len(lat):.0f} |")
        L.append("")
        # The live loop sends unanswerable questions to the factual model (abstain is not a routed task),
        # so the factual pick is scored on factual + abstain together.
        if "abstain" in per and "factual" in per:
            fa = {m: ((v[0] * v[1] + per["abstain"][m][0] * per["abstain"][m][1]) / (v[1] + per["abstain"][m][1]),
                      v[1] + per["abstain"][m][1], v[2])
                  for m, v in per["factual"].items() if m in per["abstain"]}
            per = {**per, "factual": fa}
            L.append("_factual pick scored on factual + abstain questions combined (same model answers both live)._")
        for task, res in per.items():
            if task == "abstain":
                continue
            best = max(v[0] for v in res.values())
            ok = [m for m, v in res.items() if v[0] >= best - tol and v[0] >= MIN_SCORE]
            if not ok:
                L.append(f"- **{task}** → no model reaches {MIN_SCORE:.0%} yet (best {best:.0%}); not routed")
                continue
            ch = min(ok, key=model_size)
            routing["answer"][task] = ch
            L.append(f"- **{task}** → `{ch}` ({res[ch][0]:.0%}; best {best:.0%})")
        L.append("")

    # optimizer
    rows = []
    for p in sorted(RD.glob("optimizer-*.jsonl")):
        rs = [r for r in jl(p) if r["passed"] is not None]
        if len(rs) < 10:
            continue
        good = [r for r in rs if r["truth_correct"]]
        bad = [r for r in rs if not r["truth_correct"]]
        tpr = sum(r["passed"] for r in good) / max(len(good), 1)          # approves right answers
        tnr = sum(not r["passed"] for r in bad) / max(len(bad), 1)        # rejects wrong answers
        rows.append({"model": rs[0]["model"], "n": len(rs), "bal": (tpr + tnr) / 2, "tpr": tpr, "tnr": tnr,
                     "json": sum(bool(r["parse_ok"]) for r in rs) / len(rs),
                     "lat": sum(r["latency_s"] for r in rs) / len(rs), "size": model_size(rs[0]["model"])})
    if rows:
        best = max(r["bal"] for r in rows)
        ok = [r for r in rows if r["bal"] >= best - tol and r["bal"] >= MIN_SCORE]
        ch = min(ok, key=lambda r: (r["size"], -r["bal"])) if ok else None
        if ch:
            routing["optimizer"] = ch["model"]
        L += ["## Optimizer (verifier)", "| Model | GB | Balanced accuracy | Approves right answers | "
              "Rejects wrong answers | Valid JSON | mean s |", "|---|---|---|---|---|---|---|"]
        for r in sorted(rows, key=lambda r: -r["bal"]):
            L.append(f"| {'**' + r['model'] + '**' if r is ch else r['model']} | {r['size']:.1f} | {r['bal']:.0%} | "
                     f"{r['tpr']:.0%} | {r['tnr']:.0%} | {r['json']:.0%} | {r['lat']:.0f} |")
    L += ["", "```json", json.dumps(routing, indent=2), "```"]
    if routing.get("instructor") or routing["answer"] or routing.get("optimizer"):
        ROUTING.write_text(json.dumps(routing, indent=2) + "\n")
    (RD / "ROUTING.md").write_text("\n".join(L) + "\n")
    print("\n".join(L))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", choices=["build", "instructor", "optimizer", "pick"])
    ap.add_argument("--model")
    ap.add_argument("--seed", type=int, default=3)
    ap.add_argument("--tol", type=float, default=0.05)
    ap.add_argument("--prompt", default="v1", choices=["v1", "v2"])
    a = ap.parse_args()
    if a.stage == "build":
        build(a.seed)
    elif a.stage == "instructor":
        asyncio.run(run_instructor(a.model, a.prompt))
    elif a.stage == "optimizer":
        asyncio.run(run_optimizer(a.model))
    else:
        pick(a.tol)
