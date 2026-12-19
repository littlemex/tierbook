"""The weight-edit loop's own pieces, offline: the grader, the item ids, the stamp, the editor loop against a stub
model and a stub worker, and the worker's guards on a tiny CPU checkpoint.

The last group needs torch and safetensors and is skipped without them; none of it needs a GPU or the network.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parents[1]
ROOT = HERE.parents[1]
sys.path.append(str(HERE))  # appended: this directory has a tests/ package that must not shadow the repository's
sys.path.insert(0, str(ROOT / "src"))

import editor  # noqa: E402
import sets  # noqa: E402
import stamp  # noqa: E402
from tierbook import certify, observation  # noqa: E402


# --- grading ---------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text, gold, ok", [
    ("so the answer is \\boxed{18}.", "18", True),
    ("\\boxed{1,000}", "1000", True),
    ("\\boxed{\\frac{1}{2}}", "\\dfrac{1}{2}", True),
    ("\\boxed{x = 5}", "5", True),
    ("first \\boxed{3} then \\boxed{4}", "4", True),
    ("the total is 42 dollars", "42", True),
    ("\\boxed{\\text{(B)}}", "B", True),
    ("\\boxed{\\$18}", "18", True),
    ("\\boxed{18 \\text{ dollars}}", "18", True),
    ("\\boxed{10{,}000}", "10000", True),
    ("\\boxed{180}", "18", False),
    ("", "1", False),
])
def test_math_answers_are_read_from_the_last_box_else_the_last_number(text, gold, ok):
    assert sets.is_correct(text, {"kind": "math", "answer": gold}) is ok


def test_a_multiple_choice_answer_is_the_last_letter_in_the_box():
    assert sets.is_correct("I think \\boxed{C}", {"kind": "mc", "answer": "C"})
    assert not sets.is_correct("\\boxed{D}", {"kind": "mc", "answer": "C"})


def test_a_cut_off_answer_is_rejected_and_an_errored_call_is_left_ungraded():
    items = {"i": {"kind": "math", "answer": "2"}}
    calls = [{"item": "i", "arm": "a", "run": "1",
              "response": {"choices": [{"message": {"content": ""}, "finish_reason": "length"}]}},
             {"item": "i", "arm": "b", "run": "1",
              "response": {"choices": [{"message": {"content": "\\boxed{2}"}, "finish_reason": "stop"}]}},
             {"item": "i", "arm": "c", "run": "1", "error": "HTTP 502"}]
    out = {r["arm"]: r for r in sets.grade(calls, items)}
    assert set(out) == {"a", "b"}
    assert out["a"]["outcome"] == "rejected" and "token limit" in out["a"]["reason"]
    assert out["b"]["outcome"] == "accepted"


def test_item_ids_are_content_digests_so_tierbook_can_match_by_content():
    q = "  What is 1+1?  "
    iid = sets.content_id(q)
    assert iid == "sha256:" + hashlib.sha256(b"What is 1+1?").hexdigest()
    assert sets.manifest_rows([{"item": iid}]) == [{"item": iid, "content_sha256": iid.split(":", 1)[1]}]


# --- stamping --------------------------------------------------------------------------------------------------------

def _obs(arm, item="i", outcome="accepted"):
    return observation.Observation(item=item, task_type="gsm8k", arm=arm, outcome=outcome,
                                   usage={"fresh_in": 10, "cached_in": 0, "out": 5}, run="1",
                                   observed_at="2026-12-19T00:00:00Z", label_source="dataset")


def test_stamp_sets_what_answered_and_refuses_an_unknown_field():
    rows = stamp.stamp([_obs("e")], {"e": {"arm_artifact": "sha256:ab", "arm_harness": "think"}})
    assert rows[0].arm_artifact == "sha256:ab" and rows[0].arm_harness == "think"
    with pytest.raises(SystemExit):
        stamp.stamp([_obs("e")], {"e": {"weights": "x"}})


# --- the editor loop, against stubs ----------------------------------------------------------------------------------

class StubWorker:
    def __init__(self, forward_budget=2):
        self.calls, self.forward_used, self.forward_budget = [], 0, forward_budget

    def __call__(self, base, route, body, timeout=0):
        self.calls.append((route, body))
        if route == "status":
            return {"forward_used": self.forward_used, "forward_budget": self.forward_budget, "python_used": 0,
                    "python_budget": 5, "frozen": ["embed_tokens"]}
        if route == "evaluate":
            self.forward_used += 1
            return {"ok": True, "accuracy": 0.5, "forward_used": self.forward_used}
        if route == "finish":
            return {"ok": True, "arm_artifact": "sha256:" + "0" * 64, "forward_used": self.forward_used,
                    "python_used": 0, "changed_values": 3, "total_values": 100, "changed": {"w": 3}}
        return {"ok": True}


class StubModel:
    """Replies with the tool calls it is given, one turn each, and reports fixed usage."""

    def __init__(self, turns, usage=None):
        self.turns, self.requests = list(turns), []
        self.usage = usage or {"inputTokens": 1000, "outputTokens": 100}

    def converse(self, **req):
        self.requests.append(json.loads(json.dumps(req)))
        tools = self.turns.pop(0) if self.turns else []
        content = [{"reasoningContent": {"reasoningText": {"text": "hidden", "signature": "sig"}}}]
        content += [{"toolUse": {"toolUseId": f"t{k}", "name": n, "input": i}} for k, (n, i) in enumerate(tools)]
        return {"output": {"message": {"role": "assistant", "content": content}},
                "stopReason": "tool_use" if tools else "end_turn", "usage": self.usage}


def _args(tmp_path, **over):
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps({"m": {"inputTokens": 4.0, "outputTokens": 20.0, "cacheReadInputTokens": 0.4,
                                        "source": "test"}}))
    d = dict(worker="http://w", model_id="m", arm="edited", base_name="base", harness="think", max_tokens=4096,
             prices=str(prices), cap_usd=100.0, max_turns=10, max_output_tokens=1000, extra="", cache_point=True,
             out=str(tmp_path / "run"))
    d.update(over)
    return SimpleNamespace(**d)


def test_a_finished_run_writes_the_bill_and_a_provenance_tierbook_can_read(tmp_path):
    model = StubModel([[("evaluate", {"n": 8})], [("finish", {})]])
    s = editor.run(_args(tmp_path), model, StubWorker())
    assert s["stop"] == "finished"
    bill = json.loads((tmp_path / "run" / "bill.json").read_text())
    assert bill["tokens"]["inputTokens"] == 2000 and bill["usd"] == pytest.approx(2000 * 4e-6 + 200 * 20e-6)
    prov = json.loads((tmp_path / "run" / "provenance.json").read_text())
    assert prov["arm"] == "edited" and prov["arm_artifact"].startswith("sha256:") and prov["trained_on"] == []
    assert prov["trainer"]["editor_usd"] == bill["usd"]
    from tierbook.provenance import load_provenance
    pv = load_provenance(tmp_path / "run" / "provenance.json",
                         hashlib.sha256((tmp_path / "run" / "provenance.json").read_bytes()).hexdigest())
    assert pv.arm_artifact == prov["arm_artifact"]


def test_reasoning_blocks_go_back_unchanged_and_only_one_cache_point_is_carried(tmp_path):
    model = StubModel([[("evaluate", {"n": 8})], [("status", {})], [("finish", {})]])
    editor.run(_args(tmp_path), model, StubWorker(forward_budget=5))
    last = model.requests[-1]["messages"]
    assert sum("cachePoint" in b for m in last for b in m["content"]) == 1
    assert last[1]["content"][0]["reasoningContent"]["reasoningText"]["signature"] == "sig"
    for m in last:
        for k, b in enumerate(m["content"]):
            if "cachePoint" in b:
                assert "toolResult" not in m["content"][k - 1]


def test_the_spending_cap_stops_the_run_and_the_weights_are_still_validated(tmp_path):
    model = StubModel([[("evaluate", {"n": 8})]] * 5, usage={"inputTokens": 1_000_000, "outputTokens": 0})
    w = StubWorker(forward_budget=10)
    s = editor.run(_args(tmp_path, cap_usd=5.0), model, w)
    assert s["stop"].startswith("spending cap")
    assert ("finish", {"note": "closed by the loop: " + s["stop"]}) in w.calls


def test_a_spent_forward_budget_is_said_inside_the_tool_result_turn(tmp_path):
    model = StubModel([[("evaluate", {"n": 8})], [("finish", {})]])
    editor.run(_args(tmp_path), model, StubWorker(forward_budget=1))
    turn = model.requests[1]["messages"][-1]
    assert turn["role"] == "user" and any("forward budget is spent" in b.get("text", "") for b in turn["content"])


def test_a_model_without_a_declared_price_is_refused(tmp_path):
    with pytest.raises(SystemExit):
        editor.run(_args(tmp_path, model_id="unpriced"), StubModel([]), StubWorker())


# --- the edited arm through tierbook ---------------------------------------------------------------------------------

def test_tierbook_excludes_an_edited_arm_whose_development_pool_reaches_the_held_out_half(tmp_path):
    """The example's files, end to end through `derive`: the dev manifest is cited as `consulted`."""
    salt, frac = "t", 0.5
    items = [sets.content_id(f"q{k}") for k in range(80)]
    held = [i for i in items if certify.partition_of(i, salt, frac) == "held_out"]
    rows = [observation.Observation(item=i, task_type="gsm8k", arm=a, outcome="accepted",
                                    usage={"fresh_in": 10, "cached_in": 0, "out": 5}, run="1",
                                    observed_at="2026-12-19T00:00:00Z", label_source="dataset",
                                    arm_artifact=("sha256:e" if a == "edited" else ""))
            for i in items for a in ("edited", "api")]
    prov = tmp_path / "prov.json"
    prov.write_text(json.dumps({"format": 1, "arm": "edited", "arm_artifact": "sha256:e", "trained_on": []}))

    def derive(dev_items):
        man = tmp_path / "dev.manifest.jsonl"
        sets.write_jsonl(man, sets.manifest_rows([{"item": i} for i in dev_items]))
        cand = {"config_format": 2, "families": {}, "candidates": {
            "edited": {"deployment": "self_hosted", "hourly_usd": 1.0, "endpoint": {"base_url": "http://e/v1",
                                                                                      "model": "e"},
                       "arm_provenance": {"path": str(prov), "sha256": observation_sha(prov)},
                       "consulted": [{"set": "dev", "manifest": str(man), "sha256": observation_sha(man)}]},
            "api": {"deployment": "api", "endpoint": {"base_url": "http://a/v1", "model": "a"},
                    "price_per_mtok": {"fresh_in": 100.0, "cached_in": 100.0, "out": 100.0}}}}
        cp = tmp_path / "candidates.json"
        cp.write_text(json.dumps(cand))
        from tierbook import config as cfgmod
        decl = certify.load_declarations(dict(
            alpha=0.05, bound="tierbook.bounds:wilson", holdout_fraction=frac, split_salt=salt,
            unobserved_as="rejected", max_observation_age_days=None, held_out_correction="none", holdout_ladder=1,
            task_types={"gsm8k": {"floor": 0.5}}, min_items=10,
            usd_per_attempt={"edited": {"usd_per_hour": 1.0, "attempts_per_hour": 1000.0, "one_off_usd": 30.0,
                                        "horizon_attempts": 1_000_000, "measured_on": None, "source": "test"}}))
        return certify.derive(rows, cfgmod.load_config(cp), decl)["task_types"]["gsm8k"]

    assert derive([sets.content_id("train-1")])["arm"] == "edited"
    leaked = derive([sets.content_id("train-1"), held[0]])
    assert leaked["arm"] == "api" and leaked["excluded_by_provenance"] == ["edited"]


