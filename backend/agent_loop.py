"""
agent_loop.py — Instructor → (Retrieve) → Answer → Optimizer loop → Suggestions.

  1. Instructor (small model, JSON): does this need the documents? which task? which skill?
  2. If retrieval is needed: BM25 page search (+ neighbouring pages) on the active document.
  3. Answer model writes the answer following the chosen skill file (backend/skills/*.md).
  4. Optimizer checks grounding two ways:
       • deterministic: every number in the answer must appear in the retrieved pages
       • model (JSON): unsupported claims, whether the question is fully answered, new search queries
     Not good enough → retrieve more with the Optimizer's queries and rewrite (max LOOP_MAX rounds).
     Still failing → one attempt with the fallback model; otherwise the answer is shown as unverified.
  5. Suggester proposes 3 follow-up questions answerable from the documents.

Every model call, decision and score goes to bench/results/aeromind_bench.db (bench/store.py).
Models come from settings.AGENT_MODEL_MAP and are overridden per task by
bench/results/capability_picks.json once the ladder benchmark has produced picks.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple

import httpx

from config import settings
from evaluation_service import evaluation_service
from universal_ingestion_service import universal_ingestion
from visual_rag_service import visual_rag_service

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
from bench.store import Store, ollama_rss_mb  # noqa: E402

SKILLS_DIR = Path(__file__).resolve().parent / "skills"
PICKS = REPO / "bench" / "results" / "capability_picks.json"
LOOP_MAX = int(os.getenv("AGENT_LOOP_MAX", "2"))
FALLBACK_MODEL = os.getenv("FALLBACK_MODEL", "gemma3:4b")
TASKS = ["factual", "procedure", "math", "visual", "table", "code", "summary", "general"]

# task → capability whose benchmark pick (if any) should answer it
TASK_TO_CAPABILITY = {
    "factual": "Retrieval-Augmented Generation (RAG)", "procedure": "Instruction Following",
    "math": "Mathematical Reasoning", "visual": "Document Understanding", "table": "Information Extraction",
    "code": "Code Generation", "summary": "Text Summarization", "general": "General Knowledge",
}


# ─────────────────────────────────────────────────────────── skills
def load_skills() -> Dict[str, Dict[str, Any]]:
    skills = {}
    for p in sorted(SKILLS_DIR.glob("*.md")):
        txt = p.read_text()
        m = re.match(r"---\n(.*?)\n---\n(.*)", txt, re.S)
        if not m:
            continue
        meta = {}
        for line in m.group(1).splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                meta[k.strip()] = v.strip()
        tasks = [t.strip() for t in meta.get("tasks", "").strip("[]").split(",") if t.strip()]
        skills[meta.get("name", p.stem)] = {"description": meta.get("description", ""), "tasks": tasks,
                                            "body": m.group(2).strip()}
    return skills


def skill_for(task: str, skills: Dict[str, Dict[str, Any]]) -> Tuple[str, str]:
    for name, s in skills.items():
        if task in s["tasks"]:
            return name, s["body"]
    return "grounded-answer", skills.get("grounded-answer", {}).get("body", "")


# ─────────────────────────────────────────────────────────── model routing
ROUTING = REPO / "config" / "routing.json"   # written by bench/route_eval.py pick (measured per role / task)


def _routing() -> Dict[str, Any]:
    try:
        return json.loads(ROUTING.read_text()) if ROUTING.exists() else {}
    except Exception:
        return {}


def model_for(role: str, task: Optional[str] = None) -> str:
    if ROUTING.exists():
        try:
            r = json.loads(ROUTING.read_text())
            if role == "answer" and task:
                m = r.get("answer", {}).get(task) or r.get("answer", {}).get("factual")
            elif role == "suggester":
                m = r.get("suggester") or r.get("instructor")
            else:
                m = r.get(role)
            if m:
                return m
        except Exception:
            pass
    if role == "answer" and task and PICKS.exists():
        try:
            pick = json.loads(PICKS.read_text()).get(TASK_TO_CAPABILITY.get(task, ""), {})
            if pick.get("pick") and not pick.get("fallback_needed"):
                return pick["pick"]
        except Exception:
            pass
    m = settings.AGENT_MODEL_MAP
    return {
        "instructor": m.get("orchestrator"),
        "answer": m.get("vision_table") if task == "visual" else m.get("synthesis"),
        "optimizer": m.get("verification"),
        "suggester": m.get("synthesis"),
    }.get(role) or settings.OLLAMA_MODEL


# ─────────────────────────────────────────────────────────── logging helper
class Log:
    _store: Optional[Store] = None
    _run: Dict[str, str] = {}

    @classmethod
    def store(cls) -> Store:
        if cls._store is None:
            cls._store = Store()
        return cls._store

    @classmethod
    def run_id(cls) -> str:
        day = time.strftime("%Y%m%d")
        if day not in cls._run:
            cls._run[day] = cls.store().start_run("loop", "live-chat", [], notes=f"live agent loop {day}")
        return cls._run[day]


async def call_model(model: str, messages: List[Dict[str, Any]], *, role: str, qid: str, json_mode: bool = False,
                     num_predict: int = 700, images: Optional[List[str]] = None) -> str:
    msgs = [dict(m) for m in messages]
    if images:
        msgs[-1]["images"] = images
    body = {"model": model, "messages": msgs, "stream": False, "keep_alive": "30m", "think": False,
            "options": {"temperature": 0.1, "num_predict": num_predict, "num_ctx": 8192}}
    if json_mode:
        body["format"] = "json"
    t0 = time.time()
    try:
        async with httpx.AsyncClient(timeout=900) as c:
            r = await c.post(f"{settings.OLLAMA_HOST}/api/chat", json=body)
            if r.status_code == 400 and "think" in r.text.lower():
                body.pop("think")
                r = await c.post(f"{settings.OLLAMA_HOST}/api/chat", json=body)
            r.raise_for_status()
            d = r.json()
    except Exception as e:
        Log.store().log_error("http", f"{type(e).__name__}: {e}", run_id=Log.run_id(), model=model, qid=qid)
        Log.store().log_call(Log.run_id(), role, model, qid, t0, False, "", {"latency_s": time.time() - t0})
        raise
    ns, ev, evd = 1e9, d.get("eval_count") or 0, d.get("eval_duration") or 0
    text = (d.get("message") or {}).get("content", "")
    Log.store().log_call(Log.run_id(), role, model, qid, t0, True, text, {
        "latency_s": round(time.time() - t0, 3), "load_s": (d.get("load_duration") or 0) / ns,
        "ttft_s": ((d.get("load_duration") or 0) + (d.get("prompt_eval_duration") or 0)) / ns,
        "prompt_tokens": d.get("prompt_eval_count"), "output_tokens": ev,
        "tokens_per_s": round(ev / (evd / ns), 2) if evd else None, "rss_mb": ollama_rss_mb()})
    return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()


def parse_json(text: str) -> Dict[str, Any]:
    try:
        return json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                pass
    return {}


# ─────────────────────────────────────────────────────────── stages
INSTRUCTOR_PROMPT = """You route questions for a document assistant. The active document is: "{doc}".
Decide:
- needs_retrieval: true if the answer should come from the document (facts, procedures, values, diagrams,
  tables in it). false for greetings, general knowledge, or questions unrelated to the document.
