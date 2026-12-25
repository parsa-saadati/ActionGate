# How much work survives a minute at 5,000 requests per second?

With four gateway processes and four worker containers the optimized local stack answered **300,000 signed POSTs**. It issued 55,540 receipts and rejected 244,460 requests before admission with HTTP 503 and `Retry-After: 1`. Every accepted action completed on the simulator. The system could not sustain 5,000 successful operations per second.

![Cumulative stored and completed operations during the run and drain](sustained/queue.svg)

## Measurements

| Run and per-second samples | Written / scheduled | Final HTTP 202 | HTTP 503 | Completed near 60 s | Receipt p95 | Final observation |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| [Original worker, target 5,000/s](sustained/before.json) | 37,449 / 300,000 | 37,449 | 0 | 3,851 | 23,046 ms | 31,408 unfinished at 120.37 s |
| [4 API, 4 workers, 5,000/s](sustained/5000.json) | 300,000 / 300,000 | 55,540 | 244,460 | 26,025 | 1,612 ms | Empty by 107.12 s |
| [2 API, 6 workers, 5,000/s](sustained/six-workers.json) | 300,000 / 300,000 | 35,074 | 264,926 | 34,575 | 1,151 ms | Empty by 61.05 s |
| [Optimized, 400/s](sustained/400.json) | 24,000 / 24,000 | 24,000 | 0 | 23,911 | 115 ms | Empty by 61.00 s |
| [Optimized, 500/s](sustained/500.json) | 30,000 / 30,000 | 30,000 | 0 | 29,894 | 156 ms | Empty by 61.01 s |
| [Optimized, 600/s](sustained/600.json) | 36,000 / 36,000 | 36,000 | 0 | 35,705 | 290 ms | Empty by 61.01 s |

In the baseline, 262,551 scheduled arrivals found no idle socket. They never reached the gateway. The test stopped observing after a further minute and removed the disposable stack with work still pending. Its trace includes different counts from the last queue sample, subsequent checks and simulator counters because workers were still processing.

Under the optimized 5,000/s load, 55,147 receipts had arrived and 29,058 operations were queued or executing near the end of traffic. The database and client are sampled separately. At the final check there were 55,540 unique actions, 55,540 successful attempts, 55,540 completed dispatches, 166,620 audit events, 55,540 simulator calls and 55,540 simulated refunds. There were no mismatched receipts, network errors or unpublished events. Mean time from creating an action to starting its first attempt was 27.68 s. Mean upstream round trip was 62 ms. Most delay came from waiting for a worker.

With two API processes and six workers, the same 300,000 requests yielded 35,074 receipts. All 35,074 reached the simulator exactly once. Completion under load rose to 576/s and only 179 operations were queued or running at the sample near 60 seconds. This profile shed more traffic in exchange for much shorter waits. Mean queue time fell to 235 ms. An [earlier run with only 512 connections](sustained/limited-client.json) missed 3,984 scheduled arrivals and is excluded from the comparison.

The 400/s run used the four-process, four-worker settings. It returned 24,000 receipts, with mean queue time of 85 ms and no rejections. Its final 78 outstanding committed operations cleared by the next sample. At 500/s and 600/s we reduced the gateway to two API processes to group more requests in each transaction. The 600/s run also used six worker containers. All 36,000 keys and amounts reconciled against 108,000 audit events, 36,000 dispatches, 36,000 attempts and 36,000 simulated refunds. Mean queue time rose to 142 ms. One-minute observations establish useful operating points on this host. They do not predict continuous multi-hour capacity.

## Where the time went

