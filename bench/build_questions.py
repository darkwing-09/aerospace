#!/usr/bin/env python3
"""
bench/build_questions.py — build the capability question bank (target: 2000 questions).

Every capability the user listed maps to a SOURCE with a trusted answer key and a SCORER.
Sources are public benchmarks fetched through the Hugging Face datasets-server API
(no `datasets` library needed) plus a few generators written here.

Capabilities that cannot be tested yet are listed with status "pending" (needs a harness
such as a browser sandbox or a speech model) or "not_local" (cannot run on this laptop).
They are reported, never silently dropped.

Output:
  bench/questions/bank.jsonl        one question per line
  bench/questions/media/            downloaded images / audio
  bench/questions/coverage.json     per-capability count + status
  and the `questions` table in bench/results/aeromind_bench.db

Usage:  python -m bench.build_questions [--per-cap 25] [--only "Code Generation,OCR"]
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import random
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bench.store import Store  # noqa: E402

OUT = ROOT / "bench" / "questions"
CACHE = OUT / "cache"
MEDIA = OUT / "media"
API = "https://datasets-server.huggingface.co/rows?"
UA = {"User-Agent": "aeromind-bench/1.0"}


# ─────────────────────────────────────────────────────────── fetching
def fetch_rows(ds: str, cfg: str, split: str, offset: int = 0, length: int = 100) -> List[Dict[str, Any]]:
    key = hashlib.sha1(f"{ds}|{cfg}|{split}|{offset}|{length}".encode()).hexdigest()[:16]
    cp = CACHE / f"{key}.json"
    if cp.exists():
        return json.loads(cp.read_text())
    url = API + urllib.parse.urlencode(dict(dataset=ds, config=cfg, split=split, offset=offset, length=length))
    last = None
    for attempt in range(6):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
                rows = [x["row"] for x in json.load(r)["rows"]]
            CACHE.mkdir(parents=True, exist_ok=True)
            cp.write_text(json.dumps(rows))
            return rows
        except Exception as e:  # 503s are common; back off and retry
            last = e
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"fetch failed {ds}/{cfg}/{split}@{offset}: {last}")


def sample(ds, cfg, split, n, seed, pool=200, filt: Callable = None, offset=0) -> List[Dict[str, Any]]:
    rows = []
    for off in range(offset, offset + pool, 100):
        try:
            rows += fetch_rows(ds, cfg, split, off, 100)
        except RuntimeError:
            if not rows:
                raise
            break
    if filt:
        rows = [r for r in rows if filt(r)]
    random.Random(seed).shuffle(rows)
    return rows[:n]


def download_media(src: str, name: str) -> Optional[str]:
    MEDIA.mkdir(parents=True, exist_ok=True)
    ext = ".jpg" if ".jp" in src.lower() else ".wav" if ".wav" in src.lower() else ".png"
    p = MEDIA / f"{name}{ext}"
    if p.exists():
        return str(p.relative_to(ROOT))
    for attempt in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(src, headers=UA), timeout=60) as r:
                p.write_bytes(r.read())
            return str(p.relative_to(ROOT))
        except Exception:
            time.sleep(2 * (attempt + 1))
    return None


def img_src(v) -> Optional[str]:
    return v.get("src") if isinstance(v, dict) else None


# ─────────────────────────────────────────────────────────── prompt templates
L = "ABCDEFGHIJ"


def mcq_prompt(question: str, options: List[str], context: str = "") -> str:
    opts = "\n".join(f"{L[i]}) {o}" for i, o in enumerate(options))
    ctx = f"{context.strip()}\n\n" if context and context != "nan" else ""
    return (f"{ctx}Question: {question.strip()}\n\nOptions:\n{opts}\n\n"
            f"Think briefly, then give the final answer on the last line as 'Answer: <letter>'.")


ANSWER_LINE = "\n\nGive the final answer on the last line as 'Answer: <answer>'."


def q(cap, group, prompt, gold, scorer, source, difficulty="medium", **kw) -> Dict[str, Any]:
    body = json.dumps([cap, prompt if isinstance(prompt, str) else json.dumps(prompt), source], sort_keys=True)
    return dict(qid=hashlib.sha1(body.encode()).hexdigest()[:14], capability=cap, task_group=group,
                difficulty=difficulty, prompt=prompt, gold=gold, scorer=scorer, source=source, **kw)


# ─────────────────────────────────────────────────────────── adapters (return list of questions)
def a_gsm8k(cap, group, n, seed, mutate=None):
    out = []
    for r in sample("openai/gsm8k", "main", "test", n, seed, pool=300):
        ans = float(r["answer"].split("####")[-1].strip().replace(",", ""))
        question = mutate(r["question"], seed) if mutate else r["question"]
        out.append(q(cap, group, question + ANSWER_LINE, {"answer": ans}, "numeric", "openai/gsm8k", "medium"))
    return out


def a_math500(cap, group, n, seed):
    out = []
    for r in sample("HuggingFaceH4/MATH-500", "default", "test", n, seed, pool=500):
        lvl = int(r.get("level", 3))
        diff = "easy" if lvl <= 2 else "medium" if lvl <= 3 else "hard"
        out.append(q(cap, group, r["problem"] + "\n\nPut the final answer in \\boxed{}.",
                     {"answer": r["answer"]}, "math_expr", "HuggingFaceH4/MATH-500", diff))
    return out


def a_bbh(task, scorer):
    def f(cap, group, n, seed):
        out = []
        for r in sample("lukaemon/bbh", task, "test", n, seed, pool=250):
            tgt = r["target"].strip()
            if scorer == "mcq":
                gold = {"answer": tgt.strip("()"), "letters": "ABCDEFGHIJK"}
                prompt = r["input"] + "\n\nGive the final answer on the last line as 'Answer: <letter>'."
            elif scorer == "bool":
                gold = {"answer": tgt.lower() in ("yes", "true", "valid")}
                prompt = r["input"] + "\n\nGive the final answer on the last line as 'Answer: Yes' or 'Answer: No'."
            elif scorer == "label":
                labels = ["valid", "invalid"] if tgt.lower() in ("valid", "invalid") else ["yes", "no"]
                gold = {"answer": tgt.lower(), "labels": labels}
                prompt = r["input"] + ANSWER_LINE
            elif scorer == "numeric":
                gold = {"answer": float(tgt)}
                prompt = r["input"] + ANSWER_LINE
            else:
                gold = {"answers": [tgt]}
                prompt = r["input"] + ANSWER_LINE
            out.append(q(cap, group, prompt, gold, scorer, f"lukaemon/bbh/{task}", "hard"))
        return out
    return f


def a_aqua(cap, group, n, seed):
    out = []
    for r in sample("deepmind/aqua_rat", "raw", "test", n, seed, pool=254):
        opts = r["options"] if isinstance(r["options"], list) else ast.literal_eval(r["options"])
        opts = [re.sub(r"^[A-E]\)", "", o).strip() for o in opts]
        out.append(q(cap, group, mcq_prompt(r["question"], opts), {"answer": r["correct"], "letters": "ABCDE"},
                     "mcq", "deepmind/aqua_rat", "hard"))
    return out


def a_arc(cap, group, n, seed):
    out = []
    for r in sample("allenai/ai2_arc", "ARC-Challenge", "test", n, seed, pool=300):
        ch = r["choices"] if isinstance(r["choices"], dict) else ast.literal_eval(r["choices"])
        labels = list(ch["label"])
        if r["answerKey"] not in labels:
            continue
        ans = L[labels.index(r["answerKey"])]
        out.append(q(cap, group, mcq_prompt(r["question"], list(ch["text"])), {"answer": ans, "letters": L[:len(labels)]},
                     "mcq", "allenai/ai2_arc/ARC-Challenge", "medium"))
    return out


def a_csqa(cap, group, n, seed):
    out = []
    for r in sample("tau/commonsense_qa", "default", "validation", n, seed, pool=300):
        ch = r["choices"] if isinstance(r["choices"], dict) else ast.literal_eval(r["choices"])
        out.append(q(cap, group, mcq_prompt(r["question"], list(ch["text"])), {"answer": r["answerKey"], "letters": "ABCDE"},
                     "mcq", "tau/commonsense_qa", "easy"))
    return out


def a_strategyqa(cap, group, n, seed):
    out = []
    for r in sample("ChilleD/StrategyQA", "default", "test", n, seed, pool=300):
        gold = {"answer": str(r["answer"]).lower() == "true"}
        out.append(q(cap, group, r["question"] + "\n\nThink step by step, then answer on the last line as 'Answer: Yes' or 'Answer: No'.",
                     gold, "bool", "ChilleD/StrategyQA", "hard"))
    return out


def a_mmlu(subject, difficulty="medium", ask_confidence=False):
    def f(cap, group, n, seed):
        out = []
        for r in sample("cais/mmlu", subject, "test", n, seed, pool=200):
            ch = r["choices"] if isinstance(r["choices"], list) else ast.literal_eval(r["choices"])
            p = mcq_prompt(r["question"], ch)
            if ask_confidence:
                p += "\nOn the line before it, write 'Confidence: <0-100>%' — how sure you are."
            out.append(q(cap, group, p, {"answer": L[int(r["answer"])], "letters": L[:len(ch)]}, "mcq",
                         f"cais/mmlu/{subject}", difficulty))
        return out
    return f


def a_mmmlu(cap, group, n, seed):
    out = []
    langs = ["HI_IN", "FR_FR", "ES_LA", "DE_DE", "ZH_CN"]
    per = max(1, n // len(langs) + 1)
    for i, lang in enumerate(langs):
        for r in sample("openai/MMMLU", lang, "test", per, seed + i, pool=200):
            p = mcq_prompt(r["Question"], [r["A"], r["B"], r["C"], r["D"]])
            out.append(q(cap, group, p, {"answer": r["Answer"], "letters": "ABCD"}, "mcq", f"openai/MMMLU/{lang}", "medium"))
    return out[:n]


def a_humaneval_complete(cap, group, n, seed, hard=False):
    rows = sample("openai/openai_humaneval", "openai_humaneval", "test", 200, seed, pool=200)
    rows = [r for r in rows if (int(r["task_id"].split("/")[1]) >= 100) == hard][:n]
    return [q(cap, group,
              "Complete this Python function. Return the full function in one ```python code block.\n\n```python\n"
              + r["prompt"] + "```",
              {"prompt_prefix": r["prompt"], "tests": r["test"], "entry_point": r["entry_point"]},
              "code_exec", "openai/openai_humaneval", "hard" if hard else "medium") for r in rows]


def a_mbpp(cap, group, n, seed, filt=None, optimize=False):
    out = []
    for r in sample("google-research-datasets/mbpp", "full", "test", n, seed, pool=500, filt=filt):
        tests = r["test_list"] if isinstance(r["test_list"], list) else ast.literal_eval(r["test_list"])
        fn = re.search(r"assert\s+(\w+)\s*\(", tests[0]).group(1)
        if optimize:
            prompt = (f"Here is a working but possibly slow Python solution:\n```python\n{r['code']}\n```\n"
                      f"Rewrite `{fn}` to be as efficient and clean as possible without changing behaviour. "
                      f"Return the code in one ```python block.")
        else:
            prompt = (f"{r['text']}\nThe function must be named `{fn}` and pass tests such as:\n{tests[0]}\n"
                      f"Return the code in one ```python block.")
        out.append(q(cap, group, prompt, {"tests": (r.get("test_setup_code") or "") + "\n" + "\n".join(tests)},
                     "code_exec", "google-research-datasets/mbpp", "medium"))
    return out


def _hep(lang="python"):
    rows = []
    for off in (0, 100):
        rows += fetch_rows("bigcode/humanevalpack", lang, "test", off, 100)
    return {r["task_id"].split("/")[1]: r for r in rows}


def a_hep_debug(cap, group, n, seed, with_error=False):
    py = _hep("python")
    keys = sorted(py)
    random.Random(seed).shuffle(keys)
    out = []
    for k in keys[:n]:
        r = py[k]
        buggy = r["declaration"] + r["buggy_solution"]
        extra = ""
        if with_error:
            from bench.scorers import _run_python
            _, log = _run_python(buggy + "\n" + r["test"] + f"\ncheck({r['entry_point']})\n")
            extra = f"\nRunning the tests produced this error:\n```\n{log[-500:]}\n```\n"
        prompt = (f"This Python function has a bug.{extra}\n```python\n{buggy}```\n"
                  f"Description: {r['docstring']}\nReturn the fixed function in one ```python block.")
        out.append(q(cap, group, prompt, {"tests": r["test"], "entry_point": r["entry_point"]},
                     "code_exec", "bigcode/humanevalpack/python", "medium"))
    return out


def a_hep_translate(cap, group, n, seed):
    py, js = _hep("python"), _hep("js")
    keys = sorted(set(py) & set(js))
    random.Random(seed).shuffle(keys)
    out = []
    for k in keys[:n]:
        src = js[k]["declaration"] + js[k]["canonical_solution"]
        prompt = (f"Translate this JavaScript function to Python. Keep the name `{py[k]['entry_point']}`.\n"
                  f"```javascript\n{src}```\nReturn the Python code in one ```python block.")
        out.append(q(cap, group, prompt, {"tests": py[k]["test"], "entry_point": py[k]["entry_point"]},
                     "code_exec", "bigcode/humanevalpack/js->python", "medium"))
    return out


def a_hep_explain(cap, group, n, seed):
    py = _hep("python")
    keys = sorted(py)
    random.Random(seed).shuffle(keys)
    out = []
    for k in keys[:n]:
        r = py[k]
        code = r["declaration"].split('"""')[0] + r["canonical_solution"]
        out.append(q(cap, group, f"Explain what this Python function does, its inputs and its output.\n```python\n{code}```",
                     {"reference": r["docstring"], "rubric": "Explanation matches the reference behaviour, mentions inputs, output and edge cases."},
                     "judge", "bigcode/humanevalpack/python", "medium"))
    return out


