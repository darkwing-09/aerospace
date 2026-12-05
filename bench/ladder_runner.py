#!/usr/bin/env python3
"""
bench/ladder_runner.py — run the capability bank down each model ladder and log everything.

  run      screening or full run (resumable: answered (model, question) pairs are skipped)
  report   per-capability table + the smallest model that passes the stop rule

Examples
  python -m bench.ladder_runner run --screen 8                  # screening: 8 Qs per capability, all ladders
  python -m bench.ladder_runner run --groups code --models qwen2.5-coder:1.5b
  python -m bench.ladder_runner run --full --groups math        # every question in the group
  python -m bench.ladder_runner report
"""

from __future__ import annotations

import argparse
import base64
import json
import random
import re
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import yaml

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bench.scorers import SCORERS, strip_think  # noqa: E402
from bench.store import Store, ollama_rss_mb  # noqa: E402

CFG = yaml.safe_load((ROOT / "config" / "task_ladders.yaml").read_text())
OLLAMA = "http://127.0.0.1:11434"
GEN = CFG.get("generation", {})


# ─────────────────────────────────────────────────────────── model call
def chat(model: str, prompt: Any, images: Optional[List[str]] = None, num_predict: int = 512,
         num_ctx: int = 4096, timeout: float = 900) -> Dict[str, Any]:
    msgs = prompt if isinstance(prompt, list) else [{"role": "user", "content": prompt}]
    if images:
        msgs = [dict(m) for m in msgs]
        msgs[-1]["images"] = images
    body = {"model": model, "messages": msgs, "stream": False, "keep_alive": "30m",
            "options": {"temperature": GEN.get("temperature", 0), "num_predict": num_predict, "num_ctx": num_ctx,
                        "seed": 7}}
    if GEN.get("think") is False:
        body["think"] = False
    t0 = time.time()
    r = httpx.post(f"{OLLAMA}/api/chat", json=body, timeout=timeout)
    if r.status_code == 400 and "think" in r.text.lower():       # model has no thinking switch
        body.pop("think", None)
        r = httpx.post(f"{OLLAMA}/api/chat", json=body, timeout=timeout)
    r.raise_for_status()
    d = r.json()
    wall = time.time() - t0
    ns = 1e9
    ev, evd = d.get("eval_count") or 0, d.get("eval_duration") or 0
    return {
        "text": (d.get("message") or {}).get("content", ""),
        "metrics": {
            "latency_s": round(wall, 3),
            "load_s": round((d.get("load_duration") or 0) / ns, 3),
            "ttft_s": round(((d.get("load_duration") or 0) + (d.get("prompt_eval_duration") or 0)) / ns, 3),
            "prompt_tokens": d.get("prompt_eval_count"),
            "output_tokens": ev,
            "tokens_per_s": round(ev / (evd / ns), 2) if evd else None,
            "rss_mb": ollama_rss_mb(),
        },
        "done_reason": d.get("done_reason"),
    }


def judge(store: Store, run_id: str, qid: str, prompt: Any, answer: str, gold: Dict[str, Any]) -> tuple:
    jm = CFG.get("judge_model", "gemma3:4b")
    ref = f"\nReference answer:\n{gold['reference']}\n" if gold.get("reference") else ""
    task = prompt if isinstance(prompt, str) else json.dumps(prompt)[:3000]
    jp = (f"You are a strict grader.\nTask given to a model:\n{task[:3000]}\n{ref}\nRubric: {gold.get('rubric', '')}\n\n"
          f"Model answer:\n{strip_think(answer)[:3000]}\n\nGrade from 0 to 10. Reply with one line: 'Score: <n>' "
          f"then one short reason.")
    t0 = time.time()
    try:
        res = chat(jm, jp, num_predict=120)
        cid = store.log_call(run_id, "judge", jm, qid, t0, True, res["text"], res["metrics"])
        m = re.search(r"score\s*[:=]\s*(\d+(?:\.\d+)?)", res["text"], re.I)
        v = min(10.0, float(m.group(1))) / 10 if m else 0.0
        return v, v >= 0.7, f"judge={jm} {res['text'][:200]}"
    except Exception as e:
        store.log_error("judge", str(e), run_id=run_id, model=jm, qid=qid)
        return 0.0, False, f"judge error: {e}"


