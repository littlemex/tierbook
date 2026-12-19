"""The GPU side of a weight-edit trajectory: it holds the weights, runs the editor's code over them, and answers a
bounded number of forward requests on development items only.

It is a small HTTP server (standard library) so the editor loop can run anywhere that reaches it. Every request and
its result is appended to ``<work>/calls.jsonl``; that log, not the editor's account of itself, is the record.

What it enforces, because the certificate depends on it rather than on the editor's good behaviour:

* only development items exist here: the certification set is never copied to this machine;
* a forward budget (generations and teacher-forced passes together) and an analysis budget;
* at ``finish``: shapes and dtypes unchanged, nothing non-finite, and no change outside the tensors the run allows;
  the saved file's SHA-256 is the arm's ``arm_artifact``.

Endpoints (POST, JSON): ``/status``, ``/python {code}``, ``/evaluate {n, seed, harness, max_tokens}``,
``/inspect {texts, targets?, modules?}``, ``/reset``, ``/finish``.

    python worker.py --base DIR --dev dev.jsonl --work DIR --port 8000 --forward-budget 50 --python-budget 300
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import time
import traceback
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

# not resolve(): a mounted ConfigMap is a symlink into a timestamped directory that a later update removes
HERE = Path(os.path.abspath(__file__)).parent
if str(HERE) not in sys.path:
    sys.path.append(str(HERE))
import sets  # noqa: E402

OUT_LIMIT = 12000


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class Budget(Exception):
    pass


class Worker:
    def __init__(self, base: Path, dev: list[dict], work: Path, *, forward_budget: int, python_budget: int,
                 frozen: tuple[str, ...], device: str = "cuda", gen_cmd: list[str] | None = None,
                 max_tokens: int = 4096, max_items: int = 512):
        import torch
        from safetensors.torch import load_file
        self.torch = torch
        self.base, self.work, self.dev = base, work, dev
        self.dev_by_id = {d["item"]: d for d in dev}
        self.forward_budget, self.python_budget = forward_budget, python_budget
        self.forward_used = self.python_used = 0
        self.max_tokens, self.max_items = max_tokens, max_items
        self.finished = False
        self.frozen = tuple(re.compile(f) for f in frozen)
        self.device = device
        self.gen_cmd = gen_cmd or [sys.executable, str(HERE / "gen.py")]
        work.mkdir(parents=True, exist_ok=True)
        self.files = sorted(base.glob("*.safetensors"))
        if not self.files:
            raise SystemExit(f"no safetensors under {base}")
        self.W: dict = {}
        self.owner: dict[str, str] = {}
        for f in self.files:
            for k, v in load_file(str(f), device=device).items():
                self.W[k], self.owner[k] = v, f.name
        # what the base directory holds besides the weights, digested before the editor runs anything: finish
        # refuses a result whose config, tokenizer or chat template differs from these
        self.base_files = {f.name: sha256_file(f) for f in sorted(base.iterdir()) if f.is_file()}
        self.base_digest = {k: self._tensor_digest(v) for k, v in self.W.items()}
        self.base_meta = {k: (tuple(v.shape), str(v.dtype)) for k, v in self.W.items()}
        self.ns = self._fresh_ns()
        self.ckpt_n = 0
        self.log = open(work / "calls.jsonl", "a")

    def _tensor_digest(self, t) -> str:
        return hashlib.sha256(t.detach().reshape(-1).contiguous().view(self.torch.uint8).cpu().numpy().tobytes()
                              ).hexdigest()

    def _fresh_ns(self) -> dict:
        import numpy as np
        return {"W": self.W, "torch": self.torch, "np": np, "dev": self.dev, "sets": sets,
                "names": sorted(self.W), "last_eval": None, "last_inspect": None, "__name__": "editor"}

    def _record(self, kind: str, req: dict, res: dict) -> None:
        self.log.write(json.dumps({"t": time.time(), "kind": kind, "request": req, "result": res}, default=str) + "\n")
        self.log.flush()

    # --- tools ---------------------------------------------------------------------------------------------------

    def status(self, _req=None) -> dict:
        return {"forward_used": self.forward_used, "forward_budget": self.forward_budget,
                "python_used": self.python_used, "python_budget": self.python_budget,
                "tensors": len(self.W), "parameters": int(sum(v.numel() for v in self.W.values())),
                "dev_items": len(self.dev), "frozen": [f.pattern for f in self.frozen]}

    def _open(self) -> None:
        if self.finished:
            raise Budget("the run is finished; its weights are saved and may not change")

    def python(self, req: dict) -> dict:
        self._open()
        if self.python_used >= self.python_budget:
            raise Budget(f"analysis budget spent ({self.python_budget})")
        self.python_used += 1
        buf = io.StringIO()
        ok = True

        def _alarm(*_):
            raise TimeoutError("code ran longer than 300 s")
        old = signal.signal(signal.SIGALRM, _alarm) if hasattr(signal, "SIGALRM") else None
        if old is not None:
            signal.alarm(300)
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf), self.torch.no_grad():
                exec(compile(req["code"], "<editor>", "exec"), self.ns)
        except BaseException:  # the editor's error is a result, not a crash of the worker
            ok = False
            buf.write(traceback.format_exc(limit=4))
        finally:
            if old is not None:
                signal.alarm(0)
                signal.signal(signal.SIGALRM, old)
        out = buf.getvalue()
        if len(out) > OUT_LIMIT:
            out = out[:OUT_LIMIT // 2] + f"\n... [{len(out) - OUT_LIMIT} characters cut] ...\n" + out[-OUT_LIMIT // 2:]
        return {"ok": ok, "output": out, "python_used": self.python_used}

    def _save(self, dest: Path) -> Path:
        from safetensors.torch import save_file
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(self.base, dest, ignore=shutil.ignore_patterns("*.safetensors", ".cache"))
        for f in self.files:
            part = {k: v.detach().contiguous() for k, v in self.W.items() if self.owner[k] == f.name}
            save_file(part, str(dest / f.name), metadata={"format": "pt"})
        return dest

    def _spend_forward(self) -> None:
        if self.forward_used >= self.forward_budget:
            raise Budget(f"forward budget spent ({self.forward_budget})")
        self.forward_used += 1

    def evaluate(self, req: dict) -> dict:
        self._open()
        n = int(req.get("n", 64))
        if not 1 <= n <= self.max_items:
            raise ValueError(f"n must be between 1 and {self.max_items}")
        rng = random.Random(int(req.get("seed", self.forward_used + 1)))
        ids = req.get("items") or [d["item"] for d in rng.sample(self.dev, min(n, len(self.dev)))]
        if len(ids) > self.max_items:
            raise ValueError(f"at most {self.max_items} items per request")
        unknown = [i for i in ids if i not in self.dev_by_id]
        if unknown:
            raise ValueError(f"{len(unknown)} item ids are not development items")
        self._spend_forward()  # only a request that will run is counted
        harness = req.get("harness", "think")
        self.ckpt_n += 1
        ck = self._save(self.work / "ckpt-eval")
        items_path = self.work / "eval-items.jsonl"
        sets.write_jsonl(items_path, [self.dev_by_id[i] for i in ids])
        out_path = self.work / f"eval-{self.forward_used:03d}.jsonl"
        cmd = self.gen_cmd + ["--model", str(ck), "--items", str(items_path), "--out", str(out_path),
                              "--harness", harness, "--max-tokens", str(self.max_tokens)]
        self.torch.cuda.empty_cache() if self.torch.cuda.is_available() else None
        t0 = time.time()
        p = subprocess.run(cmd, capture_output=True, text=True)
        if p.returncode != 0:
            # the pass did not run to the end: nothing was learned from it, so it is not counted
            self.forward_used -= 1
            return {"ok": False, "error": "the evaluation did not run and was not counted: " + p.stderr[-4000:],
                    "forward_used": self.forward_used}
        rows = [json.loads(line) for line in out_path.read_text().splitlines() if line.strip()]
        for r in rows:
            # cut off at the token limit counts as wrong, as the final grader counts it
            r["correct"] = r["finish_reason"] != "length" and sets.is_correct(r["answer"], self.dev_by_id[r["item"]])
        self.ns["last_eval"] = rows
        acc = sum(r["correct"] for r in rows) / len(rows)
        cut = sum(r["finish_reason"] == "length" for r in rows) / len(rows)
        examples = [{"item": r["item"], "correct": r["correct"], "finish_reason": r["finish_reason"],
                     "tokens": r["tokens"], "tail": r["text"][-600:]} for r in rows[:4]]
        return {"ok": True, "n": len(rows), "harness": harness, "accuracy": round(acc, 4),
                "cut_off_rate": round(cut, 4), "mean_tokens": round(sum(r["tokens"] for r in rows) / len(rows), 1),
                "seconds": round(time.time() - t0, 1), "examples": examples, "forward_used": self.forward_used,
                "note": "full rows are in last_eval inside the python namespace"}

    def inspect(self, req: dict) -> dict:
        """Teacher-forced pass on the current weights: per-sequence mean log-probability of ``targets`` given
        ``texts``, and, for named modules, the outputs kept in ``last_inspect`` for analysis."""
        self._open()
        if self.forward_used >= self.forward_budget:
            raise Budget(f"forward budget spent ({self.forward_budget})")
        import torch
        import transformers
        from transformers import AutoTokenizer
        ck = self._save(self.work / "ckpt-inspect")
        tok = AutoTokenizer.from_pretrained(str(ck))
        arch = json.loads((ck / "config.json").read_text())["architectures"][0]
        model, info = getattr(transformers, arch).from_pretrained(str(ck), torch_dtype=torch.bfloat16,
                                                                  output_loading_info=True)
        if info.get("missing_keys"):
            raise RuntimeError(f"{len(info['missing_keys'])} weights did not load, e.g. {info['missing_keys'][:3]}; "
                               "refusing to answer from a partly random model")
        model = model.to(self.device).eval()
        self._spend_forward()  # counted once the pass can run
        texts, targets = req["texts"][:64], req.get("targets")
        captured: dict[str, list] = {}
        hooks = []
        for name, mod in model.named_modules():
            if name in set(req.get("modules") or []):
                hooks.append(mod.register_forward_hook(
                    lambda m, i, o, name=name: captured.setdefault(name, []).append(
                        (o[0] if isinstance(o, tuple) else o).detach().float().cpu())))
        scores = []
        with torch.no_grad():
            for k, text in enumerate(texts):
                ids = tok(text, return_tensors="pt").input_ids.to(self.device)
                if targets:
                    tgt = tok(targets[k], return_tensors="pt", add_special_tokens=False).input_ids.to(self.device)
                    ids = torch.cat([ids, tgt], dim=1)
                logits = model(ids).logits.float()
                if targets:
                    lp = torch.log_softmax(logits[0, -tgt.shape[1] - 1:-1], -1).gather(1, tgt[0][:, None])
                    scores.append(float(lp.mean()))
        for h in hooks:
            h.remove()
        self.ns["last_inspect"] = {"scores": scores, "activations": captured}
        del model
        torch.cuda.empty_cache()
        return {"ok": True, "sequences": len(texts), "mean_target_logprob": scores,
                "modules_captured": {k: len(v) for k, v in captured.items()}, "forward_used": self.forward_used,
                "note": "activations are in last_inspect['activations'] inside the python namespace"}

    def reset(self, _req=None) -> dict:
        self._open()
        from safetensors.torch import load_file
        for f in self.files:
            for k, v in load_file(str(f), device=self.device).items():
                self.W[k].copy_(v)
        return {"ok": True, "note": "weights restored to the base; budgets are not refunded"}

    def changed(self) -> dict:
        out = {}
        for k, v in self.W.items():
            if self._tensor_digest(v) != self.base_digest[k]:
                b = None
                for f in self.files:
                    if self.owner[k] == f.name:
                        from safetensors import safe_open
                        with safe_open(str(f), "pt", device=self.device) as sf:
                            b = sf.get_tensor(k)
                # bitwise, so -0.0 against 0.0 counts as the change it is
                out[k] = (int((v.reshape(-1).view(self.torch.int16) != b.reshape(-1).view(self.torch.int16)).sum())
                          if b is not None and v.element_size() == 2 else int((v != b).sum()) if b is not None else -1)
        return out

    def finish(self, _req=None) -> dict:
        problems = []
        for k, v in self.W.items():
            if (tuple(v.shape), str(v.dtype)) != self.base_meta[k]:
                problems.append(f"{k}: shape or dtype changed")
            elif v.is_floating_point() and not bool(self.torch.isfinite(v).all()):
                problems.append(f"{k}: non-finite values")
        if set(self.W) != set(self.base_meta):
            problems.append("tensors added or removed")
        diff = self.changed()
        for k in diff:
            if any(f.search(k) for f in self.frozen):
                problems.append(f"{k}: changed, but it is frozen for this run")
        if problems:
            return {"ok": False, "problems": problems[:50]}
        if self.finished:
            return json.loads((self.work / "final.json").read_text())
        for name, digest in self.base_files.items():
            p = self.base / name
            if not p.exists() or sha256_file(p) != digest:
                problems.append(f"{name}: differs from the base as it was before the run")
        extra = {f.name for f in self.base.iterdir() if f.is_file()} - set(self.base_files)
        if extra:
            problems.append(f"files added to the base directory: {sorted(extra)}")
        if problems:
            return {"ok": False, "problems": problems[:50]}
        final = self._save(self.work / "final")
        # every file the server will read is named, not only the weights
        files = {f.name: sha256_file(f) for f in sorted(final.iterdir()) if f.is_file()}
        artifact = "sha256:" + hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
        res = {"ok": True, "path": str(final), "files": files, "arm_artifact": artifact,
               "changed_tensors": len(diff), "changed_values": int(sum(diff.values())),
               "total_values": int(sum(v.numel() for v in self.W.values())), "changed": diff,
               "forward_used": self.forward_used, "python_used": self.python_used}
        (self.work / "final.json").write_text(json.dumps(res, indent=1))
        self.finished = True
        if self.torch.cuda.is_available():
            for k in list(self.W):
                self.W[k] = self.W[k].cpu()
            self.torch.cuda.empty_cache()
        return res


def serve(worker: Worker, port: int) -> None:
    routes = {"/status": worker.status, "/python": worker.python, "/evaluate": worker.evaluate,
              "/inspect": worker.inspect, "/reset": worker.reset, "/finish": worker.finish}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("content-length") or 0)
            req = json.loads(self.rfile.read(n) or b"{}")
            fn = routes.get(self.path)
            if fn is None:
                code, res = 404, {"ok": False, "error": f"no route {self.path}"}
            else:
                try:
                    code, res = 200, fn(req)
                except Budget as e:
                    code, res = 200, {"ok": False, "error": str(e), "budget_spent": True}
                except Exception as e:  # noqa: BLE001
                    code, res = 200, {"ok": False, "error": f"{type(e).__name__}: {e}"}
            worker._record(self.path.strip("/"), req, res)
            body = json.dumps(res, default=str).encode()
            self.send_response(code)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    # one request at a time: the editor's code and the weights are shared state
    # loopback only: reached with kubectl port-forward, so no other pod in the cluster can run code here
    srv = HTTPServer(("127.0.0.1", port), H)
    print(f"worker on :{port}, {worker.status()}", flush=True)
    srv.serve_forever()


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--base", required=True)
    p.add_argument("--dev", required=True)
    p.add_argument("--work", required=True)
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--forward-budget", type=int, required=True)
    p.add_argument("--python-budget", type=int, required=True)
    p.add_argument("--max-tokens", type=int, default=4096, help="the harness's generation limit, fixed for the run")
    p.add_argument("--frozen", action="append", default=[],
                   help="regex of tensor names the run may not change (repeatable)")
    a = p.parse_args(argv)
    dev = [json.loads(line) for line in open(a.dev) if line.strip()]
    w = Worker(Path(a.base), dev, Path(a.work), forward_budget=a.forward_budget, python_budget=a.python_budget,
               frozen=tuple(a.frozen), max_tokens=a.max_tokens)
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
    serve(w, a.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