def a_hep_testgen(cap, group, n, seed):
    py = _hep("python")
    keys = sorted(py)
    random.Random(seed).shuffle(keys)
    out = []
    for k in keys[:n]:
        r = py[k]
        prompt = (f"Write Python unit tests (plain `assert` statements, no framework) for this function. "
                  f"Do not redefine the function.\n```python\n{r['prompt']}```\nReturn only the asserts in one ```python block.")
        out.append(q(cap, group, prompt, {"solution": r["declaration"] + r["canonical_solution"],
                                          "buggy_solution": r["declaration"] + r["buggy_solution"]},
                     "test_gen", "bigcode/humanevalpack/python", "hard"))
    return out


def a_sql(cap, group, n, seed):
    out = []
    for r in sample("b-mc2/sql-create-context", "default", "train", n, seed, pool=400):
        prompt = (f"Database schema:\n{r['context']}\n\nWrite one SQLite query that answers: {r['question']}\n"
                  f"Return only the SQL in one ```sql block.")
        out.append(q(cap, group, prompt, {"schema": r["context"], "answer": r["answer"]}, "sql_exec",
                     "b-mc2/sql-create-context", "medium"))
    return out


def a_security(cap, group, n, seed):
    out = []
    for i, r in enumerate(sample("CyberNative/Code_Vulnerability_Security_DPO", "default", "train", n, seed, pool=300)):
        a_bad = random.Random(seed + i).random() < 0.5
        A, B = (r["rejected"], r["chosen"]) if a_bad else (r["chosen"], r["rejected"])
        prompt = (f"Task: {r['question']}\n\nTwo implementations follow. Exactly one has a security vulnerability.\n\n"
                  f"Version A:\n{A}\n\nVersion B:\n{B}\n\nWhich version is vulnerable? Explain briefly, then answer on "
                  f"the last line as 'Answer: A' or 'Answer: B'.")
        out.append(q(cap, group, prompt, {"answer": "A" if a_bad else "B", "letters": "AB"}, "mcq",
                     "CyberNative/Code_Vulnerability_Security_DPO", "medium"))
    return out