# ─────────────────────────────────────────────────────────── question selection
def load_bank() -> List[Dict[str, Any]]:
    p = ROOT / "bench" / "questions" / "bank.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]


def select(bank, groups, screen: Optional[int], caps: Optional[List[str]]):
    by_cap = defaultdict(list)
    for qq in bank:
        if groups and qq["task_group"] not in groups:
            continue
        if caps and qq["capability"] not in caps:
            continue
        by_cap[qq["capability"]].append(qq)
    out = []
    for cap, items in sorted(by_cap.items()):
        items = sorted(items, key=lambda x: x["qid"])
        if screen:
            random.Random(cap).shuffle(items)          # same screening subset every run
            items = items[:screen]
        out += items
    return out


def images_for(qq) -> Optional[List[str]]:
    if qq.get("modality") != "image" or not qq.get("media_path"):
        return None
    return [base64.b64encode((ROOT / qq["media_path"]).read_bytes()).decode()]


# ─────────────────────────────────────────────────────────── retrieval for RAG questions
# Retrieval runs ONCE per question (BM25, same as the live app) and every model gets the same pages,
# so the ladder compares answering ability, not luck in retrieval. Recall is logged separately.
_CORPUS: Dict[str, List[Dict[str, Any]]] = {}
_RETR: Dict[str, Dict[str, Any]] = {}


def _corpus(key: str) -> List[Dict[str, Any]]:
    if key in _CORPUS:
        return _CORPUS[key]
    units = []
    if key == "__repo__":
        for p in sorted((ROOT / "backend").rglob("*.py")):
            if "venv" in p.parts or "__pycache__" in p.parts:
                continue
            rel = str(p.relative_to(ROOT))
            units.append({"page_number": rel, "text": rel + "\n" + p.read_text(errors="ignore")[:6000],
                          "headings": [rel]})
    else:
        import fitz
        for d in (ROOT / "bench" / "corpus", ROOT / "backend" / "pdfs"):
            if (d / key).exists():
                doc = fitz.open(str(d / key))
                units = [{"page_number": i + 1, "text": pg.get_text("text"), "headings": []} for i, pg in enumerate(doc)]
                doc.close()
                break
    _CORPUS[key] = units
    return units


def retrieval_for(qq) -> Optional[Dict[str, Any]]:
    if not qq.get("needs_retrieval"):
        return None
    if qq["qid"] in _RETR:
        return _RETR[qq["qid"]]
    gold = qq["gold"]
    key = gold.get("doc") or ("__repo__" if qq["source"].startswith("generated/aeromind-repo") else None)
    if not key:
        return None
    sys.path.insert(0, str(ROOT / "backend"))
    from visual_rag_service import VisualRAGService
    units = _corpus(key)
    query = qq["prompt"].split("\n\n")[0]
    hits = [u for _, u in VisualRAGService._bm25_rank(VisualRAGService.__new__(VisualRAGService), units, query, 4)]
    gold_pages = set(gold.get("pages") or [])
    recall = (len(gold_pages & {h["page_number"] for h in hits}) / len(gold_pages)) if gold_pages else None
    ctx = "\n\n".join(f"[Page {h['page_number']}]\n{h['text'][:2500]}" for h in hits)
    _RETR[qq["qid"]] = {"context": ctx, "pages": [h["page_number"] for h in hits], "recall": recall}
    return _RETR[qq["qid"]]


def with_context(qq) -> Any:
    r = retrieval_for(qq)
    if not r:
        return qq["prompt"]
    return [{"role": "system", "content": "Answer using ONLY these document excerpts. If they do not contain the "
                                          "answer, say 'not answerable'.\n\n" + r["context"]},
            {"role": "user", "content": qq["prompt"]}]


def ctx_for(qq) -> int:
    r = _RETR.get(qq["qid"])
    if r:
        return 8192
    n = len(qq["prompt"] if isinstance(qq["prompt"], str) else json.dumps(qq["prompt"])) // 3
    return 4096 if n < 3000 else 8192 if n < 7000 else 16384


