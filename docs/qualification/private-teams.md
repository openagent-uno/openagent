# Automatic teams and private procedure accuracy

Local development qualification, 31 December 2026. The [private workspace](../site/guide/memory.md) requires a compatible Core and gateway. The stable dependency hashes are unchanged. The local Core build is `1.2.11+precision` and the matching framework is `1.1.17+precision`. The latter has SHA-256 `202e9074507656e8b0af6fb179f833378ef2ce90f98e3cc66dad7e14bcc73713`.

## Paired recall

We reran both [historical suites](private-workroom.md#paired-memory-benchmark) plus 100 new cases per model. The same models, pinned reference memory store, user messages, approved procedures, 16-token limit and zero-temperature settings were used for each pair. The historical Hermes input and output token counts and answer text were identical to the earlier run in all 400 cases. The benchmark scripts trim outer whitespace and score exact matches. They reject missing pairs, duplicate systems and mixed models.

| Qwen3 model | Suite | OpenAgent | Hermes |
| --- | --- | ---: | ---: |
| 1.7B | Historical calculations | 66 | 49 |
| 1.7B | Historical workflows | 70 | 50 |
| 4B Instruct 2507 | Historical calculations | 96 | 97 |
| 4B Instruct 2507 | Historical workflows | 100 | 80 |
| 1.7B | Transfer | 61 | 46 |
| 4B Instruct 2507 | Transfer | 95 | 83 |
| Both | All pairs | **488/600** | **405/600** |

Historical OpenAgent accuracy moved from 243 to 332 of 400. Prompt selection included a subset of those cases. The transfer set was written before prompt selection and scored after freezing the renderer. It uses ten further families of calculations and text decisions with different wording. Its common instruction asks the model to follow the saved format. Both systems were correct in 121 transfer pairs. Only OpenAgent was correct in 35, only Hermes in eight and neither in 36.

Across all 600 pairs OpenAgent used 57,836 tokens and Hermes used 78,586 including output. Secondary scoring with the same limited normalization gives 490 and 444. Concurrent local workloads make latency comparisons unreliable. The 1.7B model missed every new absolute difference and unfinished-job decision, ten cases each. Prefer independent checks before acting on a result.

This measures presenting an already selected approved procedure through the two memory implementations. The cases are synthetic variations. They cannot establish general superiority in retrieval, autonomous work, multi-agent coordination or the full products. Each case used a fresh profile and no external tools.

Supply the same local MLX models and trusted Hermes checkout as in the [previous qualification](private-workroom.md). Run each model in a new output directory.

```sh
for suite in numbers workflows transfer
do
  python scripts/benchmark_private_recall.py "$MODEL" "$HERMES" "$OUT/$suite.jsonl" --suite "$suite"
done
python scripts/score_private_recall.py "$OUT"/*.jsonl
python scripts/qualify_personal_learning.py "$MODEL" --product-prompts
python scripts/qualify_workroom.py "$MODEL"
python scripts/qualify_workroom.py "$MODEL" --case team --desktop "$DESKTOP"
```

The transfer fixture has SHA-256 `f3589ea283bd179291607b011066b2d8ebac754b35f6065d7070f34e2f8a0430`. The Core renderer file has SHA-256 `09fea96e3fd0510e821416465bb9c3467689d1245c95184e2dfc2531d384adaa`.

## Application checks

TypeScript and 549 Node tests passed. Lint reported 30 warnings and zero errors. Two existing desktop scenarios and a new disagreement warning and confirmation scenario passed. In a separate team scenario the Electron shell used a synthetic device and account. The workroom connected to a temporary authenticated server with real local MLX inference. Both models produced a plan, six distinct child sessions, independent reviews and the correct total of 13 in seven calls. The desktop accepted the reviewed result. The host requires a private session for launch, pause and recovery. No provider credentials or production data were needed.

When a proposal has unusable dependencies the coordinator falls back to two independent analyses. In the 1.7B venue selection test, one such worker selected a venue without a lift and its reviewer approved that answer. The synthesis returned the correct venue. The app now surfaces diverging short answers and the underlying input before acceptance. This warning only compares short answers in independent mode. It is not a semantic verifier.

The first version of the paused report check accepted a 4B refusal because it echoed the requested numbers. The stricter check looks for the actual row associations and rejects explicit tool refusals. The production hint uses the language of the current report request and respects explicit format cues. It receives no private defaults when learning is paused.

## Failure analysis

Two HTTP checks hit their time limits while the machine was also running local model inference. The dispatch test now waits for the admitted coordinator with the private chat identity, keeps its 30-second limit and fetches the final board once. It checks both the runtime outcome and the private result. A separate document test returned HTTP 504 during a run with concurrent inference. All six signed gateway tests passed together on repetition. In a separate personal learning acceptance run, the current document could not be revalidated in time. The Core withheld the procedure. The two-second source validation deadline and authorization checks are unchanged.

In the first 4B venue test the planner failed to deliver a usable graph. Both independent analyses and the synthesis selected a venue with too few seats. Review alone did not catch this. The additional Core check compares integer quantities in the same unit and detects a narrow class of explicit feature conflicts. An incompatible bare name cannot pass the check, even with reviewer approval. Inputs outside the grammar still depend on model reasoning. The decision is sensitive to data quality and must be reviewed by the user.

Both 21-turn private learning scenarios passed the stricter checks. In the 4B run this required repeating the document-backed scenario after a source-validation timeout. In the final paused report the supplied numbers appeared on the correct rows for both models. The short summary kept the original subject and weekday. This check is deliberately narrow. For instance, the 4B prose report still asked for additional context in a different turn.

The two-order venue test exercises private chat launch and compares the same three options in forward and reverse order. The 1.7B model initially repeated a disallowed answer after reviewer approval. Restricting the specialist retry to alternatives that did not violate explicit constraints recovered the correct selection in eight calls. Reversing the options required six. Both reviewers and the final synthesis still receive the full data. The test only covers this specific decision and reordering.

Both orders passed with the 4B model in six calls each. The 1.7B and 4B selection reruns used the same checks as the original test, with a second session for the reversed order. All original alternatives are retained in the private board. The test is deliberately narrow and does not imply reliable interpretation of arbitrary text.

## Additional field-presence check

The original absence family has no positive examples. A separate diagnostic used the actual renderer for 16 more prompts per model. The same saved rule was tried with and without each field, swapping result labels. The 1.7B model got one of eight absent and seven of eight present cases right. The 4B model got eight of eight absent and seven of eight present cases right. This diagnostic is outside the paired score. Both models can still miss a required field. Avoid treating a generated label as authorization.

## Final package verification

The installed Core and framework matched the hashes above and in the Core qualification report. All eleven changed runtime and gateway modules matched their source files byte for byte. With concurrent inference, 157 of the 158 checks passed and the private team dispatch test exceeded its 30-second wait. The same test passed in isolation. On a full repeat without concurrent model inference, all 158 checks passed together, including the six signed gateway tests. The service and test deadlines were unchanged. This repeat does not establish reliability under sustained load.