- task: one of {tasks}
  factual=fact lookup, procedure=ordered steps, math=calculation, visual=diagram/schematic/image,
  table=table/spreadsheet lookup, code=programming, summary=summarise, general=no document needed.
Reply with JSON only: {{"needs_retrieval": true|false, "task": "...", "reason": "short"}}

Question: {q}"""


INSTRUCTOR_PROMPT_V2 = """You are the router of a document assistant. A document is open: "{doc}".
Most questions are about that document, but users also ask things that do not need it.

needs_retrieval = false when the question is self-contained:
  - a greeting, thanks, or a question about you
  - a maths/word problem where all the numbers are given in the question
  - "write / fix / explain this code" where the code task is fully described in the question
  - "summarise / translate / rewrite THIS text" where the text is pasted in the question
  - general world knowledge or a multiple-choice quiz unrelated to "{doc}"
needs_retrieval = true when the answer must be looked up in "{doc}" (its facts, values, limits, steps,
  registers, figures, tables), even if a calculation is needed afterwards.

task: factual=look up a fact/value/definition, procedure=ordered steps, math=a calculation,
  visual=a figure/diagram/panel, table=a table lookup, code=programming, summary=summarise,
  general=no document needed (use only when needs_retrieval is false and no other task fits).

Examples:
"hi" → {{"needs_retrieval": false, "task": "general"}}
"A trader buys 20 bags at $5 ... what is the profit?" → {{"needs_retrieval": false, "task": "math"}}
"Write a python function to reverse a list" → {{"needs_retrieval": false, "task": "code"}}
"What is the maximum current of the regulator?" → {{"needs_retrieval": true, "task": "factual"}}
"Using the chart, how much fuel is used in 2 hours?" → {{"needs_retrieval": true, "task": "math"}}

