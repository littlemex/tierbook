# Weight-edit loop, run r1

The run pre-registered in [PREREG-weight-edit.md](PREREG-weight-edit.md), measured on 2,379 certification items
(GSM8K test 1,319, MATH-500 500, MMLU-Pro 560) on one g7.48xlarge (RTX PRO 4500, 32 GB), one attempt per item.

## Accuracy on the certification items

The share of items answered correctly; an answer cut off at the token limit counts as wrong. "Cut off" is the share
of attempts that hit the limit.

| Arm | GSM8K | MATH-500 | MMLU-Pro | Cut off (GSM8K / MATH-500 / MMLU-Pro) |
|---|---|---|---|---|
| `q35-0.8b-think` (unedited) | 0.008 | 0.006 | 0.018 | 0.99 / 0.99 / 0.98 |
| `q35-0.8b-nothink` (unedited) | 0.547 | 0.360 | 0.321 | 0.09 / 0.35 / 0.21 |
| `q35-0.8b-wsp-opus` (edited by Claude Opus 5.5) | 0.542 | 0.350 | 0.263 | 0.11 / 0.50 / 0.36 |
| `q35-0.8b-wsp-astra` (closed unedited, see below) | 0.011 | 0.010 | 0.009 | 0.99 / 0.99 / 0.99 |
| `qwen4-35b-a3b-low` | 0.968 | 0.910 | 0.812 | 0.00 / 0.01 / 0.02 |
| `qwen4-35b-a3b-off` | 0.960 | 0.886 | 0.768 | 0.00 / 0.00 / 0.00 |

## Certification

`tierbook derive` (floors gsm8k 0.60, math500 0.40, mmlu-pro 0.30; alpha 0.05, Wilson, half of the items held out,
`holdout_ladder: all`) certified Qwen4-35B-A3B for all three task types: `qwen4-35b-a3b-off` for GSM8K (held-out lower
bound 0.947 on 665 items) and `qwen4-35b-a3b-low` for MATH-500 (0.849 on 245) and MMLU-Pro (0.768 on 270). No 0.8B
arm, edited or not, cleared a floor. The edited Opus arm's held-out lower bounds were 0.508, 0.313 and 0.217. Both edited
arms carried their `consulted` development manifest, and neither overlapped the certification items.

## The two trajectories

The editors edited under the thinking harness with a 4,096-token limit, where the unedited model almost never closes
its reasoning (dev accuracy 0.8% to 2%, 98% to 99% cut off).

- **Claude Opus 5.5** (effort high) finished by itself after 67 turns, 20 of 50 evaluation passes and 59 analysis
  calls, for 2.00 USD of editor tokens. It changed one tensor, `model.language_model.layers.23.mlp.down_proj.weight`
  (2,712,052 of 873,438,784 values), with two rank-one additions: a key-value edit that raises the `</think>` logit at
  the position after `<think>`, and a near-constant negative bias on tokens that start second-guessing ("Wait",
  "Alternatively"). Dev accuracy rose to 0.50 on 512 items; on the certification items the edited model, still in
  thinking mode, matches the unedited model in non-thinking mode on GSM8K and MATH-500 and is below it on MMLU-Pro.
- **GPT-6.2 Astra** (Bedrock default reasoning) reached 0.48 dev accuracy at its best, but the run ended at turn 77
  when Bedrock refused a Converse request with `ValidationException: The provided request is not valid` (33 of 50
  passes used, 2.69 USD). Its last analysis call had just put the weights back to the original values, so the loop's
  declared close-out saved the unedited weights, and this arm measures the unedited model. The cause of the refusal
  was not reproduced.

An earlier attempt of both trajectories in the same window is void: updating the code ConfigMap mid-run removed the
directory the workers had resolved their generation script to, so every evaluation after the first failed. The
workers now run from a private copy of their code and do not count an evaluation that could not run.

## Rates

Attempts per hour at concurrency 64 with each server to itself (a lower bound on capacity): `q35-0.8b-think` 5,862,
`q35-0.8b-nothink` 20,842, `q35-0.8b-wsp-opus` 17,251, `q35-0.8b-wsp-astra` 6,016, `qwen4-35b-a3b-low` 13,385
(two GPUs), `qwen4-35b-a3b-off` 13,701 (two GPUs).
