# Sustained signed refund traffic

[فارسی](RESULTS.fa.md) · [Architecture and trade-offs](ARCHITECTURE.md) · [Run locally](OPERATIONS.md) · [Per-minute activity](minutes.csv) · [Raw reports](results/) · [Original plan](PLAN.fa.md)

**5,000 requests/s for 30 minutes with no rejections** in the [fourth local run](results/stream-sustained.json). All 9,000,000 requests were sent on schedule and received HTTP 202. There were zero missed slots, late sends, transport errors or mismatched effects. Each minute contained 300,000 writes. One-second counts ranged from 4,908 to 5,092.

The last run completed **99.9959%** by the deadline. At cutoff, 256 actions were committed and unfinished, and 116 had yet to commit. The remaining 372 finished during drain. All nine million receipts matched nine million distinct effects. Receipt p99 was 372.54 ms and the slowest took 3.17 s. The profile can still reject overload beyond its limits.

## What ran

All services, including the four client processes and the HTTP destination, shared an Intel Core i7-11700 (8 cores, 16 logical processors) on Windows with Linux containers in Docker Desktop. Docker reported 15.54 GiB of memory. Each test started with a new PostgreSQL 16 database, Redis 7 and an empty receiver journal. The workload used a single dedicated agent, one environment and the seeded direct-allow refund policy. The initial quota was 360,000/minute. The private launcher defaults to 100/minute.

The smooth client schedules a new signed HTTP request every 200 µs across four processes. The grouped client schedules 100 independent HTTP requests every 20 ms, with 25 per process. These are different arrival distributions with the same offered rate. It rotates the amount from 1 through 100 USD and generates a new UUID key for every request. The client signs at send time, uses persistent connections and never retries. A busy client without a free socket records a miss. A write issued after the window is late. The scheduler can catch up within the window, so individual one-second counts vary. The chart and CSV use observed writes and database commits.

This is the optional stream profile. It keeps the original Python authorization and policy logic. A Go relay forms short groups of independent signed requests. PostgreSQL commits the key, policy decision and exclusive right to dispatch together. Only then can the agent receive a 202 or the relay contact the receiver. Completion requires a separate transaction. The local Go simulator checks its key, appends the amount and currency to a file and waits for a group sync before confirming. Each permitted action makes one independent HTTP request to this receiver. No real funds move.

## Results at 5,000 requests/s

| Profile | Seconds | Connections | Missed | Late | HTTP 202 | HTTP 503 | Completed by cutoff | Backlog | p95 ms | p99 ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [Coupled](results/stream-first.json) | 60 | 2,048 | 1,527 | 0 | 298,473 | 0 | 298,060 | 307 | 110.55 | 245.64 |
| [Coupled](results/stream-wide.json) | 60 | 8,192 | 0 | 0 | 300,000 | 0 | 299,671 | 126 | 161.3 | 376.57 |
| [Coupled](results/stream-soak.json) | 1,800 | 8,192 | 0 | 0 | 8,926,270 | 73,730 | 8,926,010 | 124 | 403 | 1,111 |
| [Split, smooth](results/stream-split.json) | 60 | 24,576 | 0 | 0 | 300,000 | 0 | 299,385 | 221 | 90.92 | 168.53 |
| [Split, smooth](results/stream-final.json) | 1,800 | 24,576 | 0 | 11 | 9,000,000 | 0 | 8,999,405 | 218 | 198.04 | 366.53 |
| [Split, 20 ms](results/stream-pulse.json) | 60 | 12,288 | 0 | 0 | 300,000 | 0 | 299,800 | 0 | 109.61 | 167.7 |
| [Split, 20 ms](results/stream-qualified.json) | 1,800 | 12,288 | 20,713 | 0 | 8,979,287 | 0 | 8,978,715 | 372 | 181.31 | 1,111 |
| [Tuned, 20 ms](results/stream-io.json) | 60 | 24,576 | 0 | 0 | 300,000 | 0 | 299,700 | 128 | 76.62 | 124.64 |
| [Tuned, 20 ms](results/stream-sustained.json) | 1,800 | 24,576 | 0 | 0 | 9,000,000 | 0 | 8,999,628 | 256 | 120.02 | 372.54 |

In the [earlier beta](../v2/beta/README.md), the four-process run accepted 97,842 out of 300,000 and completed 73,879 within a minute. The stream tests changed the write model, queueing, HTTP receiver, concurrency and database settings. These measurements cannot isolate a language speedup. Other agents keep the ordinary workflow. The results exclude external providers, wide-area latency, TLS, simultaneous console users, reviews, webhooks and retries.

### Why the first long test failed