def observation_sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


# --- the worker's guards, on a tiny CPU checkpoint --------------------------------------------------------------------

@pytest.fixture
def tiny_worker(tmp_path):
    torch = pytest.importorskip("torch")
    st = pytest.importorskip("safetensors.torch")
    import worker as wk
    base = tmp_path / "base"
    base.mkdir()
    st.save_file({"model.embed_tokens.weight": torch.ones(4, 2, dtype=torch.bfloat16),
                  "model.layers.0.mlp.down_proj.weight": torch.zeros(2, 2, dtype=torch.bfloat16)},
                 str(base / "model.safetensors"))
    (base / "config.json").write_text("{}")
    dev = [{"item": sets.content_id("dev q"), "kind": "math", "answer": "1", "prompt": "dev q"}]
    fake_gen = tmp_path / "fake_gen.py"
    fake_gen.write_text(
        "import json,sys\n"
        "a=sys.argv; items=a[a.index('--items')+1]; out=a[a.index('--out')+1]\n"
        "rows=[json.loads(l) for l in open(items) if l.strip()]\n"
        "open(out,'w').write(''.join(json.dumps({'item':r['item'],'text':'\\\\boxed{1}','tokens':3,"
        "'finish_reason':'stop','answer':'\\\\boxed{1}'})+'\\n' for r in rows))\n")
    return wk.Worker(base, dev, tmp_path / "work", forward_budget=1, python_budget=3, frozen=(r"embed_tokens",),
                     device="cpu", gen_cmd=[sys.executable, str(fake_gen)])


