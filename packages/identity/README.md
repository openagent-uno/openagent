# openagent-identity

Product-owned identity implementation. Consumes the independently versioned Core package; Core must never import this package.

Coordinator RPCs share a connection per local `IrohNode` and coordinator, with
one independent bidirectional stream per call. Concurrent callers share an
unfinished dial; they never share an RPC response or authorization result.
Member gateways still ask the coordinator for current device membership on
every request, preserving revocation epochs and fail-closed behavior.

The RPC deadline covers dialing, stream creation, sending and reading. Failed
or cancelled streams retire their connection for future calls; other active
streams finish before that connection closes. Only the read-only `list_agents`
directory lookup gets a second attempt on a transport failure or incomplete
frame. Its first attempt has 10 seconds within a 30-second overall deadline.
Login, membership checks, mutations and coordinator denials are never replayed.
`IrohNode.stop()` closes pooled connections and pending dials.

The gateway and agent dialers may retry opening a stream once before forwarding
HTTP bytes. Each setup attempt has 12 seconds, including the device certificate
prefix on the gateway protocol. The loopback proxy forwards each TCP connection
to a single stream. A clean request-side FIN lets the server finish a complete
request and write its response. A WebSocket FIN disconnects even during the
upgrade handshake or authentication. A failed transfer stops the other pump, and
proxy shutdown releases pending dials and accepted sockets.

The deterministic transport benchmark and lifecycle regression tests run with:

```sh
export PYTHONPATH="apps/server/src:$(echo packages/*/src | tr ' ' ':')"
apps/server/.venv/bin/python tests/test_coordinator_rpc_performance.py -v
OPENAGENT_IROH_DISCOVERY=none apps/server/.venv/bin/python -m unittest discover -s tests -p 'test_member_gateway_iroh.py' -v
```

The first suite measures dial latency separately from fresh membership checks
on a controlled transport. The second uses local Iroh endpoints to exercise
a stalled directory read, authenticated HTTP requests, uploads, revocation
and coordinator outage. Deployed network paths require separate qualification.