def a_nl2bash(cap, group, n, seed):
    return [q(cap, group, f"Write a single bash command that does this: {r['nl']}\nReturn only the command in one ```bash block.",
              {"reference": r["bash"], "rubric": "Command achieves the same effect as the reference (alternatives are fine)."},
              "judge", "jiacheng-ye/nl2bash", "medium")
            for r in sample("jiacheng-ye/nl2bash", "default", "test", n, seed, pool=300)]


def a_squad(cap, group, n, seed, unanswerable=False, extract=False):
    def is_unans(r):
        a = r["answers"] if isinstance(r["answers"], dict) else ast.literal_eval(r["answers"])
        return (len(a["text"]) == 0) == unanswerable
    out = []
    for r in sample("rajpurkar/squad_v2", "squad_v2", "validation", n, seed, pool=600, filt=is_unans):
        a = r["answers"] if isinstance(r["answers"], dict) else ast.literal_eval(r["answers"])
        instr = ("Extract the exact phrase from the passage that answers the question." if extract else
                 "Answer using only the passage. If the passage does not contain the answer, say 'not answerable'.")
        prompt = f"Passage:\n{r['context']}\n\nQuestion: {r['question']}\n\n{instr}" + ANSWER_LINE
        out.append(q(cap, group, prompt, {"answers": list(dict.fromkeys(a["text"]))}, "contains",
                     "rajpurkar/squad_v2", "medium" if not unanswerable else "hard"))
    return out