# ─────────────────────────────────────────────────────────── run
def run(args) -> None:
    store = Store()
    bank = load_bank()
    groups = [g.strip() for g in args.groups.split(",")] if args.groups else list(CFG["capability_groups"])
    caps = [c.strip() for c in args.caps.split(",")] if args.caps else None
    kind = "full" if args.full else "screening"
    plan = []
    for g in groups:
        ladder = CFG["capability_groups"].get(g) or []
        if args.models:
            ladder = [m for m in args.models.split(",") if m in ladder] or args.models.split(",")
        qs = select(bank, [g], None if args.full else args.screen, caps)
        if qs and ladder:
            plan.append((g, ladder, qs))
    total = sum(len(l) * len(q) for _, l, q in plan)
    print(f"{kind}: {len(plan)} groups, {total} model×question pairs")
    run_id = store.start_run(kind, f"bank.jsonl screen={args.screen}", sorted({m for _, l, _ in plan for m in l}),
                             notes=args.notes)
    store.log_event("run_plan", {"groups": [(g, l, len(q)) for g, l, q in plan]}, run_id=run_id)
    done_n = 0
    try:
        for g, ladder, qs in plan:
            for model in ladder:
                done = store.done_pairs(model)
                todo = [qq for qq in qs if qq["qid"] not in done]
                print(f"\n== {g} · {model}: {len(todo)} to run ({len(qs) - len(todo)} already done)")
                for qq in todo:
                    t0 = time.time()
                    npred = GEN.get("num_predict", {}).get("code" if g == "code" else "default", 512)
                    try:
                        prompt = with_context(qq)
                        res = chat(model, prompt, images_for(qq), num_predict=npred, num_ctx=ctx_for(qq),
                                   timeout=GEN.get("timeout_s", 900))
                    except Exception as e:
                        kind_e = "timeout" if "timeout" in type(e).__name__.lower() else "http"
                        store.log_error(kind_e, f"{type(e).__name__}: {e}", run_id=run_id, model=model, qid=qq["qid"])
                        store.log_call(run_id, "answer", model, qq["qid"], t0, False, "", {"latency_s": time.time() - t0})
                        print(f"  ✗ {qq['capability'][:28]:28} ERROR {type(e).__name__}")
                        continue
                    cid = store.log_call(run_id, "answer", model, qq["qid"], t0, True, res["text"], res["metrics"],
                                         {"done_reason": res["done_reason"], "group": g})
                    try:
                        if qq["scorer"] == "judge":
                            v, ok, detail = judge(store, run_id, qq["qid"], qq["prompt"], res["text"], qq["gold"])
                        else:
                            v, ok, detail = SCORERS[qq["scorer"]](res["text"], qq["gold"])
                    except Exception as e:
                        store.log_error("scorer", f"{qq['scorer']}: {e}", run_id=run_id, call_id=cid, model=model,
                                        qid=qq["qid"])
                        v, ok, detail = 0.0, False, f"scorer error: {e}"
                    store.log_score(cid, "primary", v, ok, detail)
                    rr = _RETR.get(qq["qid"])
                    if rr and rr["recall"] is not None:
                        store.log_score(cid, "retrieval_recall", rr["recall"], rr["recall"] == 1.0,
                                        f"retrieved={rr['pages']}")
                    if res["done_reason"] == "length":
                        store.log_score(cid, "truncated", 1.0, None, "hit num_predict")
                    conf = re.search(r"confidence\s*[:=]\s*(\d{1,3})\s*%", res["text"], re.I)
                    if conf:
                        store.log_score(cid, "confidence", min(100, int(conf.group(1))) / 100, None, "")
                    done_n += 1
                    m = res["metrics"]
                    print(f"  {'✓' if ok else '·'} {qq['capability'][:28]:28} {v:4.2f}  {m['latency_s']:6.1f}s "
                          f"{(m['tokens_per_s'] or 0):5.1f} tok/s")
    finally:
        store.finish_run(run_id)
        print(f"\nrun {run_id}: {done_n} answers scored")


