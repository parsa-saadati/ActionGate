# ActionGate

[فارسی](README.fa.md) · [Walkthrough](docs/ActionGate-v1-demo.mp4) · [API contract](contracts/openapi.yaml) · [Deployment](docs/DEPLOYMENT.md) · [Benchmark](BENCHMARK.md)

ActionGate is a self-hosted gateway for agent actions. It checks signed requests against versioned policies, pauses sensitive operations for human review and records each execution attempt.

The included destination is a refund simulator. You can interrupt responses, inject outages and inspect how a replay changes the decision. No money moves and no external API account is required.

[![An operator edits an $80 dead letter to $150, triggering a new approval before the replay succeeds](docs/replay.gif)](docs/ActionGate-v1-demo.mp4)

**[Watch the 77-second walkthrough](docs/ActionGate-v1-demo.mp4?raw=1)** · Persian captions · 00:05 policy and approval · 00:30 response loss · 00:39 outage and replay · 01:08 history

## Run locally

From the repository root with Docker Compose v2 installed, run

```sh
docker compose up --build --wait
```

Open the [console](http://127.0.0.1:18080/) or [interactive API docs](http://127.0.0.1:18080/docs). Use the exact loopback address so the browser origin matches the configured value. The console supports English and Persian. Each new visitor session has separate actions, rules, quotas and circuit state.

1. Choose **Run scenario → High-value refund**. The default rule holds a $150 request for review. Approve it and inspect the simulator response in the timeline.
2. Run **Lost response**. The simulator records the refund before dropping the response. The worker retrieves the stored result with the original key.
3. Run **Service unavailable · 503**. After three failed attempts, open **Dead letters**. Change `amount` from `80` to `150` and replay. The new action needs approval. Its history links back to the original failure.

Stop with `docker compose down`. PostgreSQL data stays in a named volume. The sample credentials are for local testing only. Review the [configuration guide](docs/DEPLOYMENT.md) before hosting.

## How a request moves through the system

```mermaid
flowchart LR
  A[Python / MCP / n8n] -->|Signed request| G[Gateway]
  G -->|Validate and deduplicate| P{Policy}
  P -->|Deny| X[Rejected]
  P -->|Review| H[Approval queue]
  H -->|Approved| Q[(PostgreSQL dispatch)]
  P -->|Allow| Q
  Q --> W[Worker]
  W -->|Bounded retries| S[Refund simulator]
  W -->|Confirmed failure| D[Dead letters]
  D -->|Edited replay| P
  W -->|Unverifiable result| U[Outcome unknown]
  G <--> R[(Redis)]
  W <--> R
  G -->|Server-sent events| C[Console]
  C -->|Review| H
```

- **Admission.** The agent signs the exact request bytes. The gateway checks identity, destination, quota and policy. A new accepted action returns `202` with an ID. Poll `GET /v1/actions/{id}` for the outcome.
- **Duplicates.** Within an agent and environment, concurrent submissions using the same key share one action. A changed payload returns `409`. A completed success returns the saved result.
- **Recovery.** Confirmed temporary failures use bounded backoff with jitter and respect `Retry-After`. An ambiguous result allows only a verified lookup under the original key while the destination guarantees retention. Otherwise the action stops at `outcome_unknown` and replay is blocked.
- **Review.** Approvals expire. A replay creates a linked action under the current policy and leaves the original attempt history intact. PostgreSQL stores the decisions and dispatch queue. Redis handles quotas, circuit state and live notifications.

## Integrate and verify

The [Python client](examples/python_sdk_client.py), [MCP tools](examples/mcp_tool_wrapper.py) and [n8n workflow](examples/n8n_workflow_template.json) submit actions to the persistent agent environment. The visitor sandbox is separate. See [integration settings](examples/README.md) and [operator access](docs/DEPLOYMENT.md).

With Docker, Python 3.12 and uv, run these from the root. Each command builds a disposable installation with two workers and removes its own volumes on exit.

```sh
uv run --project gateway --locked python -m scripts.check_core
uv run --project gateway --locked python -m scripts.chaos_bench
```

The [benchmark](BENCHMARK.md) synchronized 100 signed requests. Twenty shared one key. Of 81 distinct actions, 10 were denied, 10 waited for approval and 61 completed. All 30 injected first-attempt failures recovered. The report separates admission latency from total execution time.

See the [browser tests](console/README.md), [database and gateway tests](gateway/README.md) and [CI workflow](.github/workflows/ci.yml) for the full verification procedure.