def test_the_worker_runs_editor_code_on_the_live_weights_and_counts_it(tiny_worker):
    r = tiny_worker.python({"code": "W['model.layers.0.mlp.down_proj.weight'][0, 0] = 1.0\nprint('done')"})
    assert r["ok"] and "done" in r["output"] and r["python_used"] == 1
    assert tiny_worker.changed() == {"model.layers.0.mlp.down_proj.weight": 1}
    bad = tiny_worker.python({"code": "raise ValueError('x')"})
    assert not bad["ok"] and "ValueError" in bad["output"]


def test_the_worker_evaluates_only_development_items_within_its_budget(tiny_worker):
    from worker import Budget
    with pytest.raises(ValueError):
        tiny_worker.evaluate({"items": [sets.content_id("a certification question")]})
    r = tiny_worker.evaluate({"n": 1, "harness": "think"})
    assert r["ok"] and r["accuracy"] == 1.0
    with pytest.raises(Budget):
        tiny_worker.evaluate({"n": 1})


def test_finish_refuses_a_change_to_a_frozen_tensor_and_names_the_saved_bytes_otherwise(tiny_worker):
    tiny_worker.python({"code": "W['model.embed_tokens.weight'][0, 0] = 5.0"})
    assert not tiny_worker.finish()["ok"]
    tiny_worker.reset()
    tiny_worker.python({"code": "W['model.layers.0.mlp.down_proj.weight'][1, 1] = 2.0"})
    r = tiny_worker.finish()
    assert r["ok"] and r["changed_values"] == 1 and r["arm_artifact"].startswith("sha256:")
    saved = Path(r["path"]) / "model.safetensors"
    assert r["files"]["model.safetensors"] == hashlib.sha256(saved.read_bytes()).hexdigest()


