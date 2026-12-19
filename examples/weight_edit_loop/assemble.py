"""Write the run's ``candidates.json`` and ``declarations.json`` from what was measured and declared.

Every number here is either measured in this run (the rates, the editor's bill, the editing GPU hours) or declared
by the caller with its source (the node's hourly price, the GPU share, the horizon, the floors). Nothing is defaulted.

    python -I assemble.py --rates rates.json --arms arms.json --node-usd-per-hour 12.3 \
        --node-price-source "AWS price list, g7.48xlarge eu-south-2 on-demand, read 2026-12-19" --node-gpus 8 \
        --gpus q35-0.8b-think=1 ... --edited q35-0.8b-wsp-astra=runs/astra:2.4 ... \
        --dev-manifest sets/dev.manifest.jsonl --horizon 1000000 --floor gsm8k=0.6 ... --out-dir run/
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def kv(pairs, cast=str) -> dict:
    out = {}
    for p in pairs or []:
        k, _, v = p.partition("=")
        if not v:
            raise SystemExit(f"{p!r} is not NAME=VALUE")
        out[k] = cast(v)
    return out


def assemble(a) -> tuple[dict, dict]:
    rates = json.loads(Path(a.rates).read_text())
    arms = json.loads(Path(a.arms).read_text())
    gpus = kv(a.gpus, float)
    edited = {}
    for k, v in kv(a.edited).items():
        run_dir, _, hours = v.rpartition(":")
        edited[k] = (Path(run_dir), float(hours))
    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    man = Path(a.dev_manifest)
    per_gpu = a.node_usd_per_hour / a.node_gpus
    cands, prices = {}, {}
    excluded = set(a.exclude or [])
    unmeasured = sorted(set(arms) - set(rates) - excluded)
    if unmeasured:
        raise SystemExit(f"no measured rate for {unmeasured}; measure them or name them with --exclude, so a "
                         "missing arm is a declared absence and not a silent one")
    for arm in arms:
        if arm in excluded:
            continue
        if arm not in gpus:
            raise SystemExit(f"no GPU share declared for {arm}")
        hourly = round(per_gpu * gpus[arm], 6)
        ep = arms[arm]
        c = {"deployment": "self_hosted", "hourly_usd": hourly,
             "endpoint": {"base_url": ep["base_url"], "model": ep["model"]}}
        p = {"usd_per_hour": hourly, "attempts_per_hour": rates[arm]["attempts_per_hour"], "measured_on": None,
             "source": (f"{a.node_price_source}; {gpus[arm]:g} of {a.node_gpus} GPUs; "
                        f"{rates[arm]['items']} items in {rates[arm]['seconds']} s at concurrency "
                        f"{rates[arm]['concurrency']} with the server to itself (a lower bound on its rate)")}
        if arm in edited:
            run_dir, gpu_hours = edited[arm]
            bill = json.loads((run_dir / "bill.json").read_text())
            prov = run_dir / "provenance.json"
            if not prov.exists():
                raise SystemExit(f"{arm}: {prov} is missing; the editor did not finish with valid weights")
            dest = out / f"{arm}.provenance.json"
            dest.write_bytes(prov.read_bytes())
            c["arm_provenance"] = {"path": dest.name, "sha256": sha(dest)}
            c["consulted"] = [{"set": "dev", "manifest": man.name, "sha256": sha(man)}]
            one_off = round(bill["usd"] + gpu_hours * per_gpu, 6)
            p.update(one_off_usd=one_off, horizon_attempts=a.horizon)
            p["source"] += (f"; one-off {one_off} USD = editor bill {bill['usd']} USD ({bill['model_id']}) + "
                            f"{gpu_hours} editing GPU hours, over a declared horizon of {a.horizon} attempts")
        cands[arm] = c
        prices[arm] = p
    (out / man.name).write_bytes(man.read_bytes())
    candidates = {"config_format": 2, "families": {},
                  "_comment": "written by examples/weight_edit_loop/assemble.py", "candidates": cands}
    floors = kv(a.floor, float)
    declarations = {"format": 1, "_comment": "fixed in docs/PREREG-weight-edit.md before the run",
                    "alpha": 0.05, "bound": "tierbook.bounds:wilson", "holdout_fraction": 0.5,
                    "split_salt": "weight-edit-2026-12", "unobserved_as": "rejected",
                    "max_observation_age_days": None, "held_out_correction": "none", "holdout_ladder": "all",
                    "min_items": 20, "task_types": {t: {"floor": f} for t, f in floors.items()},
                    "usd_per_attempt": prices}
    (out / "candidates.json").write_text(json.dumps(candidates, indent=1))
    (out / "declarations.json").write_text(json.dumps(declarations, indent=1))
    return candidates, declarations


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--rates", required=True)
    p.add_argument("--arms", required=True)
    p.add_argument("--node-usd-per-hour", type=float, required=True)
    p.add_argument("--node-price-source", required=True)
    p.add_argument("--node-gpus", type=int, required=True)
    p.add_argument("--gpus", action="append", required=True, metavar="ARM=N")
    p.add_argument("--edited", action="append", default=[], metavar="ARM=RUN_DIR:GPU_HOURS")
    p.add_argument("--dev-manifest", required=True)
    p.add_argument("--horizon", type=int, required=True)
    p.add_argument("--floor", action="append", required=True, metavar="TASK=FLOOR")
    p.add_argument("--exclude", action="append", default=[], metavar="ARM",
                   help="an arm of arms.json deliberately left out of this run (repeatable)")
    p.add_argument("--out-dir", required=True)
    a = p.parse_args(argv)
    c, _ = assemble(a)
    print(f"wrote {len(c['candidates'])} candidates to {a.out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