# ─────────────────────────────────────────────────────────── report
def model_sizes_gb() -> Dict[str, float]:
    try:
        tags = httpx.get(f"{OLLAMA}/api/tags", timeout=10).json().get("models", [])
        out = {}
        for m in tags:
            gb = round(m.get("size", 0) / 1e9, 2)
            out[m["name"]] = gb
            if m["name"].endswith(":latest"):
                out[m["name"][:-7]] = gb
        return out
    except Exception:
        return {}


def phone_pick(ranked: List[str], models: Dict[str, Any], best_s: float, sizes: Dict[str, float],
               limit_gb: float, max_drop: float) -> Optional[Dict[str, Any]]:
    """Best model whose file fits `limit_gb`; flags whether it also passes the stop rule."""
    fits = [m for m in ranked if 0 < sizes.get(m, 99) <= limit_gb]
    if not fits:
        return None
    passing = [m for m in fits if models[m]["mean_score"] >= best_s - max_drop]
    pick = passing[-1] if passing else max(fits, key=lambda m: models[m]["mean_score"])
    return {"model": pick, "score": models[pick]["mean_score"], "size_gb": sizes.get(pick),
            "matches_best": bool(passing)}


def report(args) -> None:
    store = Store()
    sizes = model_sizes_gb()
    phone = CFG.get("phone_profile", {})
    rows = store.query("SELECT * FROM v_capability_summary ORDER BY task_group, capability, model")
    rule = CFG["stop_rule"]
    ladders = CFG["capability_groups"]
    by_cap = defaultdict(dict)
    for r in rows:
        by_cap[(r["task_group"], r["capability"])][r["model"]] = r
    out_lines = ["capability | group | best model (score) | smallest passing model (score) | n | "
                 "phone comfortable | phone stretch"]
    picks = {}
    for (g, cap), models in sorted(by_cap.items()):
        ladder = ladders.get(g, [])
        ranked = [m for m in ladder if m in models]
        if not ranked:
            continue
        best = max(ranked, key=lambda m: models[m]["mean_score"])
        best_s = models[best]["mean_score"]
        passing = [m for m in ranked if models[m]["mean_score"] >= best_s - rule["max_score_drop"]]
        small = passing[-1] if passing else best           # ladder is ordered large → small
        ph_c = phone_pick(ranked, models, best_s, sizes, phone.get("comfortable_max_gb", 0), rule["max_score_drop"])
        ph_s = phone_pick(ranked, models, best_s, sizes, phone.get("stretch_max_gb", 0), rule["max_score_drop"])
        picks[cap] = {"group": g, "best": best, "best_score": best_s, "pick": small,
                      "pick_score": models[small]["mean_score"], "pick_size_gb": sizes.get(small),
                      "n": models[small]["n"], "fallback_needed": best_s < 0.5,
                      "phone_comfortable": ph_c, "phone_stretch": ph_s}

        def fmt(p):
            return "—" if not p else f"{p['model']} ({p['score']:.2f}{'' if p['matches_best'] else ', below best'})"
        out_lines.append(f"{cap} | {g} | {best} ({best_s:.2f}) | {small} ({models[small]['mean_score']:.2f}) | "
                         f"{models[small]['n']} | {fmt(ph_c)} | {fmt(ph_s)}")
    print("\n".join(out_lines))
    errs = store.query("SELECT model, kind, COUNT(*) n FROM errors GROUP BY model, kind ORDER BY n DESC")
    if errs:
        print("\nerrors:", errs)
    p = Path(args.out) if getattr(args, "out", "") else ROOT / "bench" / "results" / "capability_picks.json"
    p.write_text(json.dumps({"_phone_profile": phone, **picks}, indent=2))
    print(f"\npicks written to {p}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--groups", default="")
    r.add_argument("--caps", default="")
    r.add_argument("--models", default="")
    r.add_argument("--screen", type=int, default=8)
    r.add_argument("--full", action="store_true")
    r.add_argument("--notes", default="")
    rp = sub.add_parser("report")
    rp.add_argument("--out", default="", help="write picks here instead of bench/results/capability_picks.json")
    a = ap.parse_args()
    run(a) if a.cmd == "run" else report(a)