1. **Finding work.** The [original PostgreSQL plan](sustained/claim-before.txt) scanned the dispatch table and looked up 15,699 action rows before selecting a single job. Execution took 264.508 ms. The [updated plan](sustained/claim-after.txt) locked the leading due dispatch before joining its action. It read 49 index entries and looked up one action in 1.652 ms. These are individual `EXPLAIN (ANALYZE, BUFFERS)` samples with approximately 15,000 waiting jobs. Both probes selected IDs and used a one-job limit. Actual workers claim up to their configured concurrency.
2. **Per-request overhead.** Each agent's signed batch uses one atomic Redis quota check across both rolling windows. PostgreSQL bulk inserts preserve per-key decisions and receipts wait for commit. Full in-memory queues return 503 without creating a receipt. A caller should back off and retain the operation key. The load client never retries.
3. **Dispatch and completion.** Workers group claims and circuit checks, release locks before network calls and commit ordinary successes together. A stale result cannot overwrite a newer action version. Replays, uncertain outcomes and failures retain their separate state transitions. Notification publishing reads an indexed page of pending events and continues immediately on full pages.
4. **Remaining limit.** With four API processes and four workers the gateway returned about 918 receipts/s while workers finished about 433 actions/s during the high-load interval. That gap explains the growing durable queue. More admission capacity alone would increase the backlog. Size workers, database I/O and receiver capacity together, then set traffic budgets against the slowest stage.

## Reproduce

Run from the root with Docker Compose v2, Linux containers and uv. The private test network has no route configured for delivery to external providers. Each run creates a dedicated PostgreSQL volume and removes it at the end. Use a host that can open the selected number of sockets. Use a distinct output name for each run.

```sh
uv run --project gateway --locked python -m scripts.sustained --rate 400 --seconds 60 --connections 512 --out sustained-400.json
uv run --project gateway --locked python -m scripts.sustained --rate 500 --connections 512 --processes 2 --out sustained-500.json
uv run --project gateway --locked python -m scripts.sustained --rate 600 --connections 512 --processes 2 --replicas 6 --out sustained-600.json
uv run --project gateway --locked python -m scripts.sustained --rate 5000 --seconds 60 --drain 180 --out sustained-5000.json
uv run --project gateway --locked python -m scripts.sustained --rate 5000 --processes 2 --replicas 6 --drain 180 --out sustained-six.json
```

The 5,000/s commands are expected to **exit 1 on overload** after writing its report. `reconciled` checks integrity of admitted work. `all_accepted` also requires a receipt for every scheduled operation. The test's `kept_up` flag additionally requires 99% of scheduled operations completed in the sample nearest the end of the load window and p99 scheduling delay at most 100 ms. Inspect the time series for backlog growth even when that flag passes. Rebuild the chart from the committed recording with `uv run --project gateway --locked python -m scripts.sustained_chart`.

## Measurement boundaries

- One Docker Desktop host shared by generator and services, with 16 logical CPUs and about 15.5 GiB available to Docker. PostgreSQL 16, Redis 7, one simulator, four gateway processes and four worker containers unless specified above. The original run used six concurrent jobs per worker and the optimized runs used 24. Admission groups were at most 64. The optimized waiting limit was 128 per agent per API process instead of 8,192. Per-request access logging was disabled for the optimized tests. Database auditing stayed on.
- The original run used the application at `a8dff99` with the test driver and raised simulator cache limit. The final generator uses uvloop. The test profiles change multiple variables, including concurrency and logging. The difference in observed rates reflects the complete configurations.
- A single agent signs unique refund requests for amounts from $1 through $100. The environment and agent budgets and the simulator's retention capacity cover the entire run. This exercises the signed HTTP route, policy engine, dispatch, simulator, audit history and notifications. It excludes approvals, public internet latency, TLS termination and real provider limits. The [fault benchmark](../BENCHMARK.md) covers retries.
- The generator preconnects HTTP/1.1 keep-alive sockets and schedules writes against a monotonic clock independently of replies. It counts missed slots instead of silently rescheduling them. At 5,000/s with four workers it used 4,096 sockets and recorded 4,621 to 5,379 writes per one-second bin. All writes occurred inside 60 seconds. The 400–600/s runs used 512 sockets. Lower rates need fewer connections to avoid idle keep-alive expiry.
- HTTP latency is measured from writing the request until reading its response. Receipt percentiles exclude fast rejections. The completion sample is the closest database observation to 60 seconds. Drain includes event publication and approximately one second of sampling resolution. The client and database observations are not an atomic snapshot. Successful reconciliation also verifies each key, action ID and refunded amount.