# --- assembling the run's files --------------------------------------------------------------------------------------

def test_assemble_prices_each_arm_from_its_share_and_rate_and_adds_the_lesson_to_the_edited_one(tmp_path):
    import assemble
    run = tmp_path / "astra"
    run.mkdir()
    (run / "bill.json").write_text(json.dumps({"model_id": "m", "usd": 12.5}))
    (run / "provenance.json").write_text(json.dumps({"format": 1, "arm": "e", "arm_artifact": "sha256:1"}))
    man = tmp_path / "dev.manifest.jsonl"
    man.write_text("")
    rates = {a: {"attempts_per_hour": 3600.0, "items": 10, "seconds": 10.0, "concurrency": 4} for a in ("b", "e")}
    (tmp_path / "rates.json").write_text(json.dumps(rates))
    arms = {a: {"base_url": f"http://{a}/v1", "model": a} for a in ("b", "e")}
    (tmp_path / "arms.json").write_text(json.dumps(arms))
    a = SimpleNamespace(rates=str(tmp_path / "rates.json"), arms=str(tmp_path / "arms.json"), node_usd_per_hour=16.0,
                        node_price_source="test", node_gpus=8, gpus=["b=1", "e=1"], edited=[f"e={run}:2.0"],
                        dev_manifest=str(man), horizon=1000, floor=["gsm8k=0.6"], out_dir=str(tmp_path / "out"),
                        exclude=[])
    c, d = assemble.assemble(a)
    assert c["candidates"]["b"]["hourly_usd"] == 2.0 and "consulted" not in c["candidates"]["b"]
    e = d["usd_per_attempt"]["e"]
    assert e["one_off_usd"] == pytest.approx(12.5 + 2.0 * 2.0) and e["horizon_attempts"] == 1000
    assert c["candidates"]["e"]["consulted"][0]["sha256"] == observation_sha(man)
    from tierbook import config as cfgmod
    cfgmod.load_config(tmp_path / "out" / "candidates.json")
    certify.load_declarations(json.loads((tmp_path / "out" / "declarations.json").read_text()))


