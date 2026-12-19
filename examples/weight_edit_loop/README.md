# The weight-edit loop: an editor model edits a 0.8B's weights, and tierbook decides whether the edit earned a task type

Weight-space programming is a frontier model reading a small model's weights and writing code that changes them,
with a bounded number of forward passes to check the effect and no gradient. This example composes it with tierbook:
the edited checkpoint is one more arm, offered beside the unedited model under two harnesses and beside a large
model, and it takes a task type only when its lower bound on items no editor saw clears the declared floor.

Nothing in `src/` changes. The edited arm uses what tierbook already reads:

| what the edit needs | what tierbook reads |
|---|---|
| the editor's development problems kept out of the certificate | the candidate's `consulted` manifest; an arm whose development pool reaches its held-out half is excluded, by id or by content |
| the certificate bound to the bytes the editor wrote | `arm_artifact` in the provenance and on every observation; a mismatch excludes the arm |
| thinking on and thinking off kept apart | `arm_harness`; one arm pooling two harnesses is refused |
| the editor's bill counted | `one_off_usd` over `horizon_attempts` in the arm's declared price |
| the choice among many tries not flattering the result | the selection and held-out halves, and `holdout_ladder` |

The run's choices (the model, the sets, the floors, the budgets, the spending cap) are fixed in
[`docs/PREREG-weight-edit.md`](../../docs/PREREG-weight-edit.md) before it starts.

## The pieces

| file | runs on | what it does |
|---|---|---|
| `sets.py` | anywhere | builds the development pool and the certification items, with content-digest ids and set manifests, and grades answers |
| `worker.py` | the GPU, one per trajectory | holds the weights, runs the editor's code over them, answers a bounded number of forward requests on development items, validates and saves the result |
| `gen.py` | the GPU, called by the worker | one vLLM generation per evaluation, on the weights as they are on disk |
| `editor.py` | anywhere that reaches the worker and Bedrock | the editor's tool loop through the Converse API, with a spending cap; writes the bill and the provenance |
| `measure.py` | inside the cluster | sends the certification items to each arm's endpoint and records each arm's rate |
| `stamp.py` | anywhere | stamps observations with `arm_artifact` and `arm_harness` |
| `assemble.py` | anywhere | writes `candidates.json` and `declarations.json` from the measured rates, the bills and the declared prices |
| `deploy/` | the cluster | pods for the two workers, the unedited 0.8B and Qwen4-35B-A3B, the setup script they run, and `render.py`, which pins them to one node for an agreed window |

The worker never holds a certification item: `deploy/setup.sh` builds both sets and deletes the certification file
before the worker starts.

## The loop

```bash
kubectl create configmap wsp-code --from-file=examples/weight_edit_loop/sets.py --from-file=examples/weight_edit_loop/worker.py --from-file=examples/weight_edit_loop/gen.py --from-file=examples/weight_edit_loop/measure.py --from-file=examples/weight_edit_loop/deploy/setup.sh --from-file=examples/weight_edit_loop/deploy/data.sha256
python -I examples/weight_edit_loop/deploy/render.py --node "$WSP_NODE" --end "$WSP_WINDOW_END" --phase edit | kubectl apply -f -
kubectl port-forward pod/wsp-worker-astra 18000:8000 &
python -I examples/weight_edit_loop/editor.py --worker http://127.0.0.1:18000 --model-id global.openai.gpt-6.2-astra --arm q35-0.8b-wsp-astra --prices prices.json --cap-usd 40 --cache-point --stop-at "$WSP_EDIT_STOP" --out runs/astra
```

The run holds at most five GPUs of one node. On a shared cluster, agree the node and the window with the other users
before the first `apply`, and set `WSP_NODE` to the node's hostname and `WSP_WINDOW_END` to the window's end (ISO 8601
with offset). `render.py` pins every pod to that node and sets its `activeDeadlineSeconds` to the smaller of eight
hours and the time left before the window ends, less 30 minutes for cleaning up. It refuses a pod that tolerates more
than the GPU taint, sets no CPU, memory or disk limit, or neither requests a GPU nor sets `NVIDIA_VISIBLE_DEVICES=void`.
`WSP_EDIT_STOP` is when the editors stop starting new turns; leave about two hours after it for serving and measuring
the edited arms. While the editors work, the unedited and the large
arms can be measured (`measure.py --only`) and their pods removed; the workers are removed once their weights are
copied out, and only then is the `serve-edited` phase applied.

The worker listens on its own loopback address only, so the port-forward is the one way in. `prices.json` names each
editor's price per million tokens and where it came from:

