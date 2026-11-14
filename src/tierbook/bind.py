"""Bind observations to the records other systems kept about the same requests, by comparing strings.

**Why this exists.** The identities an arm is certified under -- what surrounded the model, what answered, which
stored artifact it was -- are known only where the bytes are: a plug-in inside the inference server, a gateway that
is the last hop to a provider. Those systems already write records keyed by the request id they saw. The caller that
graded the answers knows the request id too. So binding is a join, and nothing more: tierbook never reads a request
body, a prompt, a router's schema or a record's parts. Each system's adapter turns its own records into the hop rows
below; tierbook compares the strings in them.

A hop row (one JSON object per line, written by an adapter that lives with the system that kept the record):

| field | meaning to tierbook |
|---|---|
| `format` | 1 |
| `hop` | an opaque name for where the record was kept (`vllm`, `vsr`, `stratoclave-egress`); the operator says which hops are required |
| `request_id` | the join key, as the hop saw it |
| `body_sha256` | the digest of the request bytes this hop held, compared for equality across the required hops of one request |
| `attempt` | optional opaque id of this hop's record; a call that names `record` must match it on one required hop |
| `status`, `complete` | optional: the response status the hop sent, and whether it sent the whole response |
| `harness`, `model`, `artifact` | optional opaque identities; empty or absent means this hop did not state one |
| `dropped` | optional count of attributes the hop's carrier dropped; non-zero refuses |

A call row is `{item, arm, run?, request_id, record?}`; `record` is the record id the caller received (for example
the `x-perigraph-record` response header), which pins the attempt that answered it.

What is refused, all or nothing (no file is written when anything is refused, so a bound file is never partly bound):

| refusal | what it would otherwise do |
|---|---|
| an observation with no request id in the call map | a row nobody can bind would keep whatever identity it had by luck |
| a required hop with no record for a request | silence would read as "the same as the others" |
| a required hop with two records for one request | a retry or a mirror: which attempt answered is not knowable here |
| a call's `record` that no required hop's `attempt` equals | the hop's record describes another attempt than the one the caller graded |
| a hop status outside 200-299, or `complete` false | the hop did not produce the answer that was graded |
| no required hop stating a required identity kind (`--require-identity`, default harness and model) | the row would read as bound while nothing was bound |
| body digests that differ across the required hops | some hop between them changed the request, so one hop's identity describes bytes another hop did not see |
| two hops stating different identities of one kind | two collectors disagree about one request |
| dropped attributes on a hop | a dropped absence turns a declared hole into silence (perigraph OTel binding) |
| a row that already names an identity different from the bound one | binding never overwrites what a sender stated |

After binding, the existing per-arm rules apply unchanged: an arm whose rows carry two harnesses, versions or
artifacts is refused by `arm_harnesses`, `arm_versions` and `arm_artifacts`.
"""
from __future__ import annotations

import dataclasses
from typing import Iterable

from tierbook.evidence import EvidenceError
from tierbook.observation import Observation

HOP_FORMAT = 1

#: hop-row field -> the Observation field it fills. The names on the right are tierbook's; the ones on the left are
#: the hop row's, which an adapter fills from whatever its system calls them.
FIELDS = {"harness": "arm_harness", "model": "arm_version", "artifact": "arm_artifact"}


def _is_2xx(status) -> bool:
    try:
        return 200 <= int(status) < 300
    except (TypeError, ValueError):
        return False


class BindRefused(EvidenceError):
    """Raised with every refusal counted, so one run shows all of them rather than the first."""


def _key(item: str, arm: str, run: str) -> tuple[str, str, str]:
    return (item, arm, run)


def call_map(rows: Iterable[dict]) -> dict[tuple[str, str, str], tuple[str, str]]:
    """`{item, arm, run?, request_id, record?}` rows -> (request id, record id or "") per observation key.

    Refused: two request ids for one key, and one request id under two keys (two observations would bind to one
    record)."""
    out: dict[tuple[str, str, str], tuple[str, str]] = {}
    owner: dict[str, tuple[str, str, str]] = {}
    rows = list(rows)
    with_record = sum(1 for r in rows if r.get("record"))
    if 0 < with_record < len(rows):
        raise EvidenceError(f"{with_record} of {len(rows)} calls name the record they received and the others do not; "
                            "an attempt pinned on some rows and not others is a binding nobody can read")
    for r in rows:
        k = _key(str(r["item"]), str(r["arm"]), str(r.get("run", "")))
        rid = r.get("request_id")
        rec = r.get("record", "")
        if not isinstance(rid, str) or not rid:
            raise EvidenceError(f"call {k} has no request_id")
        if not isinstance(rec, str):
            raise EvidenceError(f"call {k} has a record that is not a string")
        if k in out and out[k] != (rid, rec):
            raise EvidenceError(f"call {k} names two request ids or records, {out[k]!r} and {(rid, rec)!r}")
        if owner.get(rid, k) != k:
            raise EvidenceError(f"request id {rid!r} is named by two calls, {owner[rid]} and {k}")
        out[k], owner[rid] = (rid, rec), k
    return out