def test_nothing_changes_after_finish_and_a_rewritten_config_is_refused(tiny_worker):
    from worker import Budget
    (tiny_worker.base / "config.json").write_text('{"tampered": true}')
    r = tiny_worker.finish()
    assert not r["ok"] and any("config.json" in p for p in r["problems"])
    (tiny_worker.base / "config.json").write_text("{}")
    r = tiny_worker.finish()
    assert r["ok"] and set(r["files"]) == {"config.json", "model.safetensors"}
    with pytest.raises(Budget):
        tiny_worker.python({"code": "pass"})
    with pytest.raises(Budget):
        tiny_worker.reset()


def test_one_request_may_not_carry_more_items_than_the_cap(tiny_worker):
    tiny_worker.max_items = 1
    with pytest.raises(ValueError):
        tiny_worker.evaluate({"items": [tiny_worker.dev[0]["item"]] * 2})
    assert tiny_worker.forward_used == 0


def test_a_cut_off_answer_is_rejected_even_when_its_last_number_is_right():
    items = {"i": {"kind": "math", "answer": "18"}}
    calls = [{"item": "i", "arm": "a", "run": "1",
              "response": {"choices": [{"message": {"content": "so 7 plus 11 is 18"}, "finish_reason": "length"}]}}]
    assert sets.grade(calls, items)[0]["outcome"] == "rejected"


def test_a_multiple_choice_answer_is_never_read_from_prose_words():
    assert sets.extract("The answer is (C), as I argued.", "mc") == "C"
    assert sets.extract("I think a lot about it", "mc") is None


# --- the shared-node window ------------------------------------------------------------------------------------------

def _render():
    pytest.importorskip("yaml")
    sys.path.append(str(HERE / "deploy"))
    import render
    return render


def _end(now: float, hours: float) -> str:
    from datetime import datetime, timedelta, timezone
    jst = timezone(timedelta(hours=9))
    return (datetime.fromtimestamp(now, jst) + timedelta(hours=hours)).isoformat()


def test_the_shipped_manifest_renders_onto_one_node_with_at_most_five_gpus():
    render = _render()
    text = (HERE / "deploy" / "wsp.yaml").read_text()
    now = 1_800_000_000.0
    gpus = {}
    for phase in ("edit", "serve-edited"):
        docs, deadline = render.render(text, "ip-10-0-0-1.example.internal", _end(now, 12), phase, now=now)
        assert deadline == 28800
        pods = [d for d in docs if d["kind"] == "Pod"]
        assert all(d["spec"]["nodeSelector"] == {"kubernetes.io/hostname": "ip-10-0-0-1.example.internal"} for d in pods)
        assert all("affinity" not in d["spec"] for d in pods)
        gpus[phase] = sum(int(d["spec"]["containers"][0]["resources"]["requests"]["nvidia.com/gpu"]) for d in pods)
    assert gpus == {"edit": 5, "serve-edited": 2}


