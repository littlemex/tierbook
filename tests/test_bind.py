"""`tierbook bind`: a join by request id and string comparison, refusing everything it cannot settle."""
import json

import pytest

from tierbook.bind import BindRefused, bind, call_map, hop_index
from tierbook.certify_cli import REFUSED
from tierbook.cli import main
from tierbook.evidence import EvidenceError
from tierbook.observation import Observation


def obs(item, arm="a", **kw):
    return Observation(item=item, task_type="t", arm=arm, outcome="accepted", **kw)


def hop(h, rid, sha="s", **kw):
    return {"format": 1, "hop": h, "request_id": rid, "body_sha256": sha, **kw}


CALLS = call_map([{"item": "1", "arm": "a", "request_id": "r1"}, {"item": "2", "arm": "a", "request_id": "r2"}])
GOOD = [hop("vllm", "r1", harness="H", model="M", artifact="A"), hop("vsr", "r1"),
        hop("vllm", "r2", harness="H", model="M", artifact="A"), hop("vsr", "r2")]


def test_fills_identities_from_the_hop_that_states_them():
    out = bind([obs("1"), obs("2")], CALLS, hop_index(GOOD), ("vllm", "vsr"))
    assert {(o.arm_harness, o.arm_version, o.arm_artifact) for o in out} == {("H", "M", "A")}
    assert all(o.source == "bound artifact,harness,model to vllm+vsr" for o in out)


@pytest.mark.parametrize("rows, reason", [
    (GOOD[1:], "no vllm record"),
    (GOOD + [hop("vllm", "r1", harness="H", model="M")], "2 vllm records"),
    ([hop("vllm", "r1", "x", harness="H")] + GOOD[1:], "same request bytes"),
    ([hop("vllm", "r1", harness="H", dropped=3)] + GOOD[1:], "dropped attributes"),
    ([GOOD[0], hop("vsr", "r1", harness="other")] + GOOD[2:], "two harness identities"),
])
def test_refusals_are_all_or_nothing(rows, reason):
    with pytest.raises(BindRefused, match=reason):
        bind([obs("1"), obs("2")], CALLS, hop_index(rows), ("vllm", "vsr"))


def test_an_observation_with_no_request_id_is_refused():
    with pytest.raises(BindRefused, match="no request id"):
        bind([obs("3")], CALLS, hop_index(GOOD), ("vllm",))


def test_never_overwrites_what_a_sender_stated():
    with pytest.raises(BindRefused, match="already names a different arm_harness"):
        bind([obs("1", arm_harness="mine")], CALLS, hop_index(GOOD), ("vllm",))


def test_two_harnesses_in_one_arm_are_refused_after_binding():
    rows = [hop("vllm", "r1", harness="H1", model="M"), hop("vllm", "r2", harness="H2", model="M")]
    with pytest.raises(EvidenceError, match="2 harnesses"):
        bind([obs("1"), obs("2")], CALLS, hop_index(rows), ("vllm",))


def test_the_strings_are_never_interpreted():
    """Relabel every identity bijectively: the binding is the same up to the relabelling."""
    relabel = {"H": "zz-1", "M": "q", "A": "!!"}
    rows = [{k: relabel.get(v, v) if k in ("harness", "model", "artifact") else v for k, v in r.items()} for r in GOOD]
    a = bind([obs("1"), obs("2")], CALLS, hop_index(GOOD), ("vllm", "vsr"))
    b = bind([obs("1"), obs("2")], CALLS, hop_index(rows), ("vllm", "vsr"))
    assert [relabel[o.arm_harness] for o in a] == [o.arm_harness for o in b]


