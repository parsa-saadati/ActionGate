# ActionGate

**Preview 2.0.0-rc.1** · [Previous version](https://github.com/parsa-saadati/ActionGate/tree/v1.0.0) · [Stream profile](docs/stream/OPERATIONS.md)

[فارسی](README.fa.md) · [API](contracts/openapi.yaml) · [Connect a service](docs/WEBHOOK.md) · [Deployment](docs/DEPLOYMENT.md) · [Sustained load](docs/stream/README.md) · [Burst](docs/BURST.md)

A refund succeeds, then the connection drops. The agent sees a timeout. A second attempt with a new key could pay the customer twice.

ActionGate is a self-hosted gateway that checks signed actions against your policies, holds sensitive ones for review and records each attempt. When a reply is lost, the worker can recover a verified result under the original key. If the destination cannot confirm the outcome, ActionGate blocks replay until you reconcile it.

![ActionGate sandbox with a live preview of the approval rule](docs/stream/console.png)

The walkthrough below shows the previous console. The current version opens each section in a modal and includes direct receipt lookup, an approval threshold preview and the live action rate.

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

## What can v2 sustain on one machine?

**5,000 requests/s for 30 minutes with no rejections** in the [fourth local run](docs/stream/results/stream-sustained.json). All 9,000,000 requests were sent on schedule and received HTTP 202. There were zero missed slots, late sends, transport errors or mismatched effects. Each minute contained 300,000 writes. One-second counts ranged from 4,908 to 5,092.

| 30-minute run | HTTP 202 | HTTP 503 | Missed | Late | Receipt p95 | Successful by cutoff |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [Coupled delivery](docs/stream/results/stream-soak.json) | 8,926,270 | 73,730 | 0 | 0 | 403 ms | 8,926,010 |
| [Split, smooth arrivals](docs/stream/results/stream-final.json) | 9,000,000 | 0 | 0 | 11 | 198.04 ms | 8,999,405 |
| [Split, 12,288 connections](docs/stream/results/stream-qualified.json) | 8,979,287 | 0 | 20,713 | 0 | 181.31 ms | 8,978,715 |
| [Tuned, 24,576 connections](docs/stream/results/stream-sustained.json) | **9,000,000** | **0** | **0** | **0** | **120.02 ms** | **8,999,628** |

The last run completed **99.9959%** by the deadline. At cutoff, 256 actions were committed and unfinished, and 116 had yet to commit. The remaining 372 finished during drain. All nine million receipts matched nine million distinct effects. Receipt p99 was 372.54 ms and the slowest took 3.17 s. The profile can still reject overload beyond its limits.

The fourth test scheduled 100 independently signed requests every 20 ms for one agent with an allow policy on a local HTTP refund simulator. The generator, services, Redis and PostgreSQL shared an i7-11700 and 15.54 GiB of Docker memory. There was no TLS, remote payment service or concurrent console traffic. This optional profile is separate from the default installation. The earlier smooth attempt had zero rejections but 11 late sends. The first grouped attempt missed 20,713 sends.

[Per-run results and commands](docs/stream/README.md) · [Raw measurements](docs/stream/results/) · [Minute table](docs/stream/minutes.csv) · [Architecture](docs/stream/ARCHITECTURE.md) · [Install and roll back](docs/stream/OPERATIONS.md)

![Thirty minutes of offered traffic versus committed refunds and the peak pending queue](docs/stream/comparison.svg)

### Why split admission and delivery?

In the first long run a slow receiver could hold admission slots until the last call in each group finished. The new Go relay collects independently signed requests and hands committed dispatch rights to a bounded delivery queue. Python retains the existing policy and signature checks. PostgreSQL enforces key uniqueness and records the decision and dispatch right atomically before the relay can issue a receipt. Separate result commits keep downstream HTTP outside the transaction. Redis shares quotas, circuit state and live updates across processes. If delivery becomes uncertain the stream profile blocks automatic replay. An operator can inspect the receiver journal by action ID.

### Try the stream profile

With Docker Compose, Python 3.12 and uv, run the following from the repository root.

```sh
uv run --project gateway --locked python -m scripts.stream_local start
uv run --project gateway --locked python -m scripts.stream_local example
```

The example checks that submitting the original key again returns the saved result. Open the [local console](http://127.0.0.1:18081) for a separate visitor sandbox. See the [operator instructions](docs/stream/OPERATIONS.md) for the signed example's receipt. Press `/` to search the log and paste a full receipt ID to search across pages. Use `uv run --project gateway --locked python -m scripts.stream_local stop` to stop the stack and retain its data.

### Earlier beta.1 measurements

**The beta did not reach 5,000 requests/s.** In the four-process minute, all 300,000 signed requests were sent on schedule. The API accepted 97,842 and returned 202,158 overload responses. By 60 seconds, 73,879 had completed. Clearing the rest took another 16.73 seconds.

Only one of the two 1,000/s runs passed. The first accepted 60,000 requests with p95 at 182.18 ms. The repeat rejected 291 requests and p95 rose to 449.85 ms. Both 700/s windows passed, first on a fresh database and then with the prior 42,000 actions retained. All 84,000 requests were accepted and reconciled, with p95 receipt times of 58.35 and 80.76 ms respectively. At 1,200/s all 72,000 requests received receipts, but p95 latency was 219.32 ms against a 200 ms budget. These are one-minute tests on one machine with the HTTP refund simulator. The beta.1 profile did not qualify for the longer test.

See the [beta report and reproduction commands](docs/v2/beta/README.md), [console investigation](docs/v2/beta/before.csv), [window-by-window audit](docs/v2/beta/windows.csv) and [optional deployment profile](docs/DEPLOYMENT.md#optional-single-host-profile). The measurements below used an earlier build and methodology.

### Earlier alpha measurements

**In a 60-second run at 1,900 requests/s, all 114,000 requests received HTTP 202.** This measurement preceded the last outbox update. The simulator completed 113,519 refunds near the end of traffic and all 114,000 by the next sample. Every receipt matched its stored action and amount. The final count was 114,000 successful attempts and 342,000 audit events.

After the final event relay change, the three-minute 1,400/s trial met all criteria. It sent 252,000 of 252,000 scheduled requests and completed 251,717 operations near the deadline. All 252,000 actions reconciled by 181 seconds. The peak sampled notification backlog fell from [275,691 in the first run](docs/v2/results/v2long1400.json) to 730 in the repeated test. Receipt p95 rose from 125 to 195 ms. The three-minute 1,800/s trial missed 37,979 sends and had 21,003 unfinished operations at the deadline. A zero in the 503 column alone does not establish capacity.

**5,000/s overloaded the alpha profile.** With identical service counts and limits, completed operations during the minute rose from 734/s on v1 to 1,434/s on v2. The final four-process run completed 1,867/s under overload. All 113,125 accepted actions finished, and 186,875 requests received retryable 503s. Processing rejected traffic also takes resources.

| Offered /s | Seconds | Missed | HTTP 202 | HTTP 503 | Completed near cutoff | Receipt p95 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [1,400 · v2, revised relay](docs/v2/results/v2relay1400.json) | 180 | 0 | 252,000 | 0 | 251,717 | 195 |
| [1,800 · v2, 128 MiB cache](docs/v2/results/v2long1800.json) | 180 | 37,979 | 286,021 | 0 | 264,845 | 730 |
| [1,900 · v2](docs/v2/results/v2final1900.json) | 60 | 0 | 114,000 | 0 | 113,519 | 175 |
| [5,000 · v1 baseline](docs/v2/results/v2base.json) | 60 | 0 | 44,546 | 255,454 | 44,098 | 740 |
| [5,000 · v2 matched settings](docs/v2/results/v2final5000.json) | 60 | 0 | 86,451 | 213,549 | 86,035 | 463 |
| [5,000 · v2 tuned](docs/v2/results/v2tuned5000.json) | 60 | 0 | 99,756 | 200,244 | 99,233 | 681 |
| [5,000 · v2, 4 API](docs/v2/results/v2relay5000.json) | 60 | 0 | 113,125 | 186,875 | 112,130 | 698 |

![Completed operations at 5,000/s and the unfinished queue at 1,900/s](docs/v2/capacity.svg)

The load generator, local HTTP simulator, PostgreSQL, Redis and application shared one i7-11700 host. Every sustained request used a unique key. Accepted requests were counted only after commit. The matched runs used two API processes and six workers. The chart compares those runs with the three-process profile. The tests cover short windows on a clean database. The alpha tests did not verify a 30-minute rate.

The [Step 1 isolation tests](docs/performance/step-1/README.md) measured a median of **1,833 committed receipts/s** with workers paused and **1,560 completions/s** while draining with no new traffic. These are separate short experiments on the same host. In the full run with all 60,000 requests sent on time, 45,732 received HTTP 503. Concurrent console reads also exposed a correctness issue. The simulator applied 89 refunds that the gateway later marked `outcome_unknown` across three test windows. See the [per-window evidence](docs/performance/step-1/windows.csv).

The [Step 0 measurement guide](docs/performance/step-0/README.md) separates scheduled traffic, committed receipts and completed refunds. It includes a driver calibration, a comparison of observer costs and a key-by-key audit against the local destination.

[Reproduce these runs and review migration trade-offs](docs/v2/OPERATIONS.md) · [Test history in Persian](docs/v2/RESULTS.fa.md) · [Original v1 measurements](docs/SUSTAINED.md)

## What happens when 5,000 requests arrive together?

In the [v2 duplicate test](docs/v2/results/v2dupes.json), the client sent 5,000 requests in 94 ms. The 4,000 unique keys produced 4,000 simulator operations. Of the 1,000 repeats, 991 received a stored response and nine saw an operation in progress. The queue drained in 5.54 seconds.

In the earlier burst experiment shown in the video, we opened 5,000 connections in Docker and wrote all signed requests in **87 ms**. The first run returned 313 HTTP 503s. After grouping database writes with the same worker count, all 5,000 requests received receipts. The simulator recorded one operation per unique key.

| Workload | HTTP responses | Completed operations | Time to drain |
| --- | --- | ---: | ---: |
| 5,000 unique keys | 5,000 accepted | 5,000 | 22.66 s |
| 1,000 repeats among 5,000 | 4,000 accepted, 851 cached, 149 in progress | 4,000 | 20.16 s |
| 100 requests per minute allowed | 100 accepted, 4,900 rate limited | 100 | 4.00 s |

In the unique-key run, 95% of responses arrived within 9.33 seconds. This measures a single local burst. Public network latency and real payment provider capacity remain unmeasured.

```sh
uv run --locked --project gateway python -m scripts.burst
```

[Download the interactive report](docs/Burst.report.html?raw=1) and open it locally, or open `burst-result.report.html` from your own run to replay the queue timeline or load a different result JSON. The [test method and raw samples](docs/BURST.md) include the failed baseline, host resources, quota changes and reconciliation checks.

## Run locally

Use a separate Compose project for the preview. If v1 is still running, [change the ports and origin](docs/v2/OPERATIONS.md#running-alongside-v1) before starting v2. The commands below assume the default ports are available.

From the repository root with Docker Compose v2 installed, run

```sh
docker compose -p actiongate-v2 up --build --wait
```

Open the [console](http://127.0.0.1:18080/) or [interactive API docs](http://127.0.0.1:18080/docs). Use the exact loopback address so the browser origin matches the configured value. The console supports English and Persian. Each new visitor session has separate actions, rules, quotas and circuit state.

1. Choose **Run scenario → High-value refund**. Set the amount to $176, or keep the $150 default. Both exceed the $100 review threshold. Approve it and inspect the simulator response in the timeline.
2. Run **Lost response**. The simulator records the refund before dropping the response. The worker retrieves the stored result with the original key.
3. Run **Service unavailable · 503**. After three failed attempts, open **Dead letters**. Change `amount` from `80` to `150` and replay. The new action needs approval. Its history links back to the original failure.

Stop with `docker compose -p actiongate-v2 down`. PostgreSQL data stays in a named volume. The sample credentials are for local testing only. Review the [configuration guide](docs/DEPLOYMENT.md) before hosting.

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