def test_the_pods_stop_before_the_window_ends_and_a_late_start_is_refused():
    render = _render()
    text = (HERE / "deploy" / "wsp.yaml").read_text()
    now = 1_800_000_000.0
    _, deadline = render.render(text, "node-a", _end(now, 3), "serve-edited", now=now)
    assert deadline == 3 * 3600 - 30 * 60
    with pytest.raises(render.Refused):
        render.render(text, "node-a", _end(now, 0.75), "edit", now=now)
    with pytest.raises(render.Refused):
        render.render(text, "node-a", "2026-12-20T12:00:00", "edit", now=now)
    with pytest.raises(render.Refused):
        render.render(text, "Node A; rm", _end(now, 8), "edit", now=now)


def _pod(resources, env=None, tolerations=None):
    c = {"name": "main", "image": "x", "resources": resources}
    if env is not None:
        c["env"] = env
    return {"kind": "Pod", "metadata": {"name": "p"},
            "spec": {"tolerations": tolerations or [{"key": "nvidia.com/gpu", "operator": "Exists",
                                                     "effect": "NoSchedule"}], "containers": [c]}}


def test_a_pod_without_a_gpu_request_must_hide_the_gpus_and_every_pod_sets_limits():
    render = _render()
    base = {"cpu": "1", "memory": "1Gi", "ephemeral-storage": "1Gi"}
    with pytest.raises(render.Refused):
        render.check_pod(_pod({"requests": dict(base), "limits": dict(base)}))
    render.check_pod(_pod({"requests": dict(base), "limits": dict(base)},
                          env=[{"name": "NVIDIA_VISIBLE_DEVICES", "value": "void"}]))
    with pytest.raises(render.Refused):
        render.check_pod(_pod({"requests": dict(base, **{"nvidia.com/gpu": 1}), "limits": {"nvidia.com/gpu": 1}}))
    with pytest.raises(render.Refused):
        render.check_pod(_pod({"limits": dict(base, **{"nvidia.com/gpu": 1}), "requests": dict(base)}))
    with pytest.raises(render.Refused):
        g = dict(base, **{"nvidia.com/gpu": 1})
        render.check_pod(_pod({"requests": g, "limits": g}, tolerations=[{"operator": "Exists"}]))


def test_the_editor_starts_no_turn_after_its_stop_time_and_still_finishes(tmp_path):
    model = StubModel([[("evaluate", {"n": 8})]] * 5)
    w = StubWorker(forward_budget=10)
    s = editor.run(_args(tmp_path, stop_at="2000-01-01T00:00:00+09:00"), model, w)
    assert s["stop"].startswith("time limit") and model.requests == []
    assert ("finish", {"note": "closed by the loop: " + s["stop"]}) in w.calls
    with pytest.raises(SystemExit):
        editor.run(_args(tmp_path, stop_at="2000-01-01T00:00:00", out=str(tmp_path / "b")), model, w)


def test_a_refused_connection_to_the_worker_is_retried_and_nothing_else_is():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    with pytest.raises(Exception) as e:
        editor.call_worker(f"http://127.0.0.1:{port}", "status", {}, refused_retries=2, wait=0.01)
    assert isinstance(getattr(e.value, "reason", None), ConnectionRefusedError)


def test_an_evaluation_that_could_not_run_is_not_counted(tiny_worker, tmp_path):
    broken = tmp_path / "broken_gen.py"
    broken.write_text("import sys\nsys.exit('no gen')\n")
    good = tiny_worker.gen_cmd
    tiny_worker.gen_cmd = [sys.executable, str(broken)]
    r = tiny_worker.evaluate({"n": 1})
    assert not r["ok"] and r["forward_used"] == 0 and "not counted" in r["error"]
    tiny_worker.gen_cmd = good
    assert tiny_worker.evaluate({"n": 1})["ok"]
