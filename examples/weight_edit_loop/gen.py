"""Generate answers for development items with vLLM, for the worker's ``evaluate``. One process per call, so every
evaluation reads the weights as they are on disk at that moment and nothing is cached across edits.

The harness is part of what is measured: ``think`` and ``nothink`` differ only in the chat template's
``enable_thinking``; sampling follows the model card's recommendation for each mode (HARNESSES below). The answer
graded is the text after the last ``</think>``; a thinking answer that never closes its thinking has no answer.
"""
from __future__ import annotations

import argparse
import json

#: The decoding settings per harness. A trajectory and every arm measured under the same name use these values.
HARNESSES = {
    "think": {"enable_thinking": True, "temperature": 0.6, "top_p": 0.95, "top_k": 20},
    "nothink": {"enable_thinking": False, "temperature": 0.7, "top_p": 0.8, "top_k": 20},
}


def split_answer(text: str, thinking: bool) -> str:
    for tok in ("<|im_end|>", "<|endoftext|>"):
        text = text.replace(tok, "")
    if "</think>" in text:
        return text.rsplit("</think>", 1)[1].strip()
    return "" if thinking else text.strip()


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--model", required=True)
    p.add_argument("--items", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--harness", choices=sorted(HARNESSES), required=True)
    p.add_argument("--max-tokens", type=int, default=4096)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--gpu-memory-utilization", type=float, default=0.6)
    a = p.parse_args(argv)
    from vllm import LLM, SamplingParams
    h = HARNESSES[a.harness]
    items = [json.loads(line) for line in open(a.items) if line.strip()]
    llm = LLM(model=a.model, dtype="bfloat16", gpu_memory_utilization=a.gpu_memory_utilization,
              max_model_len=a.max_tokens + 2048, enforce_eager=True, seed=a.seed, limit_mm_per_prompt={"image": 0, "video": 0},
              generation_config="vllm")  # the servers run with --generation-config vllm too: one set of settings
    # special tokens kept, so a </think> marked special is still in the text split_answer reads
    sp = SamplingParams(temperature=h["temperature"], top_p=h["top_p"], top_k=h["top_k"], max_tokens=a.max_tokens,
                        seed=a.seed, skip_special_tokens=False)
    msgs = [[{"role": "user", "content": it["prompt"]}] for it in items]
    outs = llm.chat(msgs, sp, chat_template_kwargs={"enable_thinking": h["enable_thinking"]}, use_tqdm=False)
    with open(a.out, "w") as f:
        for it, o in zip(items, outs):
            c = o.outputs[0]
            f.write(json.dumps({"item": it["item"], "text": c.text, "tokens": len(c.token_ids),
                                "finish_reason": c.finish_reason,
                                "answer": split_answer(c.text, h["enable_thinking"])}) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
