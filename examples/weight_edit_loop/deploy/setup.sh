#!/usr/bin/env bash
# Inside a pod: fetch the public sets, build the item files with sets.py, and start the role's process.
#   worker   -- the base weights, the development pool only, and worker.py. The certification items are deleted
#               before the worker starts, so nothing the editor can reach holds them.
#   serve-edited -- serve the worker's finished weights on :8001 (run with kubectl exec after finish)
set -euo pipefail
role="$1"
H=https://huggingface.co/datasets
BASE_REPO=Qwen/Qwen3.5-0.8B
BASE_REV=2fc06364715b967f1860aea9cf38778875588b17
mkdir -p /work/data /work/sets
cd /work/data

if [ "$role" = "worker" ]; then
  pip install -q pyarrow >/dev/null 2>&1 || true
  curl -sfL -o gsm8k-train.parquet "$H/openai/gsm8k/resolve/main/main/train-00000-of-00001.parquet"
  curl -sfL -o gsm8k-test.parquet "$H/openai/gsm8k/resolve/main/main/test-00000-of-00001.parquet"
  curl -sfL -o math500.jsonl "$H/HuggingFaceH4/MATH-500/resolve/main/test.jsonl"
  curl -sfL -o mmlu-pro.parquet "$H/TIGER-Lab/MMLU-Pro/resolve/main/data/test-00000-of-00001.parquet"
  for s in algebra counting_and_probability geometry intermediate_algebra number_theory prealgebra precalculus; do
    curl -sfL -o "math-train-$s.parquet" "$H/EleutherAI/hendrycks_math/resolve/main/$s/train-00000-of-00001.parquet"
  done
  python3 /code/sets.py prepare --data /work/data --out /work/sets
  sha256sum /work/sets/dev.jsonl /work/sets/dev.manifest.jsonl
  rm -f /work/sets/cert.jsonl /work/data/gsm8k-test.parquet /work/data/math500.jsonl /work/data/mmlu-pro.parquet
  huggingface-cli download "$BASE_REPO" --revision "$BASE_REV" --local-dir /work/base >/dev/null 2>&1 \
    || hf download "$BASE_REPO" --revision "$BASE_REV" --local-dir /work/base >/dev/null
  rm -rf /work/base/.cache
  exec python3 /code/worker.py --base /work/base --dev /work/sets/dev.jsonl --work /work/run --port 8000 \
    --forward-budget "${FORWARD_BUDGET}" --python-budget "${PYTHON_BUDGET}" \
    --frozen 'embed_tokens' --frozen 'lm_head' --frozen 'visual' --frozen '(^|\.)mtp\.'
elif [ "$role" = "serve-edited" ]; then
  exec vllm serve /work/run/final --served-model-name edited --reasoning-parser qwen3 --max-model-len 8192 \
    --gpu-memory-utilization 0.75 --limit-mm-per-prompt '{"image":0,"video":0}' --port 8001
else
  echo "unknown role $role" >&2
  exit 2
fi