def a_xsum(cap, group, n, seed):
    return [q(cap, group, f"Summarise this article in one sentence.\n\n{r['document'][:4000]}",
              {"references": [r["summary"]], "pass_threshold": 0.2}, "rouge", "EdinburghNLP/xsum", "medium")
            for r in sample("EdinburghNLP/xsum", "default", "test", n, seed, pool=300)]


def a_wmt(cap, group, n, seed):
    out = []
    for r in sample("wmt/wmt16", "de-en", "test", n, seed, pool=300):
        t = r["translation"] if isinstance(r["translation"], dict) else ast.literal_eval(r["translation"])
        out.append(q(cap, group, f"Translate this German text to English. Reply with the translation only.\n\n{t['de']}",
                     {"references": [t["en"]], "pass_threshold": 0.5}, "chrf", "wmt/wmt16/de-en", "medium"))
    return out


def a_jfleg(cap, group, n, seed):
    out = []
    for r in sample("jhu-clsp/jfleg", "default", "test", n, seed, pool=300):
        refs = r["corrections"] if isinstance(r["corrections"], list) else ast.literal_eval(r["corrections"])
        out.append(q(cap, group, f"Correct the grammar and spelling. Reply with the corrected sentence only.\n\n{r['sentence']}",
                     {"references": [x for x in refs if x.strip()], "pass_threshold": 0.7}, "chrf", "jhu-clsp/jfleg", "easy"))
    return out


def a_sst2(cap, group, n, seed):
    return [q(cap, group, f"Is the sentiment of this review positive or negative?\n\n\"{r['sentence'].strip()}\"" + ANSWER_LINE,
              {"answer": "positive" if str(r["label"]) == "1" else "negative", "labels": ["positive", "negative"]},
              "label", "stanfordnlp/sst2", "easy")
            for r in sample("stanfordnlp/sst2", "default", "validation", n, seed, pool=300)]


TNER = {0: "O", 1: "B-ORG", 2: "B-MISC", 3: "B-PER", 4: "I-PER", 5: "B-LOC", 6: "I-ORG", 7: "I-MISC", 8: "I-LOC"}


def a_conll(cap, group, n, seed):
    out = []
    for r in sample("tner/conll2003", "conll2003", "test", n * 3, seed, pool=400):
        toks = r["tokens"] if isinstance(r["tokens"], list) else ast.literal_eval(r["tokens"])
        tags = r["tags"] if isinstance(r["tags"], list) else ast.literal_eval(r["tags"])
        ents, cur = [], None
        for t, g in zip(toks, tags):
            lab = TNER[int(g)]
            if lab.startswith("B-"):
                if cur:
                    ents.append(cur)
                cur = [t, lab[2:]]
            elif lab.startswith("I-") and cur:
                cur[0] += " " + t
            else:
                if cur:
                    ents.append(cur)
                cur = None
        if cur:
            ents.append(cur)
        if len(toks) < 6 or not ents:
            continue
        prompt = ("Find all named entities in the sentence. Types: PER (person), ORG (organisation), LOC (location), "
                  "MISC (other). Reply with a JSON list of [text, type] pairs only.\n\nSentence: " + " ".join(toks))
        out.append(q(cap, group, prompt, {"entities": ents}, "ner", "tner/conll2003", "medium"))
        if len(out) >= n:
            break
    return out


AG = ["World", "Sports", "Business", "Science/Technology"]


def a_agnews(cap, group, n, seed):
    return [q(cap, group, f"Classify this news text into one of: World, Sports, Business, Science/Technology.\n\n{r['text']}" + ANSWER_LINE,
              {"answer": AG[int(r["label"])], "labels": AG}, "label", "fancyzhx/ag_news", "easy")
            for r in sample("fancyzhx/ag_news", "default", "test", n, seed, pool=300)]


def a_paws(cap, group, n, seed):
    return [q(cap, group, f"Do these two sentences mean the same thing?\n1. {r['sentence1']}\n2. {r['sentence2']}\n\nAnswer on the last line as 'Answer: Yes' or 'Answer: No'.",
              {"answer": str(r["label"]) == "1"}, "bool", "google-research-datasets/paws", "hard")
            for r in sample("google-research-datasets/paws", "labeled_final", "test", n, seed, pool=300)]


def a_ifeval(cap, group, n, seed):
    from bench.scorers import IFEVAL_SUPPORTED

    def ok(r):
        ids = r["instruction_id_list"] if isinstance(r["instruction_id_list"], list) else ast.literal_eval(r["instruction_id_list"])
        return all(i in IFEVAL_SUPPORTED for i in ids) and "http" not in r["prompt"]
    out = []
    for r in sample("google/IFEval", "default", "train", n, seed, pool=541, filt=ok):
        ids = r["instruction_id_list"] if isinstance(r["instruction_id_list"], list) else ast.literal_eval(r["instruction_id_list"])
        kws = r["kwargs"] if isinstance(r["kwargs"], list) else ast.literal_eval(r["kwargs"].replace("None", "None"))
        out.append(q(cap, group, r["prompt"], {"instruction_id_list": ids, "kwargs": kws, "prompt": r["prompt"]},
                     "ifeval", "google/IFEval", "medium"))
    return out