```json
{"global.openai.gpt-6.2-astra": {"inputTokens": 8.0, "outputTokens": 40.0, "cacheReadInputTokens": 0.4, "cacheWriteInputTokens": 10.0, "source": "where the price was read"}}
```

The finished weights go to a clean serving pod, never served from the worker the editor ran code in. Copy them out,
copy them in, and let the server start only once every file matches the digests in the run's provenance:

```bash
kubectl cp wsp-worker-astra:/work/run/final runs/astra/final
kubectl delete pod wsp-worker-astra wsp-worker-opus
python -I examples/weight_edit_loop/deploy/render.py --node "$WSP_NODE" --end "$WSP_WINDOW_END" --phase serve-edited | kubectl apply -f -
kubectl cp runs/astra/final wsp-edited-astra:/work/model
python -c "import json,sys; print(''.join(f'{d}  /work/model/{n}\n' for n,d in json.load(open(sys.argv[1]))['trainer']['files'].items()), end='')" runs/astra/provenance.json > runs/astra/files.sha256
kubectl cp runs/astra/files.sha256 wsp-edited-astra:/tmp/files.sha256
kubectl exec wsp-edited-astra -- sh -c 'sha256sum -c /tmp/files.sha256 && touch /work/model/READY'
```

With both edited servers up, measure every arm inside the cluster, grade, ingest, stamp and derive. `sets/cert.jsonl`
is built from the same pinned files (`deploy/data.sha256`) with `sets.py prepare`:

```bash
kubectl cp sets/cert.jsonl wsp-q35-base:/tmp/cert.jsonl
kubectl cp examples/weight_edit_loop/arms.json wsp-q35-base:/tmp/arms.json
kubectl exec wsp-q35-base -- python3 /code/measure.py --arms /tmp/arms.json --items /tmp/cert.jsonl --out /tmp/calls.jsonl --rates /tmp/rates.json --run r1
kubectl cp wsp-q35-base:/tmp/calls.jsonl calls.jsonl
kubectl cp wsp-q35-base:/tmp/rates.json rates.json
python -I examples/weight_edit_loop/sets.py grade --calls calls.jsonl --items sets/cert.jsonl --out outcomes.jsonl
tierbook ingest --calls calls.jsonl --outcomes outcomes.jsonl --out obs.jsonl --source weight-edit-loop
python -I examples/weight_edit_loop/stamp.py --observations obs.jsonl --stamps stamps.json --out obs-stamped.jsonl
python -I examples/weight_edit_loop/assemble.py --rates rates.json --arms examples/weight_edit_loop/arms.json --node-usd-per-hour "$NODE_USD_PER_HOUR" --node-price-source "$NODE_PRICE_SOURCE" --node-gpus 8 --gpus q35-0.8b-think=1 --gpus q35-0.8b-nothink=1 --gpus q35-0.8b-wsp-astra=1 --gpus q35-0.8b-wsp-opus=1 --gpus qwen4-35b-a3b-low=2 --gpus qwen4-35b-a3b-off=2 --edited q35-0.8b-wsp-astra=runs/astra:"$ASTRA_GPU_HOURS" --edited q35-0.8b-wsp-opus=runs/opus:"$OPUS_GPU_HOURS" --dev-manifest sets/dev.manifest.jsonl --horizon 1000000 --floor gsm8k=0.6 --floor math500=0.4 --floor mmlu-pro=0.3 --out-dir run
cd run && tierbook derive --observations ../obs-stamped.jsonl --candidates candidates.json --declarations declarations.json --out policy.json
```

When the measurements are copied out, remove everything the run created:

```bash
kubectl delete pod,service -l app.kubernetes.io/part-of=tierbook-wsp
kubectl delete configmap wsp-code
```

`stamps.json` maps each arm to its harness (the `harness` string in `arms.json`) and, for an edited arm, to the
`arm_artifact` in its `runs/<editor>/provenance.json`. The two thinking-mode arms of the unedited model share one
server and differ only in harness; they are two arms because a rate over two harnesses certifies neither. An arm in
`arms.json` with no measured rate is refused by `assemble.py` unless it is named with `--exclude`.

## What the worker enforces, and what it does not

It counts forward requests and analysis calls and refuses past either budget; it refuses development requests for
ids outside the pool or for more than 512 items, and fixes the generation limit for the run; at `finish` it refuses a
change to a frozen tensor, a changed shape or dtype, a non-finite value, or any file of the base directory that
differs from what it held before the editor ran, names every saved file by its SHA-256, and refuses every request
after it. An answer cut off at the token limit is wrong in the worker's `evaluate` and in the final grade alike. It does not cut the worker off from the network, which it needs to
fetch its inputs; every request and result is appended to `calls.jsonl` on the worker so the run can be checked
afterwards.
