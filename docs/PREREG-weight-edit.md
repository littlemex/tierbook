# Pre-registration: a weight-edited 0.8B as an arm, certified on items its editor never saw

Written before any edit was run or any certification item was answered. What follows is fixed; a change after the
first result is recorded below it with its date and reason, and the original text is kept.

## The question

Weight-space programming (an editor model reads a small model's weights and writes code that changes them, with no
gradient; Takehi et al., MIT CSAIL, 2026-11-02) has been reported to raise `Qwen/Qwen3.5-0.8B` on MATH-500 from 7.9 %
to 48.1 % by changing 0.016 % of its values. The reports choose among candidate edits on development problems and do
not correct for that choice, and one audit (arXiv:2611.38097) finds that turning thinking off recovers 93 % of the
reproduced gain. This run asks the question tierbook is built to answer: **at a declared floor, is an edited 0.8B the
cheapest arm whose held-out lower bound clears the floor, when it is offered beside the unedited model under both
harnesses and beside a large model?**

## Arms

| arm | what answers | harness |
|---|---|---|
| `q35-0.8b-think` | `Qwen/Qwen3.5-0.8B` at revision `2fc06364715b967f1860aea9cf38778875588b17` | thinking on: `enable_thinking=true`, temperature 0.6, top_p 0.95, top_k 20, at most 4,096 new tokens |
| `q35-0.8b-nothink` | the same weights | thinking off: `enable_thinking=false`, temperature 0.7, top_p 0.8, top_k 20, at most 4,096 new tokens |
| `q35-0.8b-wsp-astra` | the base edited by `global.openai.gpt-6.2-astra` (Bedrock's default reasoning setting: the Converse request refuses `reasoning_effort`) | thinking on, as above |
| `q35-0.8b-wsp-opus` | the base edited by `global.anthropic.claude-opus-5-5` (effort high) | thinking on, as above |
| `qwen4-35b-a3b-low` | `Qwen/Qwen4-35B-A3B-FP8` at revision `96ea0a8503cae69ab63ba4710bce595e50d2998e`, tensor parallel 2 | `reasoning_effort=low`, temperature 1.0, top_p 0.95, top_k 20, at most 8,192 new tokens |
| `qwen4-35b-a3b-off` | the same | `reasoning_effort=off`, temperature 0.7, top_p 0.8, top_k 20, presence_penalty 1.5, at most 8,192 new tokens |

The thinking-off base is offered because the audit above predicts it holds most of the edit's gain; if it clears the
floor more cheaply, the certificate goes to it, and that is a result. Every arm is served by vLLM 0.35.0 (image
digest pinned in `examples/weight_edit_loop/deploy/wsp.yaml`) on one g7.48xlarge (eight 32 GB GPUs): each 0.8B arm on
one GPU, Qwen4 on two.

## The edit

Two trajectories, one per editor, run once each with the worker in `examples/weight_edit_loop/worker.py`:

* the editor sees the weights and the development pool (GSM8K train and MATH train, 14,971 problems after removing
  any whose text is also a certification item: none were);
* 50 forward requests (generations of at most 512 development problems, or teacher-forced passes), 150 analysis calls;
* token embeddings, the output head, the vision tower and the multi-token-prediction head are frozen;
* the editor's spend is capped at **40 USD per trajectory**, priced from the Bedrock list price read on the day (AWS price list, us-east-1, global standard, published 2026-12-19: GPT-6.2 Astra 8 / 40 / 0.4 / 10 USD per million input / output / cache-read / cache-write tokens; Claude Opus 5.5 4 / 20 / 0.2 / 5);
* the weights the editor finishes with (or, if it does not finish, the weights at the cap, validated the same way) are
  the arm. If it resets and finishes with the original weights, the arm is measured anyway.

The development pool is cited by the edited arms as `consulted`, by its manifest's digest; tierbook excludes an
edited arm if any held-out item appears in it, by id or by content.

## Certification

* Items: GSM8K test (1,319), MATH-500 (500), and an MMLU-Pro sample of 40 per category (560, seed 1) as a check that
  the edit did not break the model elsewhere. Item ids are `sha256:<digest of the question text>`.
* Task types and floors: `gsm8k` **0.60**, `math500` **0.40**, `mmlu-pro` **0.30**.
* alpha 0.05, Wilson bound, holdout fraction 0.5, `split_salt` `weight-edit-2026-12`, `holdout_ladder` `all`,
  `unobserved_as` `rejected`, `held_out_correction` `none`, `min_items` 20, `max_observation_age_days` null.
* One attempt per item per arm (run `r1`), sampling seed fixed per server.
* Grader: `examples/weight_edit_loop/sets.py` (`grade v1`): the last `\boxed{}` else the last number, normalised;
  for MMLU-Pro the last option letter in the box. A call cut off at the token limit is rejected.

## Prices

* GPU arms: the g7.48xlarge on-demand hourly price in eu-south-2 from the AWS price list on the day (29.93894 USD, published 2026-12-19), times the arm's
  share of the node (1/8 per GPU), over the arm's measured attempts per hour at concurrency 64 with the server to
  itself (a lower bound on capacity, so the price is an upper bound).
* Edited arms add a one-off cost: the editor's Bedrock bill plus the editing worker's GPU hours at 1/8 of the node
  price, amortised over a declared horizon of **1,000,000 attempts**.

## What would count as what

* The edited arm is certified for a task type: the edit is the cheapest arm that clears the floor on items no editor
  saw.
* The thinking-off base is certified instead: the edit's gain is available without editing, at this floor.
* An edited arm is excluded by provenance: a held-out item was in its development pool (a defect in this setup).
* Nothing at 0.8B clears and Qwen4 is certified: the floor needs the large arm.

## Known limits, stated before the run

* The worker can reach the internet (it downloads its inputs); the editor is told not to fetch evaluation data and
  every call is logged in `calls.jsonl`, which is searched for dataset names and URLs after the run. The log, not the
  editor's account, is the record.
* One trajectory per editor; a second run of the same editor could differ widely (one report saw +29, +5 and +27
  points from three runs).
* The MMLU-Pro check bounds one kind of breakage; it does not show the edit is safe in general.
