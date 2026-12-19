#!/usr/bin/env bash
# Inside a pod: the role's process.
#   worker        the base weights, the development pool only, and worker.py on loopback. The certification items are
#                 deleted before the worker starts, so nothing the editor can reach holds them.
#   serve-base    the unedited 0.8B.
#   serve-q4      Qwen4-35B-A3B-FP8 on two GPUs.
#   serve-edited  waits for /work/model/READY (written after the copied weights were checked against the run's
#                 provenance), then serves /work/model.
set -euo pipefail
role="$1"
BASE_REPO=Qwen/Qwen3.5-0.8B
BASE_REV=2fc06364715b967f1860aea9cf38778875588b17
Q4_REPO=Qwen/Qwen4-35B-A3B-FP8
Q4_REV=96ea0a8503cae69ab63ba4710bce595e50d2998e
Q35_FLAGS=(--reasoning-parser qwen3 --max-model-len 8192 --generation-config vllm --limit-mm-per-prompt '{"image":0,"video":0}' --port 8000)

case "$role" in
worker)
  mkdir -p /work/data /work/sets
  cd /work/data
  pip install -q pyarrow >/dev/null 2>&1 || true
  python3 - <<'PY'
import sys, urllib.request
sys.path.insert(0, "/code")
import sets
S = sets.SOURCES
files = {"gsm8k-train.parquet": S["gsm8k-train"], "gsm8k-test.parquet": S["gsm8k-test"],
         "math500.jsonl": S["math500"], "mmlu-pro.parquet": S["mmlu-pro"]}
files.update({f"math-train-{s}.parquet": S["math-train"].format(subject=s) for s in sets.MATH_SUBJECTS})
for name, url in files.items():
    urllib.request.urlretrieve(url, name)
PY
  sha256sum -c /code/data.sha256
  python3 /code/sets.py prepare --data /work/data --out /work/sets
  sha256sum /work/sets/dev.jsonl /work/sets/dev.manifest.jsonl
  rm -f /work/sets/cert.jsonl /work/data/gsm8k-test.parquet /work/data/math500.jsonl /work/data/mmlu-pro.parquet
  hf download "$BASE_REPO" --revision "$BASE_REV" --local-dir /work/base >/dev/null 2>&1 \
    || huggingface-cli download "$BASE_REPO" --revision "$BASE_REV" --local-dir /work/base >/dev/null
  find /work/base -maxdepth 1 -name .cache -exec rm -r {} +
  # run from a private copy: the editor's whole trajectory uses one version of the code, whatever happens to the
  # ConfigMap meanwhile
  mkdir -p /opt/wsp && cp -L /code/*.py /opt/wsp/
  exec python3 /opt/wsp/worker.py --base /work/base --dev /work/sets/dev.jsonl --work /work/run --port 8000 \
    --forward-budget "${FORWARD_BUDGET}" --python-budget "${PYTHON_BUDGET}" --max-tokens 4096 \
    --frozen 'embed_tokens' --frozen 'lm_head' --frozen 'visual' --frozen '(^|\.)mtp\.'
  ;;
serve-base)
  exec vllm serve "$BASE_REPO" --revision "$BASE_REV" --served-model-name q35-base --gpu-memory-utilization 0.85 \
    "${Q35_FLAGS[@]}"
  ;;
serve-q4)
  # Qwen4 needs the vLLM build its recipe names (the image in wsp.yaml) and the checkpoint's own code; the
  # revision is pinned, so the code that runs is the code that was read.
  exec vllm serve "$Q4_REPO" --revision "$Q4_REV" --code-revision "$Q4_REV" --trust-remote-code \
    --served-model-name q4 --tensor-parallel-size 2 --reasoning-parser qwen4 --max-model-len 16384 \
    --limit-mm-per-prompt '{"image":0,"video":0}' --disable-flashinfer-autotune \
    --generation-config vllm --gpu-memory-utilization 0.90 --port 8000
  ;;
serve-edited)
  mkdir -p /work/model
  until [ -f /work/model/READY ]; do sleep 10; done
  exec vllm serve /work/model --served-model-name edited --gpu-memory-utilization 0.85 "${Q35_FLAGS[@]}"
  ;;
*)
  echo "unknown role $role" >&2
  exit 2
  ;;
esac
