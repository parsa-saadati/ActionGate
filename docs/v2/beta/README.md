# ActionGate 2.0.0-beta.1

[Persian report](RESULTS.fa.md) · [Test windows](windows.csv) · [Earlier console windows](before.csv) · [Raw recordings](results/) · [Deployment](../../DEPLOYMENT.md) · [Release plan](../RELEASE-PLAN.fa.md)

ActionGate accepts signed requests, applies policy and quota checks, and returns a receipt only after the request and any dispatch or review task commit together. The worker records its claim before contacting the receiver. The API supports the local refund simulator and an [operator-configured HTTPS webhook](../../WEBHOOK.md). A live payment provider needs its own adapter and recovery contract.

## Release decision

The 5,000/s acceptance gate failed. Each of the three one-minute tests sent 300,000 signed requests on schedule. With four API processes, 97,842 were accepted, 73,879 completed by 60 seconds and the remaining accepted actions finished during drain. The 202,158 HTTP 503 responses count as rejections. The 23,396 committed but incomplete actions at cutoff exclude receipts committed later. A larger committed queue explains part of the apparent improvement in admission. The 30-minute qualification was skipped under the [measurement protocol](../MEASUREMENT.fa.md).

| Case | Seconds | HTTP 202 | HTTP 503 | Success in window | Receipt p95 | Capacity gate |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| [1,000/s](results/rc-1000.json) | 60 | 60,000 | 0 | 59,900 | 182.18 ms | Pass |
| [1,200/s](results/rc-1200.json) | 60 | 72,000 | 0 | 71,806 | 219.32 ms | Latency |
| [1,400/s](results/rc-1400.json) | 60 | 79,389 | 4,611 | 78,317 | 453.83 ms | Overload |
| [5,000/s, three API processes](results/rc-5000.json) | 60 | 79,652 | 220,348 | 69,255 | 1,191 ms | Overload |
| [5,000/s, four API processes](results/rc-balanced.json) | 60 | 97,842 | 202,158 | 73,879 | 859.94 ms | Overload |
| [1,000/s, repeat](results/rc-repeat.json) | 60 | 59,709 | 291 | 59,244 | 449.85 ms | Overload |
| [5,000/s, two API processes](results/rc-target.json) | 60 | 70,696 | 229,304 | 69,544 | 1,279 ms | Overload |
| [700/s, fresh](results/rc-pair.json) | 60 | 42,000 | 0 | 41,965 | 58.35 ms | Pass |
| [700/s, with history](results/rc-pair.json) | 60 | 42,000 | 0 | 41,925 | 80.76 ms | Pass |

Only one of the two 1,000/s runs passed. The first accepted 60,000 requests with p95 at 182.18 ms. The repeat rejected 291 requests and p95 rose to 449.85 ms. Both 700/s windows passed, first on a fresh database and then with the prior 42,000 actions retained. All 84,000 requests were accepted and reconciled, with p95 receipt times of 58.35 and 80.76 ms respectively. The four-process 5,000/s run accepted 18,190 more requests than the three-process run and completed only 4,624 more inside the minute. The backlog rose from 9,821 to 23,396. The final two-process test left 256 committed actions outstanding at cutoff, with 896 more admissions committed after the deadline.

These tests used a shared i7-11700 with 8 physical cores and 16 logical processors. Docker reported 15.54 GiB of memory. All services ran on this machine, including the open-loop load generator, simulated destination and database. Every action had a new idempotency key, a fresh signature and an amount between 1 and 100 USD. PostgreSQL kept synchronous commit, fsync, full page writes and commit timestamps enabled. No retries filled gaps in the schedule. The receipts, attempts, audit versions, final amounts, currencies and independent effects reconciled after drain in these tests. Timing, background load, process counts and workload history vary. These are individual observations, not production guarantees. They do not establish an absolute hardware limit or a speedup relative to the archived alpha.

## What changed

