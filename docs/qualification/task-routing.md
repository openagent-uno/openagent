# Task selection and output checks

The [adapter contract](../../apps/server/deploy/task-runner/README.md#automatic-selection-within-a-disposable-job)
distinguishes in-session guidance from an explicit grant in a disposable
guest. Only the latter can use the artifact-only path. A host-supplied
source check can detect plausible yet wrong JSON. The regression test
first totals only two rows and gets 8. An independent sum over all three
requires 29. The correction gets a rejection, never the expected answer.
A missing receipt, a changed source or an unavailable verifier fails closed.

## Method

One Windows host, WSL, Docker and a local Qwen 35B service. The same
proxy disabled reasoning and set temperature zero on all three agents.
The GPU served one job at a time. OS load and model cache can vary.
The [workbench](https://github.com/openagent-uno/openagent-core/tree/v1.2.29/benchmarks/workbench)
adds eight families. A seed changes values, not the underlying instructions.
Each implementation sees the same task and files. Only the JSON adapter
receives the caller's input and output filenames, a permitted sample or
the full small input and a dedicated transformation function. It delivers
a fixed receipt. No expected result, domain validator or test solution
is supplied. The external checker requires exit zero, at least one model
call, an intact input and the correct JSON value with no extra files.

The cost of starting and stopping the process is included. Normal server
runs include setup of a disposable identity and the client connection.
Warm runs share an already running server with new CLI invocations and
separate subdirectories. They are indicative, not paired cold comparisons.
Time limits count as failures even if a file exists. Median times include
unsuccessful runs.

## Normal server

Eight tasks with seed 3743, in seconds. Each variant ran once.

| Configuration | Correct | Median |
| --- | ---: | ---: |
| Previous server, fresh process | 5/8 | 14.34 |
| Initial guidance, fresh process | 7/8 | 15.28 |
| Final guidance, fresh process | 8/8 | 16.44 |
| Final guidance, server already running | 8/8 | 9.54 |
| Pi | 7/8 | 3.63 |
| Hermes | 6/8 | 14.56 |

One tax exercise asks for a total without explicitly specifying a scalar.
All three original clients wrapped the correct number in an object. We
kept the original strict grading. The final guidance clarifies JSON shape.
Results do not establish that ordinary chat is faster than Pi.

## Artifact delivery

The three series below use seeds 3743, 5701 and 8819. They are development
results. The selected adapter used automatic routing, a full preview for
authorized small inputs and artifact-only delivery. Compare only among
successful pairs when counting which agent finished first.

| Agent | Correct | Median seconds | Median model requests |
| --- | ---: | ---: | ---: |
| OpenAgent, selected adapter | 24/24 | 2.60 | 1 |
| OpenAgent, previous JSON adapter | 20/24 | 2.82 | 2 |
| Pi | 19/24 | 3.63 | 4 |
| Hermes | 17/24 | 14.54 | 5.5 |

OpenAgent was faster in 18/19 joint successes with Pi and 17/17 with
Hermes. Pi finished the first missing-observation case in 3.21 s compared
with 3.90 s. Four of eight families passed the strict requirement that all
three agents solve every seed and OpenAgent finish first every time.
Some families cannot meet that definition because a competitor failed.
The fixed receipt is not a conversational response. The speed advantage
cannot be transferred to ordinary chat without separate measurements.

## Review and limitations

A second tool-free model call received the original input and candidate
without the previous reasoning. Only 3/8 tasks passed this procedure.
One wrong output received approval. The reviewer sometimes answered
with prose instead of a verdict. A typed verdict experiment reached 5/8.
Both experiments used the same local model for the second opinion.
Neither is enabled in the product. For an independent check supply a
trusted, deterministic source validator and verify outside the guest
before taking external action. A correct JSON type does not establish
semantic correctness.

## New input values

We ran a separate series on seed 14281 with the same eight templates.
OpenAgent delivered 8/8 at a median of 2.93 s, Pi 6/8 at 3.97 s and
Hermes 5/8 at 14.38 s. OpenAgent was faster on 5/6 joint successes
with Pi and 5/5 with Hermes. Both finalists solved all eight. One of
the two was selected after observing some results on this seed, so
these comparisons remain exploratory.

Pooling these four rounds gives 32/32 for the selected JSON mode,
25/32 for Pi and 22/32 for Hermes. The respective medians are 2.65,
3.66 and 14.54 seconds. They describe eight families across four
sets of values, not 32 unrelated tasks or an end-to-end product score.

## General tasks and failed experiments

Each general job uses a new guest with caller-selected initial file samples
for OpenAgent. Pi and Hermes use their command-line interfaces. The five
exercises have appeared in earlier development runs. On the first pass
OpenAgent solved orders, logs, migration and inbox. Pi solved orders,
migration and inbox. Hermes solved orders, logs and migration. Pi took
12.61 s on inbox, compared with 17.17 s for the initial OpenAgent pass.
Both Pi and Hermes reached 2/13 checks on the code fix. Pi timed out.

The first OpenAgent attempt also reached 2/13. The model reused mutable
defaults across instances. Explicit guidance on independent default
instances improved the result to 11/13 in a targeted trial and 11/13 in
the general rerun. The grader expects successive discounts where the
specification is ambiguous. Another missed case involved half-up rounding.
Three more attempts with specific monetary advice reached 12, 7 and 12
of 13. We rejected that variant. The last of those runs was close to a model
service interruption and its duration is unsuitable for timing comparisons.

## Repeatability and scope

In the three development rounds, inventory, intervals, frequency and
midnight were the four families where all agents succeeded each time
and the selected adapter was always faster than both competitors.
Across all four rounds, OpenAgent finished first on 23 of 25 mutually
successful pairs against Pi and 22 of 22 against Hermes. Tasks where
one system failed are included in the correctness totals above.

On the final general pass orders, logs and migration passed. Inbox
failed to deliver during a model switch with zero usable requests.
The earlier full pass and the partial repeat are reported separately.
Do not infer a regression or gain in inbox reasoning from the outage.

The local inference service began alternating between two models.
We stopped supplemental runs to avoid competing with another workload.
We exclude those timings from comparative claims. The earlier JSON
regression set exposed two weaknesses in the selected variant. It
returned device records instead of globally sorted timestamps and
converted a currency in the wrong direction. The adapter verifies file
delivery, but a valid JSON value can still represent the wrong answer.
When the caller knows a business invariant, supply it as a source check.

With seed 2903, the selected adapter passed 20 of the 22 completed
legacy jobs. Eight remain unscored. These incomplete runs do not
establish parity with the previous release across all 30 jobs.
