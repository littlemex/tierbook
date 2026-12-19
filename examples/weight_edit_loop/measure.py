"""Send the certification items to each arm's OpenAI-compatible endpoint and write a call log ``tierbook ingest``
reads, plus each arm's measured rate.

Run it inside the cluster, next to the servers: a rate measured across a tunnel is the tunnel's rate. Arms run one
after another, each with the whole server to itself, at a fixed concurrency; ``rates.json`` records items, seconds and
the concurrency, so the rate it gives is a rate *at that offered load*, and is a lower bound on what the server can do.

arms.json:

    {"q35-0.8b-think": {"base_url": "http://q35-base:8000/v1", "model": "q35-base",
                         "harness": "think", "body": {"chat_template_kwargs": {"enable_thinking": true},
                         "temperature": 0.6, "top_p": 0.95, "top_k": 20, "max_tokens": 4096}}, ...}

    python -I measure.py --arms arms.json --items cert.jsonl --out calls.jsonl --rates rates.json --run r1
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone


def post(url: str, body: dict, timeout: float) -> tuple[int, dict, str]:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read()), ""
    except urllib.error.HTTPError as e:
        return e.code, {}, e.read().decode(errors="replace")[:300]
    except Exception as e:  # noqa: BLE001
        return 0, {}, f"{type(e).__name__}: {e}"


def measure_arm(arm: str, spec: dict, items: list[dict], *, run: str, concurrency: int, timeout: float,
                retries: int, sink) -> dict:
    url = spec["base_url"].rstrip("/") + "/chat/completions"
    lock = threading.Lock()

    def work(it):
        body = dict(spec.get("body") or {}, model=spec["model"],
                    messages=[{"role": "user", "content": it["prompt"]}])
        for k in range(retries + 1):
            t0 = time.time()
            status, resp, err = post(url, body, timeout)
            if status == 200 or (status and status < 500 and status != 429):
                break
            time.sleep(min(30, 2 ** k))
        row = {"item": it["item"], "task_type": it["task_type"], "arm": arm, "run": run,
               "latency_s": round(time.time() - t0, 4), "observed_at": datetime.now(timezone.utc).isoformat(),
               "label_source": "dataset"}
        if status == 200:
            row["response"] = resp
        else:
            row["error"] = err or f"HTTP {status}"
        with lock:
            sink.write(json.dumps(row) + "\n")
            sink.flush()
        return row

    t0 = time.time()
    with ThreadPoolExecutor(concurrency) as ex:
        rows = list(ex.map(work, items))
    secs = time.time() - t0
    ok = sum("response" in r for r in rows)
    return {"arm": arm, "items": len(rows), "answered": ok, "seconds": round(secs, 1), "concurrency": concurrency,
            "attempts_per_hour": round(len(rows) / secs * 3600, 1),
            "measured_at": datetime.now(timezone.utc).isoformat(),
            "note": "a rate at this offered load with the server to itself; a lower bound on its capacity"}


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--arms", required=True)
    p.add_argument("--only", default="", help="comma list of arms to run")
    p.add_argument("--items", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--rates", required=True)
    p.add_argument("--run", required=True)
    p.add_argument("--concurrency", type=int, default=64)
    p.add_argument("--timeout", type=float, default=1800)
    p.add_argument("--retries", type=int, default=3)
    a = p.parse_args(argv)
    arms = json.load(open(a.arms))
    wanted = [x for x in a.only.split(",") if x] or list(arms)
    items = [json.loads(line) for line in open(a.items) if line.strip()]
    rates = {}
    with open(a.out, "a") as sink:
        for arm in wanted:
            print(f"{arm}: {len(items)} items at concurrency {a.concurrency}", file=sys.stderr, flush=True)
            rates[arm] = measure_arm(arm, arms[arm], items, run=a.run, concurrency=a.concurrency,
                                     timeout=a.timeout, retries=a.retries, sink=sink)
            print(json.dumps(rates[arm]), file=sys.stderr, flush=True)
            json.dump(rates, open(a.rates, "w"), indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
