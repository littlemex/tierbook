"""Item sets and the grader for the weight-edit loop. The example's choices, not the mechanism's.

Every item id is ``sha256:<digest of the question text>``, so tierbook compares an editor's development pool with the
held-out half by content as well as by id: a GSM8K training question and a test question that happen to be the same
text are caught even though their source ids differ.

Sets:

* ``dev``    -- what the editor may evaluate on: GSM8K train and MATH train. Written as a manifest the edited arm cites
               as ``consulted``.
* ``cert``   -- what tierbook certifies on: GSM8K test, MATH-500 and an MMLU-Pro sample. Never shown to the editor.

The grader is the caller's (tierbook never grades): the last ``\\boxed{...}`` in the answer, else the last number,
compared with the gold answer after a small normalisation. Multiple-choice items compare the chosen letter.

    python -I sets.py prepare --data DIR --out DIR
    python -I sets.py grade --calls calls.jsonl --items cert.jsonl --out outcomes.jsonl
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import sys
from pathlib import Path

GRADER = "weight-edit-loop/sets.py:grade v1"

#: Where the public sets come from. Parquet files, read with pyarrow.
#: Where the public sets come from, at pinned revisions; deploy/data.sha256 holds each file's digest.
SOURCES = {
    "gsm8k-train": "https://huggingface.co/datasets/openai/gsm8k/resolve/740312add88f781978c0658806c59bc2815b9866/main/train-00000-of-00001.parquet",
    "gsm8k-test": "https://huggingface.co/datasets/openai/gsm8k/resolve/740312add88f781978c0658806c59bc2815b9866/main/test-00000-of-00001.parquet",
    "math500": "https://huggingface.co/datasets/HuggingFaceH4/MATH-500/resolve/6e4ed1a2a79af7d8630a6b768ec859cb5af4d3be/test.jsonl",
    "math-train": "https://huggingface.co/datasets/EleutherAI/hendrycks_math/resolve/21a5633873b6a120296cce3e2df9d5550074f4a3/{subject}/train-00000-of-00001.parquet",
    "mmlu-pro": "https://huggingface.co/datasets/TIGER-Lab/MMLU-Pro/resolve/b189ec765aa7ed75c8acfea42df31fdae71f97be/data/test-00000-of-00001.parquet",
}
MATH_SUBJECTS = ("algebra", "counting_and_probability", "geometry", "intermediate_algebra", "number_theory",
                 "prealgebra", "precalculus")

MATH_INSTRUCTION = "Solve the problem. Put the final answer in \\boxed{}."
MC_INSTRUCTION = "Answer the multiple-choice question. Put only the letter of the correct option in \\boxed{}."


def content_id(question: str) -> str:
    return "sha256:" + hashlib.sha256(question.strip().encode("utf-8")).hexdigest()


def math_prompt(question: str) -> str:
    return f"{question.strip()}\n\n{MATH_INSTRUCTION}"


def mc_prompt(question: str, options: list[str]) -> str:
    letters = "ABCDEFGHIJ"
    lines = [question.strip(), ""] + [f"{letters[i]}. {o}" for i, o in enumerate(options)]
    return "\n".join(lines) + f"\n\n{MC_INSTRUCTION}"


# --- normalisation and grading -------------------------------------------------------------------------------------

def last_boxed(text: str) -> str | None:
    """The content of the last ``\\boxed{...}``, braces balanced."""
    i = text.rfind("\\boxed")
    if i < 0:
        return None
    j = text.find("{", i)
    if j < 0:
        return None
    depth, k = 0, j
    while k < len(text):
        if text[k] == "{":
            depth += 1
        elif text[k] == "}":
            depth -= 1
            if depth == 0:
                return text[j + 1:k]
        k += 1
    return None


_NUM = re.compile(r"-?\d[\d,]*(?:\.\d+)?")
_PURE_NUM = re.compile(r"-?\d+(?:\.\d+)?")


def normalise(ans: str) -> str:
    s = ans.strip()
    s = s.replace("\\$", "").replace("$", "").replace("{,}", ",")
    s = re.sub(r"\\(?:text|mathrm|textbf|mathbf|textnormal)\{([^}]*)\}", r"\1", s)
    s = s.replace("\\left", "").replace("\\right", "").replace("\\!", "").replace("\\,", "").replace("\\ ", "")
    s = s.replace("dfrac", "frac").replace("tfrac", "frac").replace("^\\circ", "").replace("^{\\circ}", "")
    s = s.replace("\\%", "").replace("%", "").replace(" ", "")
    s = re.sub(r"^(?:x|y|n|k|a|b|m)=", "", s)
    s = s.rstrip(".")
    m = re.fullmatch(r"\(([A-J])\)", s)
    if m:
        s = m.group(1)
    if re.fullmatch(r"-?[\d,]+(?:\.\d+)?", s):
        s = s.replace(",", "")
        if "." in s:
            s = s.rstrip("0").rstrip(".")
    return s


def _number(s: str) -> float | None:
    """The leading number of a normalised answer, units after it ignored ('18dollars' -> 18)."""
    m = re.match(r"-?\d+(?:\.\d+)?", s.replace(",", ""))
    return float(m.group(0)) if m else None


_MC_STRICT = re.compile(r"answer is:?\s*\(?([A-J])\)?(?![A-Za-z])")


def extract(text: str, kind: str) -> str | None:
    boxed = last_boxed(text)
    if kind == "mc":
        # the letter comes from the box, or a strict "answer is (X)"; prose words are never read as choices
        if boxed is not None:
            m = re.fullmatch(r"\s*(?:\\text\{)?\(?([A-J])\)?\}?\s*", boxed)
            return m.group(1) if m else None
        m = _MC_STRICT.findall(text)
        return m[-1] if m else None
    if boxed is not None:
        return normalise(boxed)
    nums = _NUM.findall(text)
    return normalise(nums[-1]) if nums else None


def is_correct(text: str, item: dict) -> bool:
    got = extract(text, item["kind"])
    if got is None:
        return False
    if item["kind"] == "mc":
        return got == item["answer"]
    gold = normalise(item["answer"])
    if got == gold:
        return True
    if _PURE_NUM.fullmatch(gold):
        # a numeric gold answer is compared as a number, so units or a currency sign in the box do not matter
        n = _number(got)
        return n is not None and abs(n - float(gold)) < 1e-9
    return False


def answer_text(response: dict) -> tuple[str, str]:
    """The visible answer and the finish reason of a chat completion. Reasoning is not the answer."""
    ch = (response.get("choices") or [{}])[0]
    msg = ch.get("message") or {}
    return str(msg.get("content") or ""), str(ch.get("finish_reason") or "")


def grade(calls, items: dict) -> list[dict]:
    """An outcome per answered call. A call cut off at the token limit with no final answer is rejected: the
    attempt was paid for and produced nothing gradable, and the declarations count it either way."""
    out = []
    for c in calls:
        if c.get("error") or not c.get("response"):
            continue
        text, finish = answer_text(c["response"])
        it = items[c["item"]]
        # an answer cut off at the token limit is rejected whatever it ends with, as the worker's evaluate does
        ok = finish != "length" and is_correct(text, it)
        reason = "" if ok else ("cut off at the token limit" if finish == "length" else "wrong or no final answer")
        out.append({"item": c["item"], "arm": c["arm"], "run": c.get("run", ""),
                    "outcome": "accepted" if ok else "rejected", "reason": reason, "grader": GRADER})
    return out


# --- preparation ---------------------------------------------------------------------------------------------------

def _parquet_rows(path: Path) -> list[dict]:
    import pyarrow.parquet as pq
    return pq.read_table(path).to_pylist()


def build(data: Path, *, mmlu_per_cat: int = 40, seed: int = 1) -> tuple[list[dict], list[dict]]:
    """(dev, cert) item lists from the downloaded files under ``data``."""
    dev, cert = [], []
    for r in _parquet_rows(data / "gsm8k-train.parquet"):
        dev.append({"source": "gsm8k-train", "kind": "math", "question": r["question"],
                    "answer": r["answer"].split("####")[-1].strip()})
    for subj in MATH_SUBJECTS:
        for r in _parquet_rows(data / f"math-train-{subj}.parquet"):
            gold = last_boxed(r["solution"])
            if gold is not None:
                dev.append({"source": f"math-train/{subj}", "kind": "math", "question": r["problem"],
                            "answer": gold})
    for r in _parquet_rows(data / "gsm8k-test.parquet"):
        cert.append({"source": "gsm8k-test", "task_type": "gsm8k", "kind": "math", "question": r["question"],
                     "answer": r["answer"].split("####")[-1].strip()})
    for line in (data / "math500.jsonl").read_text().splitlines():
        if line.strip():
            r = json.loads(line)
            cert.append({"source": "math500", "task_type": "math500", "kind": "math", "question": r["problem"],
                         "answer": r["answer"]})
    rng = random.Random(seed)
    by_cat: dict[str, list[dict]] = {}
    for r in _parquet_rows(data / "mmlu-pro.parquet"):
        by_cat.setdefault(r["category"], []).append(r)
    for cat in sorted(by_cat):
        rows = sorted(by_cat[cat], key=lambda r: r["question_id"])
        rng.shuffle(rows)
        for r in rows[:mmlu_per_cat]:
            cert.append({"source": f"mmlu-pro/{cat}", "task_type": "mmlu-pro", "kind": "mc",
                         "question": mc_prompt(r["question"], list(r["options"])), "answer": r["answer"],
                         "_mc": True})
    for it in dev + cert:
        it["item"] = content_id(it["question"])
        it["prompt"] = it["question"] if it.pop("_mc", False) else math_prompt(it["question"])
    # one id per content: a duplicated question inside a set is kept once
    return _dedupe(dev), _dedupe(cert)


def _dedupe(items: list[dict]) -> list[dict]:
    seen, out = set(), []
    for it in items:
        if it["item"] not in seen:
            seen.add(it["item"])
            out.append(it)
    return out


def write_jsonl(path: Path, rows) -> None:
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))


def manifest_rows(items) -> list[dict]:
    """tierbook's set-manifest lines: the id and the digest of the content the id was made from."""
    return [{"item": it["item"], "content_sha256": it["item"].split(":", 1)[1]} for it in items]


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("prepare")
    pr.add_argument("--data", required=True, help="directory holding the downloaded files (see SOURCES)")
    pr.add_argument("--out", required=True)
    pr.add_argument("--mmlu-per-category", type=int, default=40)
    g = sub.add_parser("grade")
    g.add_argument("--calls", required=True)
    g.add_argument("--items", required=True, nargs="+")
    g.add_argument("--out", required=True)
    a = p.parse_args(argv)
    if a.cmd == "prepare":
        out = Path(a.out)
        out.mkdir(parents=True, exist_ok=True)
        dev, cert = build(Path(a.data), mmlu_per_cat=a.mmlu_per_category)
        overlap = {i["item"] for i in dev} & {i["item"] for i in cert}
        if overlap:
            # the editor must never have been offered a certification item; drop it from the pool, say so
            dev = [i for i in dev if i["item"] not in overlap]
            print(f"dropped {len(overlap)} development items whose content is also a certification item",
                  file=sys.stderr)
        write_jsonl(out / "dev.jsonl", dev)
        write_jsonl(out / "cert.jsonl", cert)
        write_jsonl(out / "dev.manifest.jsonl", manifest_rows(dev))
        counts: dict[str, int] = {}
        for it in cert:
            counts[it["task_type"]] = counts.get(it["task_type"], 0) + 1
        print(f"dev {len(dev)} items; cert {len(cert)} items {counts}")
        return 0
    items: dict[str, dict] = {}
    for path in a.items:
        for line in open(path):
            if line.strip():
                it = json.loads(line)
                items[it["item"]] = it
    calls = [json.loads(line) for line in open(a.calls) if line.strip()]
    rows = grade(calls, items)
    write_jsonl(Path(a.out), rows)
    acc = sum(r["outcome"] == "accepted" for r in rows)
    print(f"graded {len(rows)} calls, {acc} accepted")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