* The console and action listing use one read-only repeatable-read transaction per snapshot. These reads no longer lock action rows in the opposite order to completion. The worker retries an aborted result write up to twice for SQLSTATE `40P01` or `40001`. Each attempt rechecks scope, claim and version in a fresh transaction. The already received response stays in memory. A process crash or persistent database failure can still require reconciliation. A timed-out provider call follows the original conditional retry rules.
* The relay packs up to 512 ordered changes per page by environment, keeps each audit record and commits removal from the outbox only after Redis publication succeeds. One authorization check covers the bounded packet. The public stream emits every change by default. The optional `mode=latest` sends one refresh hint per group. The console refreshes the latest page, asks for older pages on demand and requests 60 time buckets separately on paginated workspaces. Pending approvals, unresolved failures, the focused action and related replay links remain available. Filtering in the history dialog applies to the page on display.
* Ordinary eligible first-attempt refunds read a narrow set of locked columns. Mixed batches, retries, expiring environments, approvals and webhooks keep the general checks. HTTP concurrency is bounded. Optional pipelining overlaps one outstanding result write with a new group of calls. It remains disabled in the supplied profile because it did not improve the paired 96-slot experiments.
* A configurable admission wait lets a short burst share a transaction. Redis charges each admitted slot in both rolling windows with one multi-member write per sorted set. A full admission queue still returns HTTP 503 with a retry hint. Raising the pending limit cannot make the worker or the destination faster.

## What limits the full run?

The [12-second isolation test](results/rc-split.json) used four generators, four API processes and four workers. Four socket writes were late. With workers paused, PostgreSQL committed 30,726 admissions inside the input window (2,560.5/s) and 31,744 overall. Once the input stopped and workers were released, 31,744 refunds completed at 2,164.03/s. Both stages fell short of 5,000/s even in isolation. This is a diagnostic run. The rates cannot be added or used to qualify capacity.

The mean admission store took 35.22 ms per instrumented batch and validation took 7.44 ms. During drain the mean group claim and result write took 31.40 and 30.52 ms respectively. Individual HTTP calls averaged 11.79 ms and ran concurrently. Timers overlap. In the [four-process overload](results/rc-balanced.json) PostgreSQL used 3.56 CPU cores on average, the gateway 3.27, the drivers 2.20, workers 1.52 and Redis 0.07. These observations point to the cost of durable admissions, claim and result transactions and contention with the co-located load generator. They cannot establish the maximum disk throughput or predict a gain from a language change.

### Live console

Each pair below used two 12-second windows at an offered 1,200/s with 512 connections. The second window retained the first window's history. Rows show successful commits per second and p95 age of received changes. Refresh hints do not represent all changes. The complete stream transmits every change without periodic console reads in this experiment.

| Workload | Fresh commits/s | History commits/s | Event age p95 fresh / history | Missed / late writes in first window |
| --- | ---: | ---: | ---: | ---: |
| [One viewer with refresh](results/rc-view1.json) | 1,175.08 | 1,147.25 | 193.86 / 110.54 ms | 0 / 0 |
| [Ten viewers with refresh](results/rc-view10-recheck.json) | 1,122.75 | 659.50 | 4,150 / 327.66 ms | 301 / 0 |
| [Ten complete streams](results/rc-events.json) | 1,151.17 | 712.75 | 1,880 / 1,119 ms | 6 / 65 |

The original Step 1 failures involved effects that reached the receiver. In a separate [pre-change console test](before/rc-view10.json), four of 8,206 receipts in the second window had an unknown outcome and **no recorded receiver effect**. No deadlocks were reported. An [immediate repeat](before/rc-idle.json) did not reproduce it. The worker now retires idle connections after two seconds, logs only the type of a transport exception and has a dropped-reply regression test. Both subsequent ten-viewer windows reconciled all 22,344 accepted operations. The cause of the four missing confirmations remains unproven. The [earlier pair and its repeat](before.csv) are archived separately. Rechecking `docs/v2/beta/before` with the same auditor exits 2 as expected. The previous evidence remains a release limitation.

## Repeated operation keys

The separate [5,000-request burst](burst.json) reused 1,000 keys. Exactly 4,000 actions committed, 954 duplicates returned cached results and 46 received HTTP 409 while the original was in flight. All 4,000 actions succeeded with exactly 4,000 simulator calls. The last response arrived at 4.732 seconds and the queue drained by 4.974 seconds. This checks duplicate handling independently of sustained throughput.

```sh
uv run --project gateway --locked python -m scripts.burst --requests 5000 --duplicates 1000 --replicas 3 --lanes 8 --processes 4 --out burst-repeated.json
```

## Reproduce

From the checkout root with Docker Compose and uv, run the following commands individually. The first three commands validate stored evidence without starting services. The second command is expected to exit 1. The third rechecks the earlier transport incident and should exit 2. A failed integrity or viewer check exits 2. No command takes a public load target.

```sh
uv run --locked --project gateway python -m scripts.release_check docs/v2/beta/results --require-rate 1000 --csv sustained-review.csv
uv run --locked --project gateway python -m scripts.release_check docs/v2/beta/results --require-rate 5000
uv run --locked --project gateway python -m scripts.release_check docs/v2/beta/before
```

