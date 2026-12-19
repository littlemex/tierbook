"""Fill in deploy/wsp.yaml for one agreed window on a shared GPU node, and refuse what the window does not allow.

    python -I examples/weight_edit_loop/deploy/render.py --node "$WSP_NODE" --end "$WSP_WINDOW_END" --phase edit \
        | kubectl apply -f -

* every pod is pinned to the node by kubernetes.io/hostname;
* activeDeadlineSeconds becomes the smaller of eight hours and the time left before the window ends, less a margin
  for cleaning up, so a pod stops itself inside the window even if nobody is watching;
* a pod must request GPUs explicitly (requests equal to limits), or else set NVIDIA_VISIBLE_DEVICES=void: an image
  that sets the variable to "all" sees every GPU of the node even when it requested none;
* a pod must set memory, CPU and disk limits equal to its requests, and may tolerate only the GPU taint.

Needs PyYAML (the repository's dev extra).
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
GPU = "nvidia.com/gpu"
HOSTNAME = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
GPU_TAINT = {"key": GPU, "operator": "Exists", "effect": "NoSchedule"}


class Refused(ValueError):
    pass


def check_pod(doc: dict) -> None:
    name = doc["metadata"]["name"]
    spec = doc["spec"]
    if spec.get("tolerations") != [GPU_TAINT]:
        raise Refused(f"{name}: tolerations must be exactly the GPU taint")
    for c in spec["containers"] + spec.get("initContainers", []):
        res = c.get("resources", {})
        req, lim = res.get("requests", {}), res.get("limits", {})
        for k in ("cpu", "memory", "ephemeral-storage"):
            if k not in req or str(req[k]) != str(lim.get(k)):
                raise Refused(f"{name}/{c['name']}: {k} limit must be set and equal to the request")
        env = {e["name"]: e.get("value") for e in c.get("env", [])}
        if GPU in req or GPU in lim:
            if str(req.get(GPU)) != str(lim.get(GPU)) or int(req[GPU]) < 1:
                raise Refused(f"{name}/{c['name']}: a GPU request must be explicit and equal to the limit")
            if "NVIDIA_VISIBLE_DEVICES" in env:
                raise Refused(f"{name}/{c['name']}: a GPU container must not set NVIDIA_VISIBLE_DEVICES itself")
        elif env.get("NVIDIA_VISIBLE_DEVICES") != "void":
            raise Refused(f"{name}/{c['name']}: no GPU request, so NVIDIA_VISIBLE_DEVICES must be 'void'")


def render(text: str, node: str, end: str, phase: str, now: float | None = None, margin_minutes: float = 30,
           max_seconds: int = 28800, min_seconds: int = 1800) -> tuple[list[dict], int]:
    if not HOSTNAME.match(node):
        raise Refused(f"{node!r} is not a node hostname")
    when = datetime.fromisoformat(end)
    if when.tzinfo is None:
        raise Refused(f"--end {end!r} has no UTC offset")
    now = time.time() if now is None else now
    deadline = int(min(max_seconds, when.timestamp() - now - margin_minutes * 60))
    if deadline < min_seconds:
        raise Refused(f"only {deadline} s would be left before the window ends; not starting")
    out = []
    for doc in yaml.safe_load_all(text):
        if not doc or doc["metadata"].get("labels", {}).get("wsp/phase") != phase:
            continue
        if doc["kind"] == "Pod":
            doc["spec"]["nodeSelector"] = {"kubernetes.io/hostname": node}
            doc["spec"]["activeDeadlineSeconds"] = deadline
            check_pod(doc)
        out.append(doc)
    if not out:
        raise Refused(f"no documents in phase {phase!r}")
    return out, deadline


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--node", required=True, help="the hostname the node's owner gave for this window")
    p.add_argument("--end", required=True, help="the window's end, ISO 8601 with offset")
    p.add_argument("--phase", required=True, choices=["edit", "serve-edited"])
    p.add_argument("--margin-minutes", type=float, default=30, help="time kept back for cleaning up")
    p.add_argument("--file", default=str(HERE / "wsp.yaml"))
    a = p.parse_args(argv)
    try:
        docs, deadline = render(Path(a.file).read_text(), a.node, a.end, a.phase, margin_minutes=a.margin_minutes)
    except Refused as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    print(f"phase {a.phase}: {len(docs)} objects on {a.node}, pods stop after {deadline} s", file=sys.stderr)
    sys.stdout.write(yaml.safe_dump_all(docs, sort_keys=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