def test_cli_writes_nothing_on_refusal(tmp_path, capsys):
    o = tmp_path / "o.jsonl"
    o.write_text(json.dumps(obs("1").to_row()) + "\n")
    c = tmp_path / "c.jsonl"
    c.write_text(json.dumps({"item": "1", "arm": "a", "request_id": "r1"}) + "\n")
    h = tmp_path / "h.jsonl"
    h.write_text(json.dumps(hop("vsr", "r1")) + "\n")
    out = tmp_path / "out.jsonl"
    rc = main(["bind", "--observations", str(o), "--calls", str(c), "--hops", str(h), "--require-hop", "vllm",
               "--out", str(out)])
    assert rc == REFUSED and not out.exists() and "no vllm record" in capsys.readouterr().err
    h.write_text("\n".join(json.dumps(r) for r in GOOD[:2]) + "\n")
    rc = main(["bind", "--observations", str(o), "--calls", str(c), "--hops", str(h), "--require-hop", "vllm",
               "--require-hop", "vsr", "--out", str(out)])
    assert rc == 0 and json.loads(out.read_text())["arm_harness"] == "H"


def test_a_hop_that_states_nothing_does_not_bind():
    rows = [hop("vllm", "r1"), hop("vllm", "r2", harness="H", model="M")]
    with pytest.raises(BindRefused, match="no required hop stated harness/model"):
        bind([obs("1"), obs("2")], CALLS, hop_index(rows), ("vllm",))


def test_one_arm_with_a_harness_on_some_rows_and_none_on_others_is_refused():
    rows = [hop("vllm", "r1", harness="H", model="M"), hop("vllm", "r2", model="M")]
    with pytest.raises(EvidenceError, match="2 harnesses"):
        bind([obs("1"), obs("2")], CALLS, hop_index(rows), ("vllm",), require_identity=("model",))


@pytest.mark.parametrize("extra, reason", [
    ({"status": 503}, "did not complete"),
    ({"complete": False}, "did not complete"),
])
def test_a_hop_that_did_not_answer_does_not_bind(extra, reason):
    rows = [hop("vllm", "r1", harness="H", model="M", **extra), hop("vllm", "r2", harness="H", model="M")]
    with pytest.raises(BindRefused, match=reason):
        bind([obs("1"), obs("2")], CALLS, hop_index(rows), ("vllm",))


def test_the_record_the_caller_received_pins_the_attempt():
    calls = call_map([{"item": "1", "arm": "a", "request_id": "r1", "record": "rec-2"}])
    rows = [hop("vllm", "r1", harness="H", model="M", attempt="rec-1")]
    with pytest.raises(BindRefused, match="not the attempt"):
        bind([obs("1")], calls, hop_index(rows), ("vllm",))
    rows = [hop("vllm", "r1", harness="H", model="M", attempt="rec-2")]
    assert bind([obs("1")], calls, hop_index(rows), ("vllm",))[0].arm_harness == "H"


def test_one_request_id_under_two_calls_is_refused():
    with pytest.raises(EvidenceError, match="named by two calls"):
        call_map([{"item": "1", "arm": "a", "request_id": "r"}, {"item": "2", "arm": "a", "request_id": "r"}])


def test_the_record_must_be_pinned_on_every_call_or_none():
    with pytest.raises(EvidenceError, match="1 of 2 calls name the record"):
        call_map([{"item": "1", "arm": "a", "request_id": "r1", "record": "x"}, {"item": "2", "arm": "a", "request_id": "r2"}])


def test_require_record_refuses_unpinned_calls():
    with pytest.raises(BindRefused, match="--require-record"):
        bind([obs("1")], CALLS, hop_index(GOOD), ("vllm",), require_record=True)


def test_a_record_matching_a_hop_that_states_nothing_does_not_pin():
    calls = call_map([{"item": "1", "arm": "a", "request_id": "r1", "record": "vsr-id"}])
    rows = [hop("vllm", "r1", harness="H", model="M", attempt="v1"), hop("vsr", "r1", attempt="vsr-id")]
    with pytest.raises(BindRefused, match="not the attempt of a hop that states"):
        bind([obs("1")], calls, hop_index(rows), ("vllm", "vsr"))


def test_a_non_numeric_status_is_refused_not_raised():
    rows = [hop("vllm", "r1", harness="H", model="M", status="oops")]
    with pytest.raises(BindRefused, match="did not complete"):
        bind([obs("1")], CALLS, hop_index(rows), ("vllm",))