The pilot exhausted its 2,048 client sockets 1,527 times. No 503s were recorded in that pilot. After widening the driver to 8,192 connections the minute passed, but the 30-minute run rejected 73,730 requests. The median receipt was 40.50 ms and p99 reached 1,111 ms. All accepted operations still reconciled. The initial relay held each admission slot until the slowest call in its group and the group result transaction finished. Delays at the receiver or in durable writes therefore blocked new admissions. During a stall, 14 of 18 active database sessions were observed waiting on WAL writes or synchronization. This sample identifies a source of contention without establishing a physical disk limit.

The next trial split admission and delivery, increased the collection interval from 12 to 22 ms and grouped receiver syncs over a 5 ms interval. A bounded queue, up to 512 concurrent outgoing calls and a 24,576-socket driver absorb temporary stalls. PostgreSQL used 3 GiB of shared buffers, LZ4 WAL compression, a 10 GiB WAL target and a ten-minute checkpoint timeout. Both profiles used synchronous commit, fsync and full page writes. The client, queues and database changed together. The runner started the second long test after a Docker Desktop restart.

### Why the second long test still missed the gate

The smooth split run accepted all 9,000,000 requests with zero rejections. The client issued **11 writes after the deadline**, leaving 8,999,989 writes in the window. Receipt p95 was 198.04 ms from issue, 202.86 ms from the planned time. There were 8,999,405 committed successes by cutoff and 9,000,000 matched effects after drain. The [database samples](OBSERVATIONS.md) include a snapshot with 14 active clients waiting on WAL. The [raw recording](results/stream-final.json) is preserved as a failed schedule regardless of the HTTP result.

For the third trial only the client workload changed. The same gateway, database and receiver served a fixed 20 ms release schedule with 12,288 pre-opened sockets. Each release carries 100 distinct signatures, HTTP requests, policy decisions and receipts. This schedule is less dependent on sub-millisecond timer precision and delivers a larger instantaneous burst. The last planned group is at 1,799.980 seconds. The strict 1,800-second deadline, lag, latency, queue and reconciliation checks are unchanged. A result on the grouped schedule describes that traffic shape. It cannot certify smooth spacing.

### Where the third attempt stalled

The [12,288-connection run](results/stream-qualified.json) exhausted the generator's available sockets. All 8,979,287 requests it sent received 202, and 20,713 scheduled requests never left the client. In seconds 929–931 the timeline has no additional admissions or completions. The client wrote zero requests in second 931. In second 933 PostgreSQL recorded 12,032 admissions as the system caught up. The longest observed receipt took 4.54 s. At 5,000/s, 12,288 sockets can cover at most 2.46 seconds of stalled replies even when all start idle. No per-request retries were used. The recording name reflects the attempted qualification. Its schedule check failed.

The next test kept the 20 ms release schedule, restored 24,576 connections and allowed longer for initial HTTP headers. The receiver's maximum group wait changed from 5 to 10 ms to share more syncs. In the [PostgreSQL 16 WAL settings](https://www.postgresql.org/docs/16/runtime-config-wal.html#GUC-WAL-INIT-ZERO), `wal_init_zero=off` skips pre-filling new WAL files with zeroes. Space must remain available as records are written. The runner checks the chosen setting as well as the original durability flags. The stages changed together, so the result cannot be attributed to just one of these changes.

![Gap between writes and successful commits, plus peak committed backlog](comparison.svg)

The first chart compares cumulative writes minus committed successes at each minute boundary in the first and fourth long runs. Rejections persist in this gap. The second shows only admitted and unfinished actions, using the peak one-second boundary in each minute. The [minute table](minutes.csv) includes both intermediate runs.

### Fourth run in detail

The [complete recording](results/stream-sustained.json) passed every check. Each of the four processes sent 2,250,000 requests. There were exactly 300,000 writes in each minute, with 4,908–5,092 writes per second. Successful commits per minute ranged from 299,328 to 300,384. Completions sometimes exceed the new arrivals in a minute as previous work finishes.

| Measurement | Observed |
| --- | ---: |
| HTTP 202 read by the client inside the window | 8,999,761 |
| Admissions committed by 1,800 s | 8,999,884 |
| Successes committed by 1,800 s | 8,999,628 |
| Successful commits per second inside the window | 4,999.79 |
| Successful results after drain | 9,000,000 |
| Receipt p50 / p95 / p99 / maximum in ms | 55.73 / 120.02 / 372.54 / 3,173.149 |
| Receipt p95 / p99 from planned issue in ms | 123.26 / 378.54 |
| Scheduling lag p99 in ms | 5.70 |
| Peak committed backlog / midpoint / end | 5,828 / 256 / 256 |
| Peak unpublished events / after drain | 8,448 / 0 |
| Missing or duplicate effects, amount mismatches, unknown outcomes | 0 |
| Database size before audit | 5,306,145,815 bytes |
| WAL generated | 10,694,752,816 bytes |
| Client receipt file / receiver journal | 951,180,000 / 279,000,000 bytes |