Reply with JSON only: {{"needs_retrieval": true|false, "task": "...", "reason": "short"}}

Question: {q}"""


_GREETING = re.compile(r"\s*(hi|hello|hey|hii+|good (morning|afternoon|evening)|thanks?( you)?|thank you|ok|okay|"
                       r"who are you\??|bye)[.!? ]*\s*", re.I)


def pre_route(question: str) -> Optional[Dict[str, Any]]:
    """Cheap deterministic routes that no model call is needed for."""
    q = question.strip()
    if _GREETING.fullmatch(q):
        return {"needs_retrieval": False, "task": "general", "reason": "greeting (rule)"}
    if len(q) > 600 and re.match(r"\s*(summari[sz]e|summary of|tl;?dr|translate|paraphrase|rewrite)", q, re.I):
        return {"needs_retrieval": False, "task": "summary", "reason": "pasted text to transform (rule)"}
    return None


async def instruct(question: str, doc_name: str, qid: str, model: Optional[str] = None,
                   relevance: Optional[float] = None) -> Dict[str, Any]:
    model = model or model_for("instructor")
    variant = os.getenv("INSTRUCTOR_PROMPT") or _routing().get("instructor_prompt") or "v1"
    rule = pre_route(question) if variant == "v2" else None
    if rule:
        out = {**rule, "model": "rule"}
        Log.store().log_event("instructor", out, run_id=Log.run_id(), qid=qid)
        return out
    prompt = INSTRUCTOR_PROMPT_V2 if variant == "v2" else INSTRUCTOR_PROMPT
    raw = await call_model(model, [{"role": "user", "content": prompt.format(
        doc=doc_name, tasks=", ".join(TASKS), q=question)}], role="instructor", qid=qid, json_mode=True,
        num_predict=120)
    d = parse_json(raw)
    task = d.get("task") if d.get("task") in TASKS else None
    nr = d.get("needs_retrieval")
    if task is None or not isinstance(nr, bool):            # deterministic fallback
        ql = question.lower()
        task = ("math" if re.search(r"\b(calculate|compute|how much|how many|convert|\d+\s*[x*/+-]\s*\d+)", ql) else
                "procedure" if re.search(r"\b(how do i|procedure|steps|checklist|how to)\b", ql) else
                "visual" if re.search(r"\b(diagram|schematic|figure|gauge|panel|image|picture)\b", ql) else
                "summary" if re.search(r"\b(summari[sz]e|overview)\b", ql) else "factual")
        nr = not re.fullmatch(r"\s*(hi|hello|hey|thanks|thank you)[.! ]*", ql)
        d["reason"] = "heuristic fallback (instructor JSON invalid)"
    if task == "general":
        nr = False
    out = {"needs_retrieval": nr, "task": task, "reason": d.get("reason", ""), "model": model}
    if relevance is not None:
        out = apply_relevance_gate(out, relevance)
    Log.store().log_event("instructor", out, run_id=Log.run_id(), qid=qid)
    return out


# Relevance gate (measured on 181 labelled routes, bench/route_eval.py): the best BM25 page score per query
# term separates "about this document" (median 2.7) from self-contained questions (median 0.3).
GATE_LO = float(os.getenv("ROUTE_GATE_LO", "0.3"))
GATE_HI = float(os.getenv("ROUTE_GATE_HI", "1.0"))


def apply_relevance_gate(route: Dict[str, Any], relevance: float) -> Dict[str, Any]:
    r = dict(route, relevance=round(relevance, 2))
    if relevance >= GATE_HI and not r["needs_retrieval"]:
        r.update(needs_retrieval=True, task="factual" if r["task"] == "general" else r["task"],
                 reason=r.get("reason", "") + " · gate: question matches the document strongly")
    elif relevance <= GATE_LO and r["needs_retrieval"]:
        r.update(needs_retrieval=False, reason=r.get("reason", "") + " · gate: question does not match the document")
    return r


_DOC_UNITS: Dict[str, List[Dict[str, Any]]] = {}


def doc_relevance(doc_path: Path, question: str) -> Optional[float]:
    """Best BM25 page score divided by the number of distinct query terms (0 = no overlap at all)."""
    try:
        key = str(doc_path)
        if key not in _DOC_UNITS:
            import fitz
            doc = fitz.open(key)
            _DOC_UNITS[key] = [{"page_number": i + 1, "text": pg.get_text("text"), "headings": []}
                               for i, pg in enumerate(doc)]
            doc.close()
        units = _DOC_UNITS[key]
        if sum(len(u["text"].strip()) for u in units) < 200 * max(len(units), 1):
            return None          # scanned / image-only document: text overlap says nothing, keep the gate off
        q = question[:600]
        n = max(len(set(visual_rag_service._tokenize(q))), 1)
        hits = visual_rag_service._bm25_rank(_DOC_UNITS[key], q, 1)
        return (hits[0][0] if hits else 0.0) / n
    except Exception:
        return None


def page_texts(doc_path: Path, pages: List[int], limit: int = 2500) -> Dict[int, str]:
    out = {}
    try:
        import fitz
        doc = fitz.open(str(doc_path))
        for p in pages:
            if 1 <= p <= len(doc):
                out[p] = doc[p - 1].get_text("text")[:limit].strip()
        doc.close()
    except Exception:
        pass
    return out


async def retrieve(doc_path: Path, doc_id: str, queries: List[str], have: Dict[int, Dict[str, Any]],
                   qid: str, max_pages: int = 8) -> Dict[int, Dict[str, Any]]:
    pages = dict(have)
    for qtext in queries:
        if len(pages) >= max_pages:
            break
        hits = await asyncio.to_thread(visual_rag_service.retrieve_visual_context, doc_path, doc_id, qtext,
                                       max_pages=max_pages - len(pages))
        for h in hits:
            if h["page_number"] not in pages and len(pages) < max_pages:
                pages[h["page_number"]] = h
    if pages:
        top = next(iter(pages))
        nb = [n for n in (top - 1, top + 1) if n not in pages]     # procedures continue across pages
        texts = page_texts(doc_path, list(pages) + nb, limit=100_000)
        for p, h in pages.items():
            h["full_text"] = texts.get(p) or h.get("text_snippet", "")
        for n in nb:
            if texts.get(n):
                pages[n] = {"page_number": n, "full_text": texts[n], "neighbour": True, "headings": [],
                            "is_diagram": False, "is_schematic": False}
        pages = focus_context(pages, " ".join(queries))
    Log.store().log_event("retrieval", {"queries": queries, "pages": list(pages),
                                        "context_chars": sum(len(h["text"]) for h in pages.values())},
                          run_id=Log.run_id(), qid=qid)
    return pages


# Focused context (measured, bench/eval_claude.py): best page in full + the best ~700-char passages from the
# other pages, 6,000 characters in total. Keeps 93.6% of verified answer quotes (whole pages: 94.5%) with
# ~1/3 of the prompt, so every answer/optimizer call is ~2.5-3x faster on CPU.
CTX_BUDGET = int(os.getenv("CONTEXT_CHARS", "6000"))
TOP_PAGE_CHARS = 2500


def _chunks(text: str, size: int = 700, step: int = 350) -> List[str]:
    t = re.sub(r"\s+", " ", text or "").strip()
    return [t[i:i + size] for i in range(0, max(len(t) - size, 0) + 1, step)] or ([t] if t else [])


def focus_context(pages: Dict[int, Dict[str, Any]], query: str, budget: int = CTX_BUDGET) -> Dict[int, Dict[str, Any]]:
    """pages: ranked dict page -> {..., 'full_text'}. Returns the same pages with 'text' = what the model sees."""
    order = list(pages)
    if not order:
        return pages
    out: Dict[int, Dict[str, Any]] = {}
    top = order[0]
    top_text = re.sub(r"\s+", " ", pages[top].get("full_text") or pages[top].get("text", "")).strip()[:TOP_PAGE_CHARS]
    out[top] = {**pages[top], "text": top_text}
    used = len(top_text)
    cands = [{"page_number": p, "text": c, "headings": []} for p in order[1:]
             for c in _chunks(pages[p].get("full_text") or pages[p].get("text", ""))]
    picked: Dict[int, List[str]] = {}
    for _, c in visual_rag_service._bm25_rank(cands, query, 60):
        if used + len(c["text"]) > budget:
            continue
        picked.setdefault(c["page_number"], []).append(c["text"])
        used += len(c["text"])
    for p in order[1:]:
        if p in picked:
            out[p] = {**pages[p], "text": " … ".join(picked[p])}
    return out


def context_block(pages: Dict[int, Dict[str, Any]]) -> str:
    return "\n\n".join(f"[Page {p}]{' (adjacent page)' if h.get('neighbour') else ''}\n{h.get('text', '')}"
                       for p, h in pages.items())


async def answer(question: str, history: List[Dict[str, str]], task: str, skill: str, pages, feedback: str,
                 model: str, qid: str, doc_id: str) -> str:
    sys_msg = ("You are AeroMind, a careful assistant running fully on-device.\n\nSKILL INSTRUCTIONS:\n" + skill)
    if pages:
        sys_msg += ("\n\nRules: use ONLY the DOCUMENT PAGES below. Every number must appear in them with the same "
                    "unit. If they do not contain the answer, say so.\n\nDOCUMENT PAGES:\n" + context_block(pages))
    msgs = [{"role": "system", "content": sys_msg}] + history[-4:] + [{"role": "user", "content": question}]
    if feedback:
        msgs.append({"role": "user", "content": "Your previous draft had problems:\n" + feedback +
                     "\nRewrite the full answer fixing them. Use only the pages."})
    images = None
    if task == "visual" and pages:
        images = [b for b in (visual_rag_service.get_page_image_base64(doc_id, p)
                              for p in list(pages)[:2]) if b] or None
    return await call_model(model, msgs, role="answer", qid=qid, images=images, num_predict=900)


_NUM = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)?(?![\w])")


def number_check(ans: str, pages: Dict[int, Dict[str, Any]], question: str) -> List[str]:
    """Numbers in the answer that appear neither in the pages nor in the question."""
    ctx = " ".join(h.get("text", "") for h in pages.values()) + " " + question
    ctx_nums = {n.replace(",", "") for n in _NUM.findall(ctx)}
    body = re.sub(r"\[Page \d+\]|^\s*\d+[.)]\s", " ", ans, flags=re.M)     # ignore citations / list numbers
    bad = []
    for n in _NUM.findall(body):
        v = n.replace(",", "")
        if v not in ctx_nums and v not in bad and not (len(v) == 1 and v.isdigit()):
            bad.append(v)
    return bad


OPTIMIZER_PROMPT = """You check an answer against document pages.
Question: {q}

