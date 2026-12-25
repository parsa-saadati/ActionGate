# ActionGate

[فارسی](README.fa.md) · [API](contracts/openapi.yaml) · [Connect a service](docs/WEBHOOK.md) · [Deployment](docs/DEPLOYMENT.md) · [Load test](docs/BURST.md)

A refund succeeds, then the connection drops. The agent sees a timeout. A second attempt with a new key could pay the customer twice.

ActionGate is a self-hosted gateway that checks signed actions against your policies, holds sensitive ones for review and records each attempt. When a reply is lost, the worker can recover a verified result under the original key. If the destination cannot confirm the outcome, ActionGate blocks replay until you reconcile it.

https://github.com/user-attachments/assets/4714e43e-af8a-4d59-85b5-a660e79892f2

[Download the full-resolution MP4](docs/ActionGate.mp4?raw=1) · 2 min 09 s · Persian captions and sound effects

| Time | Walkthrough |
| --- | --- |
| 00:00 | Why a timeout can lead to a duplicate refund |
| 00:16 | Review a $176 request in the console |
| 00:47 | Recover a reply after the connection drops |
| 00:57 | Inspect failed attempts, edit the amount and review the replay |
| 01:35 | Follow 5,000 signed requests through the queue |
| 02:01 | Connect a fulfillment service |

## What happens when 5,000 requests arrive together?

We opened 5,000 connections in Docker and wrote all signed requests in **87 ms**. The first run returned 313 HTTP 503s. After grouping database writes with the same worker count, all 5,000 requests received receipts. The simulator recorded one operation per unique key.

| Workload | HTTP responses | Completed operations | Time to drain |
| --- | --- | ---: | ---: |
| 5,000 unique keys | 5,000 accepted | 5,000 | 22.66 s |
| 1,000 repeats among 5,000 | 4,000 accepted, 851 cached, 149 in progress | 4,000 | 20.16 s |
| 100 requests per minute allowed | 100 accepted, 4,900 rate limited | 100 | 4.00 s |

In the unique-key run, 95% of responses arrived within 9.33 seconds. This measures a single local burst. Sustained throughput, public network latency and payment provider capacity remain unmeasured.

```sh
uv run --locked --project gateway python -m scripts.burst
```

[Download the interactive report](docs/Burst.report.html?raw=1) and open it locally, or open `burst-result.report.html` from your own run to replay the queue timeline or load a different result JSON. The [test method and raw samples](docs/BURST.md) include the failed baseline, host resources, quota changes and reconciliation checks.

## Run locally

From the repository root with Docker Compose v2 installed, run

```sh
docker compose up --build --wait
```

Open the [console](http://127.0.0.1:18080/) or [interactive API docs](http://127.0.0.1:18080/docs). Use the exact loopback address so the browser origin matches the configured value. The console supports English and Persian. Each new visitor session has separate actions, rules, quotas and circuit state.

1. Choose **Run scenario → High-value refund**. Set the amount to $176, or keep the $150 default. Both exceed the $100 review threshold. Approve it and inspect the simulator response in the timeline.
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
  W -->|Approved event| E[Configured HTTPS receiver]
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

The browser sandbox uses a local simulator and moves no money. To deliver your own JSON to an HTTPS endpoint, configure a [reviewed webhook](docs/WEBHOOK.md) and submit a [shipment event](examples/shipment.json) with the [command-line client](examples/send_event.py). The endpoint is fixed by the operator. Delivery is disabled by default.

The [Python client](examples/python_sdk_client.py), [MCP tools](examples/mcp_tool_wrapper.py) and [n8n workflow](examples/n8n_workflow_template.json) submit actions to the persistent agent environment. The visitor sandbox is separate. See [integration settings](examples/README.md) and [operator access](docs/DEPLOYMENT.md).

With Docker, Python 3.12 and uv, run these from the root. Each command builds a disposable installation with two workers and removes its own volumes on exit.

```sh
uv run --project gateway --locked python -m scripts.check_core
uv run --project gateway --locked python -m scripts.chaos_bench
```

The [benchmark](BENCHMARK.md) synchronized 100 signed requests. Twenty shared one key. Of 81 distinct actions, 10 were denied, 10 waited for approval and 61 completed. All 30 injected first-attempt failures recovered. The report separates admission latency from total execution time.

See the [browser tests](console/README.md), [database and gateway tests](gateway/README.md) and [CI workflow](.github/workflows/ci.yml) for the full verification procedure.