The 372 successes outside the window include 116 operations whose admission committed after cutoff and 256 already admitted at cutoff. The earlier and final samples may be busy even when the midpoint and end backlogs match. Initial and final clock sync half-round-trips were below 0.08 ms and the estimated offset changed by about 0.018 ms. This was one passing run under a particular local workload. The test does not demonstrate a hard maximum delay, an exact count for every one-second interval, or a guarantee under arbitrary traffic.

## What qualifies

* **Load** — All scheduled writes must occur inside the window. No missed sends, transport errors, rejected requests or other HTTP codes are allowed. The generator's p99 schedule lag must be at most 100 ms. Receipt p95 must be strictly below 200 ms, measured from issue through reading the full 202. A receipt acknowledges durable admission. It does not confirm the refund.
* **Service** — At least 99% of scheduled actions must have a successful result committed before the deadline. The committed but unfinished queue must end at or below 2,500 and grow by no more than 1,000 from the midpoint. The publisher is sampled once per second, with less than one second of sampling error and at most 15,000 unpublished events per sample.
* **Reconciliation** — After drain, both queues must be empty. Each accepted client receipt must match one reservation, claim, successful result and distinct receiver effect. The audit loads the client spool and receiver file independently, checks uniqueness and joins keys, IDs, amounts, currency, identity, policy revision, response and time ordering. It rejects missing, extra, uncertain or inconsistent results. It runs outside the traffic window.
* **Duration** — A passing minute authorizes the larger run. The sustained check requires 5,000/s for at least 1,800 seconds. A successful short test does not qualify.

The timeline uses PostgreSQL transaction commit timestamps on immutable rows, aligned to the generator clock. A commit timestamp is distinct from the time the client receives the response. The report separates HTTP responses received before cutoff, total responses, committed admissions, committed successes and post-drain totals. `drain_observed_s` includes client file aggregation and statistics queries. It is not a direct measure of the final refund's latency. In the CSV, cumulative writes minus stored includes rejected traffic and requests not committed yet. The committed backlog counts only stored actions still missing a success at that instant. Neither number includes driver misses.

The [first pilot](results/stream-first.json) retains its original output. Its two stored flags for reconciliation and deadline are false because the initial evaluator compared integer HTTP codes against string keys. Recomputing them gives true. The missed schedule still fails. A [regression test](../../scripts/tests/test_stream_check.py) covers the discrepancy. The minute export and strict recheck start with the next recording. The first implementation is in [edc2cea](https://github.com/parsa-saadati/ActionGate/commit/edc2cea). The smooth split delivery test used [2ae6f52](https://github.com/parsa-saadati/ActionGate/commit/2ae6f52). The grouped driver is in [98d56c0](https://github.com/parsa-saadati/ActionGate/commit/98d56c0). The fourth run used the service and driver changes in [fd1ce81](https://github.com/parsa-saadati/ActionGate/commit/fd1ce81).

## Reproduce

Use a trusted checkout on a quiet host. Install Docker Compose v2 with Linux containers, uv and Python 3.12. The commands run separate deployments with random project names, loopback ports, credentials and volumes. They do not use an existing application or accept an external target. Run sequentially, using new output names. The large test checks both host and Docker free space and requires a matching passing preflight. Allow additional disk space for images, WAL, temporary joins and the Docker virtual disk. The runner removes its own test volumes on exit.

```sh
uv run --project gateway --locked python -m scripts.stream_run --smoke
uv run --project gateway --locked python -m scripts.stream_run --pulse-ms 20 --connections 24576 --out deliverables/short.json
uv run --project gateway --locked python -m scripts.stream_run --seconds 1800 --pulse-ms 20 --connections 24576 --preflight deliverables/short.json --out deliverables/long.json
uv run --project gateway --locked python -m scripts.stream_check deliverables/short.json deliverables/long.json --minutes deliverables/minutes.csv --require-sustained
```

For smooth scheduling, omit the pulse and connection options from both traffic commands and choose new filenames. To check the published summaries without Docker, run this from the repository root. CI also runs the full service smoke test and independent 160/s and 200/s audits. It does not repeat the host-specific 30-minute test.

```sh
uv run --project gateway --locked python -m scripts.stream_check docs/stream/results/stream-wide.json docs/stream/results/stream-soak.json docs/stream/results/stream-split.json docs/stream/results/stream-final.json docs/stream/results/stream-pulse.json docs/stream/results/stream-qualified.json docs/stream/results/stream-io.json docs/stream/results/stream-sustained.json --require-sustained
```

The raw reports include the one-second timeline and samples, aggregate HTTP counts and timing histograms summarized by percentiles. They omit client keys, credentials and individual transactions. Repeating the deployment is necessary for a new per-effect audit. For failure recovery, storage growth and the private launcher's different quotas, see the [operations guide](OPERATIONS.md).