For a new test create an empty directory named `local-runs` and run one command at a time. Each workload uses a separate temporary Compose project and removes its own services and volumes. The runner uses independent test credentials, a per-minute quota of 72 times the target rate, and simulator capacity for the entire run. The commands below leave the database of any running installation alone.

```sh
mkdir local-runs
uv run --locked --project gateway python -m scripts.stages --stage full --no-timers --processes 2 --replicas 2 --lanes 64 --wait-ms 12 --batch-size 64 --pending 384 --connections 1024 --rate 700 --seconds 60 --paired --out local-runs/pair-700.json
uv run --locked --project gateway python -m scripts.stages --stage full --no-timers --processes 2 --replicas 2 --lanes 64 --wait-ms 12 --batch-size 64 --pending 384 --connections 4096 --rate 5000 --drivers 4 --seconds 60 --out local-runs/two-5000.json
uv run --locked --project gateway python -m scripts.stages --stage full --no-timers --processes 2 --replicas 2 --lanes 64 --wait-ms 12 --batch-size 64 --pending 384 --connections 1024 --rate 1000 --seconds 60 --out local-runs/run-1000.json
uv run --locked --project gateway python -m scripts.stages --stage full --no-timers --processes 2 --replicas 2 --lanes 64 --wait-ms 12 --batch-size 64 --pending 384 --connections 1024 --rate 1200 --seconds 60 --out local-runs/run-1200.json
uv run --locked --project gateway python -m scripts.stages --stage full --no-timers --processes 3 --replicas 3 --lanes 48 --wait-ms 8 --batch-size 64 --pending 192 --connections 1024 --seconds 60 --rate 1400 --out local-runs/run-1400.json
uv run --locked --project gateway python -m scripts.stages --stage full --no-timers --processes 3 --replicas 3 --lanes 48 --wait-ms 8 --batch-size 64 --pending 192 --drivers 4 --connections 4096 --seconds 60 --rate 5000 --out local-runs/run-5000.json
uv run --locked --project gateway python -m scripts.stages --stage full --no-timers --processes 4 --replicas 4 --lanes 48 --wait-ms 6 --batch-size 64 --pending 128 --rate 5000 --drivers 4 --connections 4096 --seconds 60 --out local-runs/run-5000-four.json
uv run --locked --project gateway python -m scripts.stages --stage full --paired --rate 1200 --viewers 10 --connections 512 --out local-runs/console.json
uv run --locked --project gateway python -m scripts.stages --stage full --paired --rate 1200 --viewers 10 --stream-only --connections 512 --out local-runs/feed.json
uv run --locked --project gateway python -m scripts.stages --stage split --rate 5000 --drivers 4 --connections 4096 --out local-runs/split.json
uv run --locked --project gateway python -m scripts.release_check local-runs --require-rate 5000 --csv local-runs.csv
```

`stages` records failed capacity attempts and returns success when accounting reconciles. Use `release_check` with an exact offered rate for an automated capacity decision. A qualifying full window must run at least 60 seconds with valid dispatch timing, zero rejections, complete reconciliation, no detected deadlocks, at least 99% completion by the deadline, receipt p95 below 200 ms and the [Step 0 queue limits](../../performance/step-0/README.md). The rate check requires at least one passing window and lists individual failures in the CSV. The separate field `all_windows_passed_at_least_twice` includes only rates with at least two full windows of 60 seconds or longer where every eligible window passed. Different settings and run order can affect this summary. Read the repeat count and duration before treating a pass as evidence. The local runner caps the full workload at one million keys. A future nine-million-key qualification requires a larger durable simulator and disk planning.

The shorter recordings include development controls. `rc-control` and `rc-lock10` used the snapshot and notification changes before the claim rewrite. `rc-window` exercised the first pipeline prototype. `rc-pipe96` and `rc-group96` compare two 96-slot workers with and without overlap. The first three-process tests used a 25 ms flush timeout. The later two-process and four-process tests use 50 ms to avoid splitting a nearly complete group. `rc-view1` and both recordings in `before/` predate the shorter idle connection lifetime. `rc-view10-recheck`, `rc-events`, `rc-split`, `rc-repeat`, `rc-target` and `rc-pair` use the final console and worker paths. The 1,000/s repeat used the same process counts, lanes, batching and input schedule as the first run. In split mode the committed success count in the input window is zero by design. The drain rate is measured separately. Only viewer windows with snapshot refreshes use the compact feed. See the [isolation methodology](../../performance/step-1/README.md) for timer scope and driver validation.
