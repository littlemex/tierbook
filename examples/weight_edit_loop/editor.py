"""Drive one weight-edit trajectory: an editor model, reached through Amazon Bedrock's Converse API, edits the
weights the worker holds, with the worker's tools and budgets, until it finishes or a declared spending cap is hit.

Converse is used because it serves the two editor families this example runs (OpenAI's and Anthropic's) through one
request shape. What the run writes, all under ``--out``:

* ``transcript.jsonl`` -- every request and response, as sent and received;
* ``bill.json``        -- tokens per kind and their price, from the price file the caller declares; its ``usd`` is the
                          arm's ``one_off_usd`` (what the lesson cost, amortised by tierbook over a declared horizon);
* ``provenance.json``  -- tierbook's provenance for the edited arm: its ``arm_artifact`` and how it was made;
* ``summary.json``     -- the stop reason, the budgets used, the worker's ``finish`` result.

The editor never sees a certification item: the worker holds only the development pool.

    python -I editor.py --worker http://127.0.0.1:8000 --model-id global.openai.gpt-6.2-astra \
        --arm q35-0.8b-wsp-astra --prices prices.json --cap-usd 40 --out runs/astra
"""
from __future__ import annotations

import argparse
import hashlib
import json
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

SYSTEM = """You are editing the weights of a small language model directly. There is no gradient and no training: \
you read the weights, write Python that changes them, and check the effect with a limited number of forward requests.

The model: {base}. It answers math word problems and competition problems; it is evaluated with the "{harness}" \
harness (chat template enable_thinking={thinking}, the model card's sampling, at most {max_tokens} new tokens; \
an answer that runs out of tokens before finishing counts as wrong). Your goal is to raise its accuracy on unseen \
problems of this kind under that harness, without breaking it elsewhere.

Tools:
- python: runs code in a persistent namespace on the GPU worker. `W` maps tensor names to the model's live tensors \
(bfloat16, on the GPU); edit them in place (`W[name].add_(delta)`, `W[name][i, j] = ...`). Also `torch`, `np`, \
`names`, `dev` (the development problems you may use, with answers), `last_eval`, `last_inspect`. Output is cut at \
about 12,000 characters. Budget: {python_budget} calls.
- evaluate: generates answers for n development problems with the current weights and reports accuracy, the cut-off \
rate and a few examples; the full rows land in `last_eval`. Budget, shared with inspect: {forward_budget} calls.
- inspect: a teacher-forced pass; mean log-probability of targets given texts, and outputs of named modules into \
`last_inspect`.
- reset: restores the original weights (budgets are not refunded).
- finish: validates and saves the current weights as the result and ends the run. If no edit helps, reset first and \
finish with the original weights; that is a valid result.

Rules: token embeddings, the output head and the vision tower are frozen ({frozen}); finish refuses a change there. \
Shapes and dtypes may not change. Only the development problems exist on the worker; do not try to obtain any other \
evaluation data. Development accuracy you measure is optimistic because you choose on it; the result will be judged \
afterwards on problems you never see."""

TOOLS = [
    ("python", "Run Python in the persistent namespace on the worker.",
     {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}),
    ("evaluate", "Generate and grade answers for n development problems with the current weights.",
     {"type": "object", "properties": {"n": {"type": "integer", "minimum": 1, "maximum": 512},
                                       "seed": {"type": "integer"},
                                       "items": {"type": "array", "items": {"type": "string"}}},
      "required": ["n"]}),
    ("inspect", "Teacher-forced pass: target log-probabilities and named module outputs.",
     {"type": "object", "properties": {"texts": {"type": "array", "items": {"type": "string"}},
                                       "targets": {"type": "array", "items": {"type": "string"}},
                                       "modules": {"type": "array", "items": {"type": "string"}}},
      "required": ["texts"]}),
    ("status", "Budgets used and the model's size.", {"type": "object", "properties": {}}),
    ("reset", "Restore the original weights.", {"type": "object", "properties": {}}),
    ("finish", "Validate and save the current weights as the result, and end the run.",
     {"type": "object", "properties": {"note": {"type": "string"}}}),
]


