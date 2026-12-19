"""Stamp each arm's observations with what answered: ``arm_artifact`` (the weights' digest), ``arm_harness`` (the
decoding settings) and ``arm_version``, from a map the caller writes. tierbook compares the strings and never parses
them; an arm whose rows disagree with its provenance's artifact is excluded, and one whose rows pool two harnesses is
refused.

stamps.json: ``{"q35-0.8b-wsp-astra": {"arm_artifact": "sha256:...", "arm_harness": "...", "arm_version": "..."}}``

    python -I stamp.py --observations obs.jsonl --stamps stamps.json --out obs-stamped.jsonl
"""
from __future__ import annotations

import argparse
import dataclasses
import json

from tierbook import observation

FIELDS = ("arm_artifact", "arm_harness", "arm_version")


def stamp(rows, stamps: dict) -> list:
    out = []
    for o in rows:
        s = stamps.get(o.arm) or {}
        unknown = set(s) - set(FIELDS)
        if unknown:
            raise SystemExit(f"stamp for {o.arm} has unknown keys {sorted(unknown)}")
        out.append(dataclasses.replace(o, **{k: str(v) for k, v in s.items() if v}))
    return out


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--observations", required=True)
    p.add_argument("--stamps", required=True)
    p.add_argument("--out", required=True)
    a = p.parse_args(argv)
    rows = observation.read(a.observations)
    stamps = json.load(open(a.stamps))
    missing = sorted({o.arm for o in rows} - set(stamps))
    if missing:
        raise SystemExit(f"no stamp for arms {missing}; say what answered for every arm, or leave it out")
    n = observation.write(stamp(rows, stamps), a.out)
    print(f"wrote {n} observations to {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