DOCUMENT PAGES:
{ctx}

ANSWER:
{a}

Reply with JSON only:
{{"grounded": true|false,          // every claim is supported by the pages
  "answers_question": true|false,  // fully answers what was asked
  "unsupported": ["claim not in the pages", ...],
  "missing": ["part of the question not answered", ...],
  "search_queries": ["new search query to find missing info", ...]}}"""


async def optimize(question: str, ans: str, pages, qid: str) -> Dict[str, Any]:
    bad_nums = number_check(ans, pages, question)
    model = model_for("optimizer")
    raw = await call_model(model, [{"role": "user", "content": OPTIMIZER_PROMPT.format(
        q=question, ctx=context_block(pages)[:9000], a=ans[:4000])}], role="optimizer", qid=qid, json_mode=True,
        num_predict=300)
    d = parse_json(raw)
    verdict = {
        "model": model,
        "grounded_llm": bool(d.get("grounded", False)),
        "answers_question": bool(d.get("answers_question", False)),
        "unsupported": [str(x) for x in (d.get("unsupported") or [])][:5],
        "missing": [str(x) for x in (d.get("missing") or [])][:5],
        "search_queries": [str(x) for x in (d.get("search_queries") or [])][:3],
        "ungrounded_numbers": bad_nums,
        "parse_ok": bool(d),
    }
    verdict["passed"] = verdict["grounded_llm"] and verdict["answers_question"] and not bad_nums
    Log.store().log_event("optimizer", verdict, run_id=Log.run_id(), qid=qid)
    return verdict


async def suggest(question: str, ans: str, pages, qid: str) -> List[str]:
    heads = sorted({h for p in pages.values() for h in (p.get("headings") or [])})[:12]
    prompt = (f"A user asked: {question}\nThey got this answer:\n{ans[:1500]}\n\n"
              f"Section headings available in the document: {heads}\n"
              "Suggest 3 short follow-up questions the user is likely to ask next that the document can answer. "
              'Reply with JSON only: {"questions": ["...", "...", "..."]}')
    raw = await call_model(model_for("suggester"), [{"role": "user", "content": prompt}], role="suggester", qid=qid,
                           json_mode=True, num_predict=150)
    qs = [str(x).strip() for x in (parse_json(raw).get("questions") or []) if str(x).strip()][:3]
    Log.store().log_event("suggestions", {"questions": qs}, run_id=Log.run_id(), qid=qid)
    return qs


# ─────────────────────────────────────────────────────────── SSE driver
def _status(agent, title, action, stage, model=""):
    return "data: [AGENT_STATUS:" + json.dumps({"agent": agent, "title": title, "action": action, "stage": stage,
                                                 "node_id": agent, "model": model}) + "]\n\n"


def _thought(step, agent, title, thought, status="completed"):
    return "data: [AGENT_THOUGHT:" + json.dumps({"step": step, "agent": agent, "title": title, "thought": thought,
                                                  "task": title, "status": status}) + "]\n\n"


def resolve_doc(doc_id: str) -> Path:
    info = universal_ingestion.get_document(doc_id)
    if info and Path(info.get("file_path", "")).exists():
        return Path(info["file_path"])
    for c in [Path(settings.PDF_DIR) / f"{doc_id}.pdf", Path(settings.UPLOADS_DIR) / doc_id,
              Path(settings.UPLOADS_DIR) / f"{doc_id}.pdf"]:
        if c.exists():
            return c
    return Path(settings.PDF_DIR) / f"{doc_id}.pdf"


async def run_loop(doc_id: str, messages: List[Dict[str, str]]) -> AsyncGenerator[str, None]:
    t_start = time.time()
    question = messages[-1].get("content", "") if messages else ""
    history = [m for m in messages[:-1] if m.get("role") in ("user", "assistant")]
    qid = f"live-{int(t_start * 1000)}"
    doc_path = resolve_doc(doc_id)
    info = universal_ingestion.get_document(doc_id) or {}
    doc_name = info.get("name", doc_id)
    skills = load_skills()
    Log.store().log_event("question", {"doc_id": doc_id, "question": question}, run_id=Log.run_id(), qid=qid)

    # 1. Instructor
    yield _status("instructor", "Instructor", "Deciding whether the documents are needed", "planning",
                  model_for("instructor"))
    relevance = await asyncio.to_thread(doc_relevance, doc_path, question) if doc_path else None
    route = await instruct(question, doc_name, qid, relevance=relevance)
    skill_name, skill_body = skill_for(route["task"], skills)
    yield _thought(1, "instructor", "Instructor",
                   f"Task: {route['task']} · retrieval {'needed' if route['needs_retrieval'] else 'not needed'} · "
                   f"skill: {skill_name}. {route['reason']}")

    # 2. Retrieval
    pages: Dict[int, Dict[str, Any]] = {}
    if route["needs_retrieval"] and doc_path.exists():
        yield _status("retrieval", "Retrieval", "Searching the document", "retrieval", "bm25")
        pages = await retrieve(doc_path, doc_id, [question], {}, qid)
        yield _thought(2, "retrieval", "Retrieval", f"Found pages {sorted(pages)}")
        for p, h in pages.items():
            if h.get("neighbour"):
                continue
            yield "data: [VISUAL_REF:" + json.dumps({
                "page": p, "is_schematic": h.get("is_schematic"), "is_diagram": h.get("is_diagram"),
                "headings": h.get("headings", []), "image_url": h.get("image_url"),
                "thumbnail_b64": h.get("thumbnail_b64", "")}) + "]\n\n"

    # 3–4. Answer + Optimizer loop
    model = model_for("answer", route["task"])
    feedback, ans, verdict, used_fallback = "", "", {"passed": False}, False
    for round_no in range(LOOP_MAX + 1):
        yield _status("answer", "Answer writer", f"Writing the answer (round {round_no + 1})", "synthesis", model)
        ans = await answer(question, history, route["task"], skill_body, pages, feedback, model, qid, doc_id)
        if not pages:                       # closed-book: nothing to ground against
            verdict = {"passed": True, "closed_book": True}
            break
        yield _status("optimizer", "Optimizer", "Checking every claim against the pages", "validation",
                      model_for("optimizer"))
        verdict = await optimize(question, ans, pages, qid)
        yield _thought(3 + round_no, "optimizer", "Optimizer",
                       "Passed: grounded and complete." if verdict["passed"] else
                       f"Needs another round. Unsupported: {verdict['unsupported'] or '-'}; "
                       f"missing: {verdict['missing'] or '-'}; numbers not in pages: "
                       f"{verdict['ungrounded_numbers'] or '-'}", "completed" if verdict["passed"] else "retry")
        if verdict["passed"]:
            break
        if round_no == LOOP_MAX:
            break
        pages = await retrieve(doc_path, doc_id, verdict["search_queries"] or verdict["missing"] or [question],
                               pages, qid, max_pages=len(pages) + 3)     # room for new pages on every retry
        feedback = "\n".join(
            [f"- Not supported by the pages: {c}" for c in verdict["unsupported"]] +
            [f"- Not answered: {c}" for c in verdict["missing"]] +
            [f"- These numbers are not in the pages: {', '.join(verdict['ungrounded_numbers'])}"
             for _ in [0] if verdict["ungrounded_numbers"]])
        if round_no == LOOP_MAX - 1 and model != FALLBACK_MODEL:
            model, used_fallback = FALLBACK_MODEL, True      # last round goes to the aggregator model

    # stream the final answer
    for i in range(0, len(ans), 24):
        yield "data: " + ans[i:i + 24].replace("\n", "\\n") + "\n\n"
    if not verdict.get("passed"):
        yield "data: \\n\\n_⚠ The optimizer could not confirm every claim against the pages — please check the cited pages._\n\n"

    # 5. Suggestions
    try:
        sugg = await suggest(question, ans, pages, qid) if pages else []
    except Exception:
        sugg = []
    if sugg:
        yield "data: [SUGGESTIONS:" + json.dumps(sugg) + "]\n\n"

    latency_ms = (time.time() - t_start) * 1000
    ctx = [{"text": h.get("text", ""), "page_number": p} for p, h in pages.items()]
    primary = next(iter(pages), None)
    try:
        report = evaluation_service.evaluate_response(question, ans, ctx, None, primary, latency_ms)
    except Exception:
        report = {}
    report.update({"loop_rounds": round_no + 1, "optimizer_passed": bool(verdict.get("passed")),
                   "used_fallback": used_fallback, "task": route["task"], "skill": skill_name,
                   "needs_retrieval": route["needs_retrieval"], "answer_model": model})
    Log.store().log_event("final", {"latency_ms": round(latency_ms), **{k: v for k, v in report.items()
                                                                        if isinstance(v, (int, float, str, bool))}},
                          run_id=Log.run_id(), qid=qid)
    if pages:   # no grounding score for closed-book answers: there is nothing to check them against
        yield "data: [EVAL_REPORT:" + json.dumps(report, default=str) + "]\n\n"
    if primary:
        yield f"data: [PAGE_REF:{primary}]\n\n"
