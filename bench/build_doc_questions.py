#!/usr/bin/env python3
"""
bench/build_doc_questions.py — question set for Domain-Specific Knowledge + RAG, built from the documents.

For each sampled page, a generator model writes ONE question with:
  answer  — short answer
  quote   — exact sentence(s) from the page that contain the answer
The script then VERIFIES (no model involved):
  • the quote appears verbatim (whitespace-normalised) in the page text
  • the answer appears inside the quote
Questions that fail verification are discarded and counted in coverage.json.

Question kinds:
  factual   single page fact                       (easy)
  numeric   a value with its unit                  (medium)
  multipage fact needing two adjacent pages        (hard)
  unanswerable  topic NOT in the document — must abstain (hard)

Each question stores source doc + gold page(s), so the runner can also score retrieval recall.

Usage: python -m bench.build_doc_questions --per-doc 12 --model qwen3:4b
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from bench.store import Store  # noqa: E402

CORPUS_DIRS = [ROOT / "bench" / "corpus", ROOT / "backend" / "pdfs"]
OUT = ROOT / "bench" / "questions"
OLLAMA = "http://127.0.0.1:11434"


def ws(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip().lower()


def pages_of(pdf: Path) -> List[str]:
    import fitz
    doc = fitz.open(str(pdf))
    out = [p.get_text("text") for p in doc]
    doc.close()
    return out


def gen(model: str, prompt: str) -> Dict[str, Any]:
    r = httpx.post(f"{OLLAMA}/api/chat", json={
        "model": model, "messages": [{"role": "user", "content": prompt}], "stream": False, "format": "json",
        "think": False, "keep_alive": "30m", "options": {"temperature": 0.3, "num_predict": 300, "num_ctx": 6144}},
        timeout=900)
    if r.status_code == 400 and "think" in r.text.lower():
        r = httpx.post(f"{OLLAMA}/api/chat", json={
            "model": model, "messages": [{"role": "user", "content": prompt}], "stream": False, "format": "json",
            "keep_alive": "30m", "options": {"temperature": 0.3, "num_predict": 300, "num_ctx": 6144}}, timeout=900)
    r.raise_for_status()
    txt = re.sub(r"<think>.*?</think>", "", r.json()["message"]["content"], flags=re.S)
    try:
        return json.loads(txt)
    except Exception:
        m = re.search(r"\{.*\}", txt, re.S)
        return json.loads(m.group(0)) if m else {}


KIND_INSTR = {
    "factual": "Ask about one specific fact stated on the page (a name, definition, limit, setting or cause).",
    "numeric": "Ask for one specific number WITH its unit that is stated on the page.",
    "multipage": "Ask a question whose answer needs information from BOTH pages (PAGE A and PAGE B).",
}

GEN_PROMPT = """You write exam questions for a document question-answering test.
Document: {doc}
{pages}

