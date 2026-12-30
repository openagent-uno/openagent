# Personal learning qualification

Use temporary identities, data stores and local loopback services. The tests
create no live schedule or external delivery.

* Run `python -m pytest tests/test_document_gateway_http.py tests/test_session_goal_api.py`
  against the installed product. The signed gateway exercises private access,
  stale decisions, disabled learning, source changes and delivery recovery.
  The goal suite checks admin authority and refuses unknown checks.
* In an isolated environment with the installed product, its test dependencies
  and MLX LM on Apple silicon, run
  `HF_HUB_OFFLINE=1 python scripts/qualify_personal_learning.py /path/to/local-model`.
  Use a local model compatible with the supplied chat template. This is an
  opt-in acceptance run. Add `--product-prompts` to include standalone
  prompt blocks and the default system prompt. The server has no runtime
  dependency on MLX.
* In the app workspace run `bash test.sh types`, `bash test.sh lint` and
  `bash test.sh unit`. From desktop, build the test app and run
  `npx playwright test e2e/desktop-management-screens.spec.mjs -g "Private learning" --repeat-each=2`.
  This uses an isolated Electron profile and a deterministic gateway.

The signed gateway exercise uses Qwen3 1.7B and Qwen3 4B Instruct 2507,
both in MLX 4-bit format. Each run has 21 exchanges. Four teaching or
correction turns and one explicit missing-data request use no inference.
The remaining 16 use the local model. The checks inspect procedure inclusion
or exclusion, published text and replay events. They cover separate sales
and marketing variants, a proposed document before approval, approval,
source revocation, per-procedure and global pause, correction, undo,
a stale decision and erasure. A model can choose a table on its own
even when the private method has been withheld.

The standalone checks also require the two supplied city and value pairs
to appear in a table in all nine report turns with an active method.
They reject several Italian statements denying that data was supplied.
Checking the table alone missed a contradiction in a Qwen 4B answer.
With the old product prompt the model sometimes asked for the same
input again on sales reports, even with the correct procedure in scope.
Product configuration 1.1.0b32 tells it to use values supplied by the
user and indicate any independent verification still outstanding.

When learning is paused, the assertion covers removal of the private
method. The 4B model can still ask for sales figures already present in
the message in that case. These checks do not grade arbitrary factual
claims, provider delivery or performance against other products.

The Electron fixture waits for application shutdown. On this macOS host
the main process could outlive a recorded successful quit. The harness
reaps only its own disposable child and requires evidence of a zero-code
quit when that happens.