def call_worker(base: str, route: str, body: dict, timeout: float = 7200, refused_retries: int = 24,
                wait: float = 5.0) -> dict:
    """One call to the worker. A refused connection (the tunnel to the worker is being re-opened) is retried, since
    the request never reached the worker; anything else is not, so a call that may have run is never run twice."""
    for attempt in range(refused_retries + 1):
        req = urllib.request.Request(base.rstrip("/") + "/" + route, data=json.dumps(body).encode(),
                                     headers={"content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.URLError as e:
            if not isinstance(e.reason, ConnectionRefusedError) or attempt == refused_retries:
                raise
            time.sleep(wait)
    raise AssertionError("unreachable")


class Bill:
    """Tokens per kind, priced from the caller's declared price file (USD per million tokens)."""

    KINDS = ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheWriteInputTokens")

    def __init__(self, prices: dict, model_id: str):
        if model_id not in prices:
            raise SystemExit(f"no declared price for {model_id}; the bill cannot be stated without one")
        self.price, self.model_id = prices[model_id], model_id
        missing = [k for k in ("inputTokens", "outputTokens", "source") if k not in self.price]
        if missing:
            raise SystemExit(f"price for {model_id} lacks {missing}")
        self.tokens = {k: 0 for k in self.KINDS}

    def add(self, usage: dict) -> None:
        for k in self.KINDS:
            self.tokens[k] += int(usage.get(k) or 0)

    @property
    def usd(self) -> float:
        p = self.price
        return sum(self.tokens[k] * float(p.get(k, p["inputTokens"])) for k in self.KINDS) / 1e6

    def to_json(self) -> dict:
        return {"model_id": self.model_id, "tokens": self.tokens, "usd_per_mtok": self.price, "usd": round(self.usd, 6)}


def run(a, client, worker=call_worker) -> dict:
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    prices = json.loads(Path(a.prices).read_text())
    bill = Bill(prices, a.model_id)
    status = worker(a.worker, "status", {})
    system = SYSTEM.format(base=a.base_name, harness=a.harness, thinking=a.harness == "think",
                           max_tokens=a.max_tokens, python_budget=status["python_budget"],
                           forward_budget=status["forward_budget"], frozen=", ".join(status["frozen"]) or "none")
    tool_config = {"tools": [{"toolSpec": {"name": n, "description": d, "inputSchema": {"json": s}}}
                             for n, d, s in TOOLS]}
    messages = [{"role": "user", "content": [{"text": f"Begin. Worker status: {json.dumps(status)}"}]}]
    extra = json.loads(a.extra) if a.extra else None
    transcript = open(out / "transcript.jsonl", "a")
    stop, finish_result, turns = None, None, 0
    stop_at = None
    if getattr(a, "stop_at", ""):
        when = datetime.fromisoformat(a.stop_at)
        if when.tzinfo is None:
            raise SystemExit(f"--stop-at {a.stop_at!r} has no UTC offset")
        stop_at = when.timestamp()
    next_turn_worst = a.max_output_tokens * float(bill.price["outputTokens"]) / 1e6
    while stop is None:
        if turns >= a.max_turns:
            stop = "max turns"
            break
        if stop_at is not None and time.time() >= stop_at:
            stop = f"time limit {a.stop_at}"
            break
        turns += 1
        if a.cache_point:
            # one moving cache point on the newest message; providers cap how many a request may carry
            for m in messages[:-1]:
                m["content"] = [b for b in m["content"] if "cachePoint" not in b]
            last = messages[-1]["content"]
            if not any("cachePoint" in b for b in last):
                if last and "toolResult" in last[-1]:
                    # some providers refuse a cache point straight after a tool result; a text block between is
                    # accepted by both families this example runs
                    last.append({"text": "(end of tool results)"})
                last.append({"cachePoint": {"type": "default"}})
        req = dict(modelId=a.model_id, system=[{"text": system}], messages=messages, toolConfig=tool_config,
                   inferenceConfig={"maxTokens": a.max_output_tokens})
        if extra:
            req["additionalModelRequestFields"] = extra
        if bill.usd + next_turn_worst >= a.cap_usd:
            stop = f"spending cap {a.cap_usd} USD: the next turn could pass it"
            break
        t0 = time.time()
        try:
            resp = client.converse(**req)
        except Exception as e:  # noqa: BLE001 -- throttling past retries, a context limit: end the run, keep the record
            stop = f"error: {type(e).__name__}: {str(e)[:300]}"
            break
        usage = resp.get("usage") or {}
        bill.add(usage)
        # the next request carries at least this one's input plus what came back; price it before sending
        ctx = sum(int(usage.get(k) or 0) for k in Bill.KINDS)
        next_turn_worst = (ctx * float(bill.price["inputTokens"]) +
                           a.max_output_tokens * float(bill.price["outputTokens"])) / 1e6
        msg = resp["output"]["message"]
        transcript.write(json.dumps({"turn": turns, "seconds": round(time.time() - t0, 1),
                                     "stopReason": resp.get("stopReason"), "usage": resp.get("usage"),
                                     "message": msg}, default=str) + "\n")
        transcript.flush()
        messages.append(msg)  # unchanged, reasoning blocks included: the next request must carry them as returned
        uses = [b["toolUse"] for b in msg["content"] if "toolUse" in b]
        if bill.usd >= a.cap_usd:
            stop = f"spending cap {a.cap_usd} USD reached"
            break
        if not uses:
            if resp.get("stopReason") == "max_tokens":
                messages.append({"role": "user", "content": [{"text": "Your reply was cut off; continue."}]})
                continue
            messages.append({"role": "user", "content": [{"text": "Use a tool, or call finish to end the run."}]})
            continue
        results = []
        for u in uses:
            name, args = u["name"], u.get("input") or {}
            if finish_result is not None:
                # nothing runs after a successful finish: the saved weights are the result
                results.append({"toolResult": {"toolUseId": u["toolUseId"], "status": "error",
                                               "content": [{"text": "not run: the run already finished"}]}})
                continue
            try:
                res = worker(a.worker, name, args)
            except Exception as e:  # noqa: BLE001
                res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            if name == "finish" and res.get("ok"):
                finish_result, stop = res, "finished"
            text = json.dumps({k: v for k, v in res.items() if k != "changed"}, default=str)[:8000]
            results.append({"toolResult": {"toolUseId": u["toolUseId"], "content": [{"text": text}],
                                           "status": "success" if res.get("ok", True) else "error"}})
        if finish_result is None and any(n in ("evaluate", "inspect") for n in (u["name"] for u in uses)):
            st = worker(a.worker, "status", {})
            if st["forward_used"] >= st["forward_budget"]:
                results.append({"text": "The forward budget is spent. Keep or reset the weights, then finish."})
        messages.append({"role": "user", "content": results})
    if finish_result is None:
        # the run ended without the editor finishing: keep the weights as they are, validated the same way
        finish_result = worker(a.worker, "finish", {"note": f"closed by the loop: {stop}"})
    (out / "bill.json").write_text(json.dumps(bill.to_json(), indent=1))
    tsha = hashlib.sha256((out / "transcript.jsonl").read_bytes()).hexdigest()
    summary = {"stop": stop, "turns": turns, "bill": bill.to_json(), "finish": finish_result,
               "transcript_sha256": tsha}
    (out / "summary.json").write_text(json.dumps(summary, indent=1, default=str))
    if finish_result.get("ok"):
        prov = {"format": 1, "arm": a.arm, "arm_artifact": finish_result["arm_artifact"], "trained_on": [],
                "trainer": {"kind": "weight-space-programming", "editor_model": a.model_id,
                            "base": a.base_name, "harness": a.harness, "max_tokens": a.max_tokens,
                            "forward_used": finish_result.get("forward_used"),
                            "python_used": finish_result.get("python_used"),
                            "files": finish_result.get("files"),
                            "changed_values": finish_result.get("changed_values"),
                            "total_values": finish_result.get("total_values"),
                            "stop": stop, "editor_usd": round(bill.usd, 6),
                            "transcript_sha256": tsha}}
        (out / "provenance.json").write_text(json.dumps(prov, indent=1))
    return summary


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--worker", required=True)
    p.add_argument("--model-id", required=True, help="a Bedrock model or inference profile id")
    p.add_argument("--region", default="us-east-1")
    p.add_argument("--profile", default=None)
    p.add_argument("--arm", required=True, help="the arm name the edited model will be measured under")
    p.add_argument("--base-name", default="Qwen/Qwen3.5-0.8B")
    p.add_argument("--harness", default="think")
    p.add_argument("--max-tokens", type=int, default=4096, help="the harness's generation limit, told to the editor")
    p.add_argument("--prices", required=True, help="JSON: model id -> USD per million tokens per kind, with source")
    p.add_argument("--cap-usd", type=float, required=True)
    p.add_argument("--max-turns", type=int, default=400)
    p.add_argument("--max-output-tokens", type=int, default=32000)
    p.add_argument("--extra", default="", help="JSON for additionalModelRequestFields")
    p.add_argument("--cache-point", action="store_true", help="mark the newest message as a prompt-cache point")
    p.add_argument("--stop-at", default="", help="ISO time with offset; no new turn starts after it and the loop finishes")
    p.add_argument("--out", required=True)
    a = p.parse_args(argv)
    import boto3
    from botocore.config import Config
    sess = boto3.Session(profile_name=a.profile, region_name=a.region)
    client = sess.client("bedrock-runtime", config=Config(read_timeout=900, retries={"max_attempts": 6,
                                                                                         "mode": "adaptive"}))
    s = run(a, client)
    print(json.dumps({k: s[k] for k in ("stop", "turns", "bill")}, indent=1))
    return 0 if s["finish"].get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