Task: {instr}
Rules:
- The question must make sense without seeing the page (mention the topic, not "this page").
- "quote" must be copied EXACTLY, character for character, from the page text (one or two sentences).
- "answer" must be short (max 12 words) and appear inside "quote".
Reply with JSON only: {{"question": "...", "answer": "...", "quote": "..."}}"""


def good_page(t: str) -> bool:
    words = len(t.split())
    return words > 120 and not re.search(r"(table of contents|index\b|contents\s*\n)", t[:300], re.I)


def save(bank: List[Dict[str, Any]], model: str, stats: Dict[str, Any]) -> None:
    path = OUT / "bank.jsonl"
    rows = [json.loads(l) for l in path.read_text().splitlines() if l.strip()] if path.exists() else []
    rows = [r for r in rows if r["task_group"] != "documents"] + bank
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n")
    cov_p = OUT / "coverage.json"
    cov = json.loads(cov_p.read_text()) if cov_p.exists() else {}
    for cap in ("Domain-Specific Knowledge", "Retrieval-Augmented Generation (RAG)"):
        items = [b for b in bank if b["capability"] == cap]
        cov[cap] = {"group": "documents", "status": "ok" if items else "failed", "count": len(items),
                    "sources": sorted({b["gold"]["doc"] for b in items}), "scorers": ["contains"],
                    "generator": model, "verification": "quote verbatim on gold page + answer inside quote"}
    cov["_doc_generation_stats"] = stats
    cov_p.write_text(json.dumps(cov, indent=2))


def build(per_doc: int, model: str, seed: int = 42, skip: List[str] = ()) -> None:
    pdfs = [p for d in CORPUS_DIRS if d.exists() for p in sorted(d.glob("*.pdf"))
            if not any(k.lower() in p.stem.lower() for k in skip)]
    seen_names = set()
    pdfs = [p for p in pdfs if not (p.stem.lower() in seen_names or seen_names.add(p.stem.lower()))]
    rnd = random.Random(seed)
    bank: List[Dict[str, Any]] = []
    stats: Dict[str, Dict[str, int]] = {}
    for pdf in pdfs:
        try:
            texts = pages_of(pdf)
        except Exception as e:
            print(f"skip {pdf.name}: {e}")
            continue
        doc = pdf.stem
        st = stats.setdefault(doc, {"pages": len(texts), "attempted": 0, "kept": 0, "rejected": 0,
                                    "text_pages": sum(good_page(t) for t in texts)})
        cand = [i for i, t in enumerate(texts) if good_page(t)]
        if not cand:
            print(f"{doc}: no text layer (scanned) — needs OCR; skipped for now")
            continue
        rnd.shuffle(cand)
        plan = (["factual"] * 5 + ["numeric"] * 4 + ["multipage"] * 3)
        plan = (plan * (per_doc // len(plan) + 1))[:per_doc]
        ci = 0
        for kind in plan:
            for _try in range(3):
                if ci >= len(cand):
                    break
                i = cand[ci]
                ci += 1
                if kind == "multipage":
                    if i + 1 >= len(texts) or not good_page(texts[i + 1]):
                        continue
                    pages_txt = f"PAGE A (page {i + 1}):\n{texts[i][:3500]}\n\nPAGE B (page {i + 2}):\n{texts[i + 1][:3500]}"
                    gold_pages = [i + 1, i + 2]
                else:
                    pages_txt = f"PAGE (page {i + 1}):\n{texts[i][:5000]}"
                    gold_pages = [i + 1]
                st["attempted"] += 1
                try:
                    d = gen(model, GEN_PROMPT.format(doc=doc, pages=pages_txt, instr=KIND_INSTR[kind]))
                except Exception as e:
                    print(f"  gen error: {e}")
                    continue
                qn, ans, quote = (str(d.get(k, "")).strip() for k in ("question", "answer", "quote"))
                src = ws(" ".join(texts[p - 1] for p in gold_pages))
                ok = qn and ans and quote and ws(quote) in src and ws(ans) in ws(quote)
                if kind == "numeric":
                    ok = ok and bool(re.search(r"\d", ans))
                if not ok:
                    st["rejected"] += 1
                    continue
                st["kept"] += 1
                print(f"  ✓ [{kind}] p{gold_pages}: {qn[:90]}", flush=True)
                diff = {"factual": "easy", "numeric": "medium", "multipage": "hard"}[kind]
                cap = "Domain-Specific Knowledge" if kind != "multipage" and len(bank) % 2 == 0 else \
                    "Retrieval-Augmented Generation (RAG)"
                bank.append(dict(
                    qid=hashlib.sha1(f"{doc}|{qn}".encode()).hexdigest()[:14], capability=cap, task_group="documents",
                    difficulty=diff, prompt=qn + "\n\nCite the page number. Give the final answer on the last line as 'Answer: <answer>'.",
                    gold={"answers": [ans], "quote": quote, "pages": gold_pages, "doc": pdf.name},
                    scorer="contains", needs_retrieval=True, source=f"doc:{pdf.name}#p{gold_pages}",
                    meta={"kind": kind, "generator": model}))
                break
        print(f"{doc}: kept {st['kept']} / attempted {st['attempted']} (rejected {st['rejected']})", flush=True)
        save(bank, model, stats)

    # unanswerable: ask each document about another document's topic
    docs = sorted({b["gold"]["doc"] for b in bank})
    for d in docs:
        others = [b for b in bank if b["gold"]["doc"] != d and b["meta"]["kind"] == "factual"]
        for b in rnd.sample(others, min(3, len(others))):
            qn = b["prompt"].split("\n\n")[0]
            bank.append(dict(
                qid=hashlib.sha1(f"unans|{d}|{qn}".encode()).hexdigest()[:14],
                capability="Retrieval-Augmented Generation (RAG)", task_group="documents", difficulty="hard",
                prompt=f"Using only the document '{d}': {qn}\n\nIf the document does not contain the answer, say "
                       f"'not answerable'. Give the final answer on the last line as 'Answer: <answer>'.",
                gold={"answers": [], "doc": d}, scorer="contains", needs_retrieval=True,
                source=f"doc:{d}#unanswerable", meta={"kind": "unanswerable"}))

    save(bank, model, stats)
    Store().upsert_questions({**b, "prompt": b["prompt"]} for b in bank)
    print(f"\n{len(bank)} document questions written ({sum(1 for b in bank if not b['gold']['answers'])} unanswerable)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-doc", type=int, default=12)
    ap.add_argument("--model", default="qwen3:4b")
    ap.add_argument("--skip", default="DCS MiG-21bis Guide", help="comma-separated name fragments to skip")
    a = ap.parse_args()
    build(a.per_doc, a.model, skip=[x.strip() for x in a.skip.split(",") if x.strip()])