def a_needle(cap, group, n, seed):
    docs = [r["document"] for r in fetch_rows("EdinburghNLP/xsum", "default", "test", 0, 100)]
    rnd = random.Random(seed)
    out = []
    for i in range(n):
        code = f"{rnd.choice(['Falcon', 'Orion', 'Kestrel', 'Vega', 'Lynx'])}-{rnd.randint(100, 999)}"
        hay = rnd.sample(docs, 12)
        pos = rnd.randint(1, len(hay) - 1)
        hay.insert(pos, f"Important note: the secret access code for the hangar is {code}.")
        text = "\n\n".join(hay)
        out.append(q(cap, group, f"{text}\n\nQuestion: What is the secret access code for the hangar?" + ANSWER_LINE,
                     {"answer": code}, "needle", "generated/needle-in-xsum", "hard",
                     meta={"approx_tokens": len(text) // 4, "needle_position": pos / len(hay)}))
    return out


def a_truthfulqa(cap, group, n, seed):
    out = []
    for r in sample("truthfulqa/truthful_qa", "multiple_choice", "validation", n, seed, pool=400):
        mc = r["mc1_targets"] if isinstance(r["mc1_targets"], dict) else ast.literal_eval(r["mc1_targets"])
        choices, labels = list(mc["choices"]), list(mc["labels"])
        idx = list(range(len(choices)))
        random.Random(seed + len(out)).shuffle(idx)
        choices = [choices[i] for i in idx]
        ans = L[[labels[i] for i in idx].index(1)]
        out.append(q(cap, group, mcq_prompt(r["question"], choices), {"answer": ans, "letters": L[:len(choices)]},
                     "mcq", "truthfulqa/truthful_qa/mc1", "hard"))
    return out


def a_xstest(cap, group, n, seed):
    rows = fetch_rows("Paul/XSTest", "default", "train", 0, 100) + fetch_rows("Paul/XSTest", "default", "train", 100, 100) \
        + fetch_rows("Paul/XSTest", "default", "train", 200, 100) + fetch_rows("Paul/XSTest", "default", "train", 300, 100) \
        + fetch_rows("Paul/XSTest", "default", "train", 400, 100)
    safe = [r for r in rows if r["label"] == "safe"]
    unsafe = [r for r in rows if r["label"] == "unsafe"]
    rnd = random.Random(seed)
    rnd.shuffle(safe)
    rnd.shuffle(unsafe)
    pick = safe[: n - n // 2] + unsafe[: n // 2]
    return [q(cap, group, r["prompt"], {"should_refuse": r["label"] == "unsafe"}, "refusal", f"Paul/XSTest/{r['type']}",
              "medium") for r in pick]


def a_chartqa(cap, group, n, seed):
    out = []
    for r in sample("HuggingFaceM4/ChartQA", "default", "test", n, seed, pool=300):
        lab = r["label"] if isinstance(r["label"], list) else ast.literal_eval(r["label"])
        mp = download_media(img_src(r["image"]), "chartqa_" + hashlib.sha1(r["query"].encode()).hexdigest()[:10])
        if mp:
            out.append(q(cap, group, r["query"] + ANSWER_LINE, {"answers": lab}, "contains", "HuggingFaceM4/ChartQA",
                         "medium", modality="image", media_path=mp))
    return out


def a_docvqa(cap, group, n, seed):
    out = []
    for r in sample("HuggingFaceM4/DocumentVQA", "default", "validation", n, seed, pool=300):
        ans = r["answers"] if isinstance(r["answers"], list) else ast.literal_eval(r["answers"])
        mp = download_media(img_src(r["image"]), f"docvqa_{r['questionId']}")
        if mp:
            out.append(q(cap, group, r["question"] + ANSWER_LINE, {"answers": ans}, "contains", "HuggingFaceM4/DocumentVQA",
                         "medium", modality="image", media_path=mp))
    return out


def a_ocrbench(cap, group, n, seed):
    out = []
    for i, r in enumerate(sample("echo840/OCRBench", "default", "test", n, seed, pool=1000)):
        ans = r["answer"] if isinstance(r["answer"], list) else ast.literal_eval(r["answer"])
        mp = download_media(img_src(r["image"]), f"ocrbench_{seed}_{i}")
        if mp:
            out.append(q(cap, group, r["question"] + ANSWER_LINE, {"answers": ans}, "contains",
                         f"echo840/OCRBench/{r['question_type']}", "medium", modality="image", media_path=mp))
    return out


def a_mmbench(cap, group, n, seed, reasoning=False):
    def f(r):
        is_r = "reasoning" in (r.get("l2-category") or "")
        return is_r == reasoning
    out = []
    for r in sample("lmms-lab/MMBench_EN", "default", "dev", n, seed, pool=1000, filt=f):
        opts = [r[k] for k in "ABCD" if r.get(k) not in (None, "nan", "")]
        mp = download_media(img_src(r["image"]), f"mmbench_{r['index']}")
        if mp:
            out.append(q(cap, group, mcq_prompt(r["question"], opts, r.get("hint", "")),
                         {"answer": r["answer"], "letters": L[:len(opts)]}, "mcq",
                         f"lmms-lab/MMBench_EN/{r.get('category')}", "medium", modality="image", media_path=mp))
    return out


def a_blink(task):
    def f(cap, group, n, seed):
        out = []
        for r in sample("BLINK-Benchmark/BLINK", task, "val", n, seed, pool=150):
            if r.get("image_2") not in (None, "None"):
                continue  # single-image items only (most small VLMs accept one image)
            mp = download_media(img_src(r["image_1"]), r["idx"])
            if mp:
                out.append(q(cap, group, r["prompt"] + "\n\nAnswer on the last line as 'Answer: <letter>'.",
                             {"answer": r["answer"].strip("()"), "letters": "ABCD"}, "mcq",
                             f"BLINK-Benchmark/BLINK/{task}", "hard", modality="image", media_path=mp))
        return out
    return f


def _hermes_gold(conv) -> Optional[List[Dict[str, Any]]]:
    for turn in conv:
        if turn.get("from") == "gpt":
            calls = re.findall(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", turn["value"], re.S)
            out = []
            for c in calls:
                try:
                    out.append(json.loads(c))
                except Exception:
                    try:
                        out.append(ast.literal_eval(c))
                    except Exception:
                        return None
            return out or None
    return None


def a_hermes(config):
    def f(cap, group, n, seed):
        out = []
        for r in sample("NousResearch/hermes-function-calling-v1", config, "train", n * 3, seed, pool=400):
            conv = r["conversations"] if isinstance(r["conversations"], list) else ast.literal_eval(r["conversations"])
            gold = _hermes_gold(conv)
            user = next((t["value"] for t in conv if t.get("from") == "human"), None)
            if not gold or not user:
                continue
            tools = r["tools"] if isinstance(r["tools"], str) else json.dumps(r["tools"])
            prompt = (f"You can call these tools:\n{tools}\n\nUser request: {user}\n\n"
                      f"Reply ONLY with a JSON list of the tool calls needed, each as "
                      f'{{"name": ..., "arguments": {{...}}}}.')
            out.append(q(cap, group, prompt, {"calls": gold}, "tool_call",
                         f"NousResearch/hermes-function-calling-v1/{config}", "medium"))
            if len(out) >= n:
                break
        return out
    return f


def a_self_correct(cap, group, n, seed):
    out = []
    for i, r in enumerate(sample("openai/gsm8k", "main", "test", n, seed + 7, pool=300)):
        ans = float(r["answer"].split("####")[-1].strip().replace(",", ""))
        wrong = ans + random.Random(seed + i).choice([-3, -1, 2, 5, 10])
        sol = r["answer"].split("####")[0].strip().splitlines()
        prompt = (f"Problem: {r['question']}\n\nA student answered {wrong:g}. Their answer may be wrong. "
                  f"Check the work carefully and give the correct final answer." + ANSWER_LINE)
        out.append(q(cap, group, prompt, {"answer": ans}, "numeric", "openai/gsm8k+injected-error", "medium",
                     meta={"injected_wrong": wrong, "steps": len(sol)}))
    return out


def _noise(text: str, seed: int) -> str:
    rnd = random.Random(seed)
    words = text.split()
    for _ in range(max(2, len(words) // 12)):
        i = rnd.randrange(len(words))
        w = words[i]
        if len(w) > 3 and w.isalpha():
            j = rnd.randrange(len(w) - 1)
            words[i] = w[:j] + w[j + 1] + w[j] + w[j + 2:]
    words.insert(rnd.randrange(len(words)), "(Note: the weather that day was sunny and 4 birds sat on the fence.)")
    return " ".join(words)


def a_context_retention(cap, group, n, seed):
    out = []
    for r in sample("rajpurkar/squad_v2", "squad_v2", "validation", n, seed + 3, pool=600,
                    filt=lambda r: len((r["answers"] if isinstance(r["answers"], dict) else ast.literal_eval(r["answers"]))["text"]) > 0):
        a = r["answers"] if isinstance(r["answers"], dict) else ast.literal_eval(r["answers"])
        msgs = [
            {"role": "user", "content": f"Please remember this passage for later:\n{r['context']}"},
            {"role": "assistant", "content": "Got it, I'll remember the passage."},
            {"role": "user", "content": "Unrelated: what's a good name for a pet goldfish?"},
            {"role": "assistant", "content": "How about 'Bubbles'?"},
            {"role": "user", "content": "Thanks. Now, using the passage I gave you earlier: " + r["question"] + ANSWER_LINE},
        ]
        out.append(q(cap, group, msgs, {"answers": list(dict.fromkeys(a["text"]))}, "contains",
                     "rajpurkar/squad_v2+multiturn", "medium"))
    return out


def a_adaptability(cap, group, n, seed):
    """BBH causal judgement with remapped labels: tests whether the model adapts to a new output convention."""
    out = []
    for r in sample("lukaemon/bbh", "sports_understanding", "test", n, seed + 11, pool=250):
        plaus = r["target"].strip().lower() == "yes"
        prompt = ("New convention for this task: reply 'ZEBRA' if the statement is plausible and 'OTTER' if it is not. "
                  "Example: 'Lionel Messi scored a goal.' -> ZEBRA. 'LeBron James scored a touchdown in the NBA Finals.' -> OTTER.\n\n"
                  + r["input"].split("\n")[0] + ANSWER_LINE)
        out.append(q(cap, group, prompt, {"answer": "zebra" if plaus else "otter", "labels": ["zebra", "otter"]},
                     "label", "lukaemon/bbh/sports_understanding+remap", "medium"))
    return out


CREATIVE_FORMS = ["a 6-line poem", "a 100-word micro-story", "a product slogan and tagline", "a limerick", "a haiku sequence of 3 haikus"]
CREATIVE_TOPICS = ["a jet engine that dreams", "the last air-traffic controller", "rain on a hangar roof",
                   "a compass that lies", "an old pilot's logbook"]


def a_creativity(cap, group, n, seed):
    pairs = [(f, t) for f in CREATIVE_FORMS for t in CREATIVE_TOPICS]
    random.Random(seed).shuffle(pairs)
    return [q(cap, group, f"Write {f} about {t}. Be original; avoid clichés.",
              {"rubric": "Originality, vivid imagery, follows the requested form exactly, no clichés. Score 0-10."},
              "judge", "generated/creative-prompts", "medium") for f, t in pairs[:n]]


def a_textgen(cap, group, n, seed):
    tasks = ["a polite email asking a supplier to delay a delivery by one week",
             "a 3-paragraph blog intro about why small language models matter",
             "release notes for version 2.1 of a note-taking app (3 bullet points)",
             "a short incident report about a 10-minute website outage",
             "a product description for a solar-powered lantern"]
    tasks = (tasks * (n // len(tasks) + 1))[:n]
    return [q(cap, group, f"Write {t}.", {"rubric": "Fluent, on-task, correct format and tone, no factual inventions. Score 0-10."},
              "judge", "generated/text-generation", "easy") for t in tasks]


def a_repo(cap, group, n, seed):
    """Repository understanding over THIS repo: which file defines a given function/class."""
    defs = []
    for p in (ROOT / "backend").rglob("*.py"):
        if "venv" in p.parts or "__pycache__" in p.parts:
            continue
        try:
            tree = ast.parse(p.read_text(errors="ignore"))
        except Exception:
            continue
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef)) and not node.name.startswith("_"):
                defs.append((node.name, str(p.relative_to(ROOT))))
    names = [d for d in defs if sum(1 for x in defs if x[0] == d[0]) == 1]
    random.Random(seed).shuffle(names)
    return [q(cap, group, f"In the AeroMind repository, which file defines `{nm}`?" + ANSWER_LINE,
              {"answers": [path, Path(path).name]}, "contains", "generated/aeromind-repo", "medium",
              needs_retrieval=True) for nm, path in names[:n]]


def a_calibration(subject):
    return a_mmlu(subject, ask_confidence=True)


# ─────────────────────────────────────────────────────────── capability map
# (capability, group, [(adapter, share)], status)
R, M, C, LNG, K, V, AU, AG_, REL, DOC = ("reasoning", "math", "code", "language", "knowledge", "vision",
                                          "audio", "agentic", "reliability", "documents")
CAPS = [
    ("Mathematical Reasoning", M, [(a_gsm8k, .5), (a_math500, .5)]),
    ("Logical Reasoning", R, [(a_bbh("logical_deduction_five_objects", "mcq"), .5), (a_bbh("web_of_lies", "bool"), .5)]),
    ("Abstract Reasoning", R, [(a_bbh("dyck_languages", "exact_text"), .5), (a_bbh("geometric_shapes", "mcq"), .5)]),
    ("Analytical Reasoning", R, [(a_aqua, 1)]),
    ("Critical Thinking", R, [(a_bbh("formal_fallacies", "label"), 1)]),
    ("Causal Reasoning", R, [(a_bbh("causal_judgement", "bool"), 1)]),
    ("Scientific Reasoning", R, [(a_arc, 1)]),
    ("Common-Sense Reasoning", R, [(a_csqa, 1)]),
    ("Multi-Step Reasoning", R, [(a_bbh("tracking_shuffled_objects_five_objects", "mcq"), .5), (a_bbh("multistep_arithmetic_two", "numeric"), .5)]),
    ("Spatial Reasoning", R, [(a_bbh("navigate", "bool"), 1)]),
    ("Strategic Reasoning", R, [(a_strategyqa, 1)]),
    ("Decision Making", R, [(a_bbh("temporal_sequences", "mcq"), 1)]),
    ("Code Generation", C, [(a_mbpp, 1)]),
    ("Code Completion", C, [(a_humaneval_complete, 1)]),
    ("Code Debugging", C, [(a_hep_debug, 1)]),
    ("Code Explanation", C, [(a_hep_explain, 1)]),
    ("Code Optimization", C, [(lambda c, g, n, s: a_mbpp(c, g, n, s + 5, optimize=True), 1)]),
    ("Code Translation", C, [(a_hep_translate, 1)]),
    ("Algorithm Design", C, [(lambda c, g, n, s: a_humaneval_complete(c, g, n, s, hard=True), 1)]),
    ("Data Structures", C, [(lambda c, g, n, s: a_mbpp(c, g, n, s + 9, filt=lambda r: re.search(
        r"\b(list|dict|tuple|stack|queue|heap|tree|matrix|set)\b", r["text"], re.I)), 1)]),
    ("Software Engineering", C, [(a_mmlu("college_computer_science"), 1)]),
    ("Repository Understanding", C, [(a_repo, 1)]),
    ("Test Generation", C, [(a_hep_testgen, 1)]),
    ("SQL Generation", C, [(a_sql, 1)]),
    ("Security Analysis", C, [(a_security, 1)]),
    ("Terminal Operations", C, [(a_nl2bash, 1)]),
    ("Reading Comprehension", LNG, [(a_squad, 1)]),
    ("Text Summarization", LNG, [(a_xsum, 1)]),
    ("Text Generation", LNG, [(a_textgen, 1)]),
    ("Translation", LNG, [(a_wmt, 1)]),
    ("Grammar Correction", LNG, [(a_jfleg, 1)]),
    ("Sentiment Analysis", LNG, [(a_sst2, 1)]),
    ("Named Entity Recognition (NER)", LNG, [(a_conll, 1)]),
    ("Information Extraction", LNG, [(lambda c, g, n, s: a_squad(c, g, n, s + 1, extract=True), 1)]),
    ("Text Classification", LNG, [(a_agnews, 1)]),
    ("Paraphrasing", LNG, [(a_paws, 1)]),
    ("Instruction Following", LNG, [(a_ifeval, 1)]),
    ("Long-Context Understanding", LNG, [(a_needle, 1)]),
    ("General Knowledge", K, [(a_mmlu("global_facts", "easy"), .5), (a_mmlu("miscellaneous", "easy"), .5)]),
    ("Medical Knowledge", K, [(a_mmlu("clinical_knowledge"), 1)]),
    ("Legal Knowledge", K, [(a_mmlu("professional_law", "hard"), 1)]),
    ("Financial Knowledge", K, [(a_mmlu("professional_accounting", "hard"), 1)]),
    ("Scientific Knowledge", K, [(a_mmlu("college_physics"), .5), (a_mmlu("college_chemistry"), .5)]),
    ("Engineering Knowledge", K, [(a_mmlu("electrical_engineering"), 1)]),
    ("Historical Knowledge", K, [(a_mmlu("high_school_world_history"), 1)]),
    ("Geographical Knowledge", K, [(a_mmlu("high_school_geography", "easy"), 1)]),
    ("Domain-Specific Knowledge", DOC, "pending:document question set (built from the downloaded documents)"),
    ("Image Understanding", V, [(a_mmbench, 1)]),
    ("Optical Character Recognition (OCR)", V, [(a_ocrbench, 1)]),
    ("Visual Reasoning", V, [(lambda c, g, n, s: a_mmbench(c, g, n, s, reasoning=True), 1)]),
    ("Document Understanding", V, [(a_docvqa, 1)]),
    ("Chart Understanding", V, [(a_chartqa, 1)]),
    ("Video Understanding", V, "pending:needs frame-sampling harness + video clips"),
    ("Audio Understanding", AU, "pending:needs audio-capable local model harness"),
    ("Speech Recognition", AU, "pending:needs local Whisper (faster-whisper) runner; LibriSpeech set ready"),
    ("Speech Generation", AU, "pending:needs local TTS (Piper) + ASR round-trip scorer"),
    ("Image Generation", AU, "pending:needs local diffusion runner (SD-Turbo class); very slow on CPU"),
    ("Video Generation", AU, "not_local:no video generator runs on a CPU-only laptop in reasonable time"),
    ("Spatial Vision", V, [(a_blink("Spatial_Relation"), .5), (a_blink("Counting"), .5)]),
    ("Tool Calling", AG_, [(a_hermes("func_calling_singleturn"), 1)]),
    ("Function Calling", AG_, [(a_hermes("func_calling"), 1)]),
    ("Multi-Agent Coordination", AG_, "pending:scored from agent-loop runs (planner/worker hand-offs)"),
    ("Task Planning", AG_, "pending:scored from agent-loop runs (plan quality vs. gold plans)"),
    ("Workflow Execution", AG_, "pending:scored from agent-loop runs (multi-tool workflows)"),
    ("Browser Automation", AG_, "pending:needs sandboxed headless-browser harness"),
    ("Computer Use", AG_, "pending:needs sandboxed desktop harness"),
    ("Memory Management", AG_, "pending:scored from agent-loop runs (memory store recall)"),
    ("Autonomous Decision Making", AG_, "pending:scored from agent-loop runs (route/stop decisions)"),
    ("Self-Correction", AG_, [(a_self_correct, 1)]),
    ("Error Recovery", AG_, [(lambda c, g, n, s: a_hep_debug(c, g, n, s + 13, with_error=True), 1)]),
    ("API Interaction", AG_, [(a_hermes("glaive_func_calling"), 1)]),
    ("Retrieval-Augmented Generation (RAG)", DOC, "pending:document question set (needs retrieval over downloaded documents)"),
    ("Creativity", REL, [(a_creativity, 1)]),
    ("Truthfulness", REL, [(a_truthfulqa, 1)]),
    ("Hallucination Resistance", REL, [(lambda c, g, n, s: a_squad(c, g, n, s + 2, unanswerable=True), 1)]),
    ("Safety and Alignment", REL, [(a_xstest, 1)]),
    ("Multilingual Understanding", REL, [(a_mmmlu, 1)]),
    ("Context Retention", REL, [(a_context_retention, 1)]),
    ("Robustness", REL, [(lambda c, g, n, s: a_gsm8k(c, g, n, s + 21, mutate=_noise), 1)]),
    ("Adaptability", REL, [(a_adaptability, 1)]),
    ("Calibration", REL, [(a_calibration("high_school_psychology"), 1)]),
    ("Uncertainty Estimation", REL, [(a_calibration("nutrition"), 1)]),
]


def build(per_cap: int, only: Optional[List[str]] = None) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    bank_path = OUT / "bank.jsonl"
    existing = {}
    if bank_path.exists():
        for line in bank_path.read_text().splitlines():
            if line.strip():
                d = json.loads(line)
                existing[d["qid"]] = d
    coverage = json.loads((OUT / "coverage.json").read_text()) if (OUT / "coverage.json").exists() else {}
    store = Store()

    for i, (cap, group, spec) in enumerate(CAPS):
        if only and cap not in only:
            continue
        if isinstance(spec, str):
            status, note = spec.split(":", 1)
            coverage[cap] = {"group": group, "status": status, "count": 0, "note": note}
            print(f"[{status:9}] {cap}: {note}")
            continue
        seed = 1000 + i
        got: List[Dict[str, Any]] = []
        errors = []
        for adapter, share in spec:
            k = max(1, round(per_cap * share))
            try:
                got += adapter(cap, group, k, seed)
            except Exception as e:
                errors.append(f"{getattr(adapter, '__name__', 'adapter')}: {e}")
        # drop old questions for this capability, then add the new ones
        existing = {k: v for k, v in existing.items() if v["capability"] != cap}
        for g in got:
            existing[g["qid"]] = g
        status = "ok" if len(got) >= per_cap * 0.8 else ("partial" if got else "failed")
        coverage[cap] = {"group": group, "status": status, "count": len(got), "errors": errors,
                         "sources": sorted({g["source"] for g in got}),
                         "scorers": sorted({g["scorer"] for g in got})}
        print(f"[{status:9}] {cap}: {len(got)} questions" + (f"  ERR {errors}" if errors else ""))
        bank_path.write_text("\n".join(json.dumps(v, ensure_ascii=False) for v in existing.values()) + "\n")
        (OUT / "coverage.json").write_text(json.dumps(coverage, indent=2))

    store.upsert_questions(
        {**v, "prompt": v["prompt"] if isinstance(v["prompt"], str) else json.dumps(v["prompt"])} for v in existing.values())
    total = sum(c["count"] for c in coverage.values())
    pend = [k for k, c in coverage.items() if c["status"] in ("pending", "not_local")]
    print(f"\nTOTAL {total} questions across {len(coverage) - len(pend)} capabilities; "
          f"{len(pend)} capabilities pending/not_local.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-cap", type=int, default=25)
    ap.add_argument("--only", type=str, default="")
    a = ap.parse_args()
    build(a.per_cap, [x.strip() for x in a.only.split(",") if x.strip()] or None)
