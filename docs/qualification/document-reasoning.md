# Checking decisions across private documents

31 December 2026 on Apple silicon. This trial uses
[Core 1.2.13](https://github.com/openagent-uno/openagent-core/commit/b053c4babafa333576f25e66c790781d17c4182b)
and the [Hermes Kanban 1.1.2 dispatcher](https://github.com/NousResearch/hermes-agent/tree/d8778557d325ba4ad5c7da02ec9717c7e7b72e66).
See the [workspace guide](../site/guide/memory.md) for a private chat example.

## Sixteen new decisions

The questions, files and answer keys were fixed before this implementation.
The same author designed both the evaluation and the checks. Several cases
deliberately exercise related formats. Repeating the questions on a second
model gives paired observations on the same material. This is a local
engineering comparison with synthetic files.

| MLX weights | Coordinator | Exact | Other answer | Unfinished | Reads | Calls |
|---|---|---:|---:|---:|---:|---:|
| Qwen3 1.7B | OpenAgent | 12 | 2 | 2 | 41 | 88 |
| Qwen3 1.7B | Hermes | 2 | 13 | 1 | 41 | 114 |
| Qwen3 4B Instruct 2507 | OpenAgent | 16 | 0 | 0 | 41 | 82 |
| Qwen3 4B Instruct 2507 | Hermes | 11 | 5 | 0 | 41 | 116 |

Across the two models, both coordinators matched the key 13 times,
OpenAgent alone 15 times and neither four times. OpenAgent used 170
calls and Hermes 230. The token counters recorded 25,284 input and 623
output tokens for OpenAgent and 54,363 input and 1,539 output tokens for
the Hermes adapter. In a separate diagnostic, giving the same files
and question directly to the model in a single call produced 4/16 and
9/16 exact answers respectively.

### Where the advantage came from

Nine questions supported an additional calculation using the full text.
OpenAgent answered 18/18 of those correctly and Hermes 7/18. On the other
seven questions, results were 10/14 and 6/14. All four OpenAgent misses
were on the smaller model in that second group. It chose B7 instead of N2
when the required status changed between lists. It picked Mae instead of
Jo when both a complete form and approval were required. It withheld the
inventory and reading room decisions. Two independent answers can agree
on one wrong interpretation.

The exact score also measures formatting. For example, Hermes returned
`coral` for `Coral` and included a correct ID in a longer explanation.
As a sensitivity check, count even a mention of the expected token anywhere
in a completed answer, ignoring case. This gives 28/32 and 24/32. It also
credits wrong answers such as a list of all candidates or a response that
mentions Gold but ultimately chooses Rose. Neither metric alone measures
semantic understanding. Keep the error examples alongside the totals.

## Additional reading test

After those trials we prepared [eight more questions](../../scripts/private_reading_cases.py)
to test interpretation without the extra calculations. The same Core
commit ran both sets. None of the eight qualified for a structured check.

| MLX weights | Coordinator | Exact | Other answer | Unfinished | Reads | Calls |
|---|---|---:|---:|---:|---:|---:|
| Qwen3 1.7B | OpenAgent | 3 | 3 | 2 | 20 | 58 |
| Qwen3 1.7B | Hermes | 0 | 8 | 0 | 20 | 58 |
| Qwen3 4B Instruct 2507 | OpenAgent | 5 | 2 | 1 | 20 | 56 |
| Qwen3 4B Instruct 2507 | Hermes | 6 | 2 | 0 | 20 | 56 |

The larger model gave Hermes a one-answer advantage here. OpenAgent
correctly excluded the urgent case waiting for consent. It stopped short of
identifying the repaired printer and selected the first dinner's city for
the second evening. Hermes solved both. Both missed the exact requested
dish name. Hermes returned "Cloud plate" instead of "Cloud", while
OpenAgent actually picked the wrong dish. This is a limitation for users
who depend on interpreting exceptions, dates or text in two languages.

Across the 16 original transfer questions and these eight additional
questions the totals are 36/48 and 19/48. Across just the 15 questions
without extra calculations, they are 18/30 and 12/30. The results depend
on the mix of questions. Do not extrapolate either rate to long reports,
scanned PDFs or unrestricted agent workflows.

## Exploratory explanations

Three further questions asked for reasons and named sources. A human-readable
rubric was written before inference. These observations are separate from
the exact-answer score. They evaluate the selected outcome and the quality
of the supporting explanation separately.

* **Meeting minutes in Italian.** Both OpenAgent answers identified Lecce
  as approved and Brindisi as pending inspection, with both filenames.
  The smaller Hermes worker named Bari as the uncertain alternative
  despite also mentioning Brindisi. The larger one answered correctly.
* **Venue offers.** Both OpenAgent answers chose Cedar and explained that
  Maple could only supply a quiet room on day one. The smaller model
  exceeded the sentence limit. The larger one referred to the brief without
  citing its full filename. The smaller Hermes worker mistook the requirements
  for an offer. The larger one chose Cedar but omitted the file citations.
* **Weekend duty.** OpenAgent withheld the smaller model's answer. The
  larger model followed the pump to team Delta, applied the training
  exception and picked Quinn. It added unrelated information about a fan
  and omitted the roster citation. The Hermes worker included both teams
  on the smaller model and selected the wrong team's engineer on the larger.

These examples show why a correct decision still needs a check of the
citations, omissions and compliance with the requested length.

## Four development cases

The [earlier run](automatic-teams.md) found one exact answer in eight
document decisions for each coordinator. Those four questions informed
development. This rerun keeps them separate from the 16 new questions.

| MLX weights | Coordinator | Exact | Other answer | Unfinished | Reads | Calls |
|---|---|---:|---:|---:|---:|---:|
| Qwen3 1.7B | OpenAgent | 4 | 0 | 0 | 11 | 30 |
| Qwen3 1.7B | Hermes | 1 | 2 | 1 | 11 | 30 |
| Qwen3 4B Instruct 2507 | OpenAgent | 4 | 0 | 0 | 11 | 26 |
| Qwen3 4B Instruct 2507 | Hermes | 0 | 3 | 1 | 11 | 30 |

## What ran

Each coordinator received the same question, synthetic documents, dependency
graph, local model and ceiling of 17 calls per case. The order alternated.
Each branch read a real temporary file exactly once through an authorized
read operation. Both used greedy decoding with thinking disabled and up to
216 generated tokens per call. Call counts include retries and reviews.
A correct result had to be ready for review in OpenAgent or done in Hermes
and match the answer key after trimming outer whitespace. The scorer
rejects missing pairs, unexpected files, changed graphs and inconsistent
verdicts. A blocked or pending result counts as unfinished.

OpenAgent took the normal private chat route. Each branch selected relevant
passages. The coordinator retained the full sources, asked a second reader
to solve short questions independently and used additional checks for
recognized formats. A single passage needs no selection calls. General
answers received a factual review against the originals. See the
[Core release notes](https://github.com/openagent-uno/openagent-core/blob/v1.2.13/docs/releases/v1.2.13.md)
for the scope of the checks.

The Hermes process used its own SQLite board, dispatch, review and retry
transitions with a supplied local MLX worker. The adapter retained the
worker instructions and candidate review from the earlier comparison.
It supplied checked branch results to the final worker. The different
access to originals, prompts and verification rules are part of the
comparison. This design cannot isolate the effect of scheduling or
measure Hermes' default workers, either product as a whole, or latency.

## Signed gateway

The product test saved two files, asked the same Italian question twice
in a single chat, and changed only the first file between turns. Both
models returned F6 then X9. The old board became unavailable and exposed
no tasks. The first result was ready for review and the call accounting
matched the model. The two turns took 14 calls on 1.7B and 12 on 4B.
This test used a temporary account, signed HTTP and a test transport
binding. It did not exercise a live user account or the desktop UI.

## Reproduce the paired trials

Use the engine and SQLite dependencies with Python 3.11, MLX 0.33.0 and
mlx-lm 0.32.2. The Hermes interpreter used Python 3.14.2 and a separate
environment with its dispatcher dependencies. The local model directories
were Qwen3-1.7B-4bit at `3b1b1768f8f8cf8351c712464f906e86c2b8269e` and
Qwen3-4B-Instruct-2507-4bit at `50d427756c6b1b2fe0c0a10f67fbda1fc8e82c1b`.
The SHA256 of [the 16 cases](../../scripts/private_document_cases.py) was
`c0a6356b3e117028783f078affdcaa301162ecde524c4019c3839a214041f677`.

Set SMALL and LARGE to the model directories and provide a trusted Hermes
checkout and interpreter. Use new output paths. The JSONL files contain
the synthetic inputs, prompts, model output and verification traces.

```sh
for model in "$SMALL" "$LARGE"
do
    python scripts/compare_private_teams.py "$model" "$HERMES_CHECKOUT" "$HERMES_PYTHON" "$model.new.jsonl" --documents
    python scripts/compare_private_teams.py "$model" "$HERMES_CHECKOUT" "$HERMES_PYTHON" "$model.original.jsonl" --case constraints --case timeline --case overlap --case missing
    python scripts/compare_private_teams.py "$model" "$HERMES_CHECKOUT" "$HERMES_PYTHON" "$model.reading.jsonl" --reading
    python scripts/qualify_workroom.py "$model" --case documents
done
python scripts/score_private_teams.py --documents "$SMALL.new.jsonl" "$LARGE.new.jsonl"
python scripts/score_private_teams.py --reading "$SMALL.reading.jsonl" "$LARGE.reading.jsonl"
python scripts/score_private_teams.py --original-documents "$SMALL.original.jsonl" "$LARGE.original.jsonl"
```

## Core 1.2.16 through the gateway

On 31 December 2026 five open questions went through the signed HTTP gateway
with the published Core 1.2.16 wheels and Qwen3 4B Instruct 2507. Three of them
used a file between 8,700 and 9,500 characters. Four answers reached the board
with their passages. The fifth ended as "Analysis incomplete" because some
claims had no matching passage. One answer gave the usual time and the delay
without adding them up. After an edit to a source, the board withdrew the old
answer and its passages. These questions had already been used while developing
Core, so this run checks the connection and not accuracy. The
[Core trials](https://github.com/openagent-uno/openagent-core/blob/v1.2.16/docs/qualification/verified-work.md)
cover accuracy and their limits.