def hop_index(rows: Iterable[dict]) -> dict[tuple[str, str], list[dict]]:
    out: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        if r.get("format") != HOP_FORMAT:
            raise EvidenceError(f"hop row format {r.get('format')!r} is not {HOP_FORMAT}")
        hop, rid = r.get("hop"), r.get("request_id")
        if not isinstance(hop, str) or not hop or not isinstance(rid, str):
            raise EvidenceError(f"hop row {r!r} has no hop name or request_id")
        for f in ("body_sha256", *FIELDS):
            if f in r and not isinstance(r[f], str):
                raise EvidenceError(f"hop row field {f!r} must be a string")
        out.setdefault((hop, rid), []).append(r)
    return out


def bind(observations: list[Observation], calls: dict[tuple[str, str, str], tuple[str, str]],
         hops: dict[tuple[str, str], list[dict]], required: tuple[str, ...],
         require_identity: tuple[str, ...] = ("harness", "model"), require_record: bool = False) -> list[Observation]:
    if not required:
        raise EvidenceError("name at least one required hop; binding to no record binds to nothing")
    unknown = sorted(set(require_identity) - set(FIELDS))
    if unknown:
        raise EvidenceError(f"--require-identity names {unknown}, which are not among {sorted(FIELDS)}")
    refusals: dict[str, list[str]] = {}

    def refuse(reason: str, what: str) -> None:
        refusals.setdefault(reason, []).append(what)

    out = []
    for o in observations:
        k = _key(o.item, o.arm, o.run)
        if k not in calls:
            refuse("no request id in the call map", f"{k}")
            continue
        rid, record = calls[k]
        recs = []
        for h in required:
            got = hops.get((h, rid), [])
            if not got:
                refuse(f"no {h} record", rid)
            elif len(got) > 1:
                refuse(f"{len(got)} {h} records for one request (a retry or a mirror)", rid)
            else:
                recs.append(got[0])
        if len(recs) != len(required):
            continue
        if require_record and not record:
            refuse("the call names no record, and --require-record is set", rid)
            continue
        stating = [r for r in recs if any(r.get(f) for f in FIELDS)]
        if record and not any(r.get("attempt") == record for r in stating):
            refuse("the call's record is not the attempt of a hop that states an identity", rid)
            continue
        bad = [r for r in recs if (r.get("status") is not None and not _is_2xx(r["status"]))
               or r.get("complete") is False]
        if bad:
            refuse("a hop did not complete the answer (status outside 2xx, or the response was cut)", rid)
            continue
        digests = {r.get("body_sha256", "") for r in recs}
        if len(digests) != 1 or "" in digests:
            refuse("the required hops did not hold the same request bytes", rid)
            continue
        if any(r.get("dropped") not in (None, 0, "0") for r in recs):
            refuse("a hop's carrier dropped attributes", rid)
            continue
        fills = {}
        clash = False
        for hf, of in FIELDS.items():
            stated = {r[hf] for r in recs if r.get(hf)}
            if len(stated) > 1:
                refuse(f"hops state two {hf} identities", rid)
                clash = True
            elif stated:
                v = stated.pop()
                if getattr(o, of) and getattr(o, of) != v:
                    refuse(f"the row already names a different {of}", rid)
                    clash = True
                fills[of] = v
        if clash:
            continue
        missing = [k for k in require_identity if not fills.get(FIELDS[k])]
        if missing:
            refuse(f"no required hop stated {'/'.join(missing)}", rid)
            continue
        note = "bound " + ",".join(sorted(k for k, f in FIELDS.items() if f in fills)) + " to " + "+".join(required)
        out.append(dataclasses.replace(o, **fills, source=(o.source + ";" if o.source else "") + note))
    if refusals:
        lines = [f"{len(v)} x {reason} (first: {v[0]})" for reason, v in sorted(refusals.items())]
        raise BindRefused("refused to bind; nothing written:\n  " + "\n  ".join(lines))
    from tierbook.certify import arm_artifacts, arm_harnesses, arm_versions
    arm_versions(out)
    arm_artifacts(out)
    arm_harnesses(out)
    return out
