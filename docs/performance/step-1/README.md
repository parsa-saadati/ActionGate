# Isolating throughput limits in ActionGate

[Persian findings](RESULTS.fa.md) · [Per-window CSV](windows.csv) · [Recordings](results/) · [Step 0 methodology](../step-0/README.md)

This diagnostic suite starts from [24bec5a](https://github.com/parsa-saadati/ActionGate/tree/24bec5a). It uses the same signed API, admission queue, quota enforcement, workers, outbox, simulator and PostgreSQL durability settings. Trace hooks and the worker release barrier exist only in the disposable Compose override. No application image, default deployment settings or SDK behavior changed.

## Findings on the shared i7-11700 host

The target of 5,000/s with zero rejections remains open. The 49 gateway windows include failed arrival schedules and three accounting failures. Only 19 had no missed or late writes and a scheduler p99 at or below 100 ms. Treat the following fresh-database medians as diagnostics. They include all three repeats. The direct tests use their own sender. The application rows use the four-process sender.

| Measurement | Median/s | Range/s | Valid input schedules |
| --- | ---: | ---: | ---: |
| Single simulator process, direct HTTP | 4,370 | 4,264–4,506 | 0/3 |
| Four fixed simulator key owners, direct HTTP | 4,999.67 | 4,999.58–4,999.83 | 3/3 |
| Admission with consumption paused | 1,833 | 1,633–1,882 | 2/3 |
| Completion from a ready queue | 1,560 | 1,558–1,583 | No arrivals during drain |
| Full system, committed admission | 1,112 | 924–1,188 | 1/3 |
| Full system, committed success | 856 | 758–942 | 1/3 |

* **Admission** — In the [full run with valid arrivals](results/s1-2-full4.json), the client sent 60,000 requests over 12 seconds, received 14,268 receipts and 45,732 HTTP 503 responses, and saw a receipt p95 of 1,969 ms. The database had committed 13,338 admissions and 10,277 successes by the deadline. The remaining admitted jobs reconciled after drain. Pool checkout with pre-ping, the admission write and transaction exit all took longer under concurrent execution.
* **Execution** — Four workers with 48 slots each would have to complete a full cycle in 38.4 ms on average at the target. During isolated drain the median of the per-run mean cycles was 120.46 ms. Claim and start alone took 46.94 ms, and saving results took 39.06 ms per busy cycle. Both phases need attention. Simulator sharding alone would leave these costs in place.
* **Correctness under console reads** — The 13 windows combining snapshots and live streams recorded eight PostgreSQL deadlocks. Three worker transactions failed during completion. The simulator applied [38](results/s1-1-view1.json), [48](results/s1-3-view1.json) and [3](results/s1-3-view10.json) refunds whose final status became `outcome_unknown`. The two single-viewer failures had valid input schedules. The effect audit detected no duplicates. Investigate snapshot row locks and completion lock order first. Recovery must preserve the already received result without reissuing the external refund.
* **Console freshness** — All six ten-stream controls without snapshot refreshes reconciled and showed no deadlocks. Their median p95 event age still exceeded 11 seconds on both fresh and populated databases. The API resolves the operator session for each event. No browser rendering time was measured.
* **Limits** — The [loopback calibration](results/s1-generator.json) passed three 8-second runs at 6,000/s with worst scheduler p99 of 2.01 ms. Co-locating every service and the sender on a busy machine makes dispatch harder. These short runs establish neither the sustained hardware limit nor a regression relative to Step 0.

A failed fresh ten-viewer window prevented its history run. An [extra pair](results/s1-4-view10.json) gave three populated ten-viewer windows while retaining all four fresh windows. A [preliminary failure](diagnostics/first-console.json) with 43 uncertain effects predates SQLSTATE capture. It is excluded from all totals. That early file counted every version 3 event in `commits.succeeded`. Use `final.completed` and `window.completed` there.

## Reproduce

From the repository root with Docker Desktop, Python 3.12 and uv, run one command at a time. The first command checks the archived data without running a workload. The last command builds many disposable stacks and can occupy the host for over half an hour. Use a new directory for the live matrix. No arbitrary network targets are supported.

```sh
uv run --locked --project gateway python -m scripts.stage_report docs/performance/step-1/results --csv sustained-review.csv

# Direct HTTP with one simulator process and four fixed key owners
uv run --locked --project gateway python -m scripts.target_probe --out sustained-direct.json

# Workers wait for all admission responses before the drain starts
uv run --locked --project gateway python -m scripts.stages --stage split --paired --out sustained-split.json

# Same socket count and total arrival rate divided among four sender processes
uv run --locked --project gateway python -m scripts.stages --stage full --drivers 4 --out sustained-full4.json

# Authenticated operators using the live feed and refreshed snapshots
uv run --locked --project gateway python -m scripts.stages --stage full --rate 1200 --connections 512 --viewers 10 --paired --out sustained-console.json

# Keep the event streams, omit snapshot refreshes
uv run --locked --project gateway python -m scripts.stages --stage full --rate 1200 --connections 512 --viewers 10 --stream-only --paired --out sustained-stream.json

# Rebuild the entire matrix
uv run --locked --project gateway python -m scripts.stage_report deliverables/new-stage-matrix --run --csv deliverables/new-stage-matrix.csv
```

The phase runner writes its evidence before returning status 2 for a failed reconciliation. It stops that stack, so an invalid first window cannot silently contaminate the next one. Independent stacks can continue. A successful command means that measurement and accounting completed. Inspect `budget`, `reconciled` and `generator_ok` in the CSV, the actual HTTP counts and the deadline separately. The split workload intentionally has zero completions before release, so its end-to-end budget is inapplicable. Historical rows must already have reconciled. The comparator retains capacity failures and flags invalid traffic schedules. It never replaces failed samples with new successful ones.

## What runs

Each of three rounds changes the order of the component measurements. The extra stream-only controls follow the main rounds. Every window lasts 12 seconds. The primary workloads begin with an empty database. A paired repeat uses the same database and destination after the previous run. A new client and new keys are used in each window. Because requests can be rejected, the actual amount of history varies. Read `previous` before making comparisons. The sender controls with four processes use fresh databases only.

| Case | Offered requests/s | Connections | What changes |
| --- | ---: | ---: | --- |
| `split` | 5,000 | 4,096 | No consumption until all client responses arrive. Then no new input until the queue and outbox drain. |
| `full` | 5,000 | 4,096 | The same request, execution and relay stages run together. |
| `control` | 5,000 | 4,096 | Full run without in-process timers. PostgreSQL counters and the external sampler remain on. |
| `full4`, `split4` | 5,000 | 4,096 | Four driver processes share one monotonic start, interleaved arrival slots and total connection budget. Histograms are merged before computing percentiles. |
| `view0`, `view1`, `view10` | 1,200 | 512 | Full service plus 0, 1 or 10 operators following the same environment. |
| `view10stream` | 1,200 | 512 | 10 authenticated SSE streams. No list reads. |

The stack has four API processes with a per-principal pending limit of 192 and a maximum batch of 64. Four workers can each claim 48 jobs. PostgreSQL shared buffers are 1,024 MiB. The rolling quota is 72 times the offered per-second rate. The access log is off. One unique signed request represents one refund for 1 to 100 USD. Signing happens on dispatch. The client never retries missed, late or rejected requests. The simulator is single-process in every application workload.

The direct probe uses 256 warm connections on the private network, bypassing ActionGate, and only the simulator's authenticated refund endpoint. The four-owner variant keeps the same ordered set of addresses and maps the UUID integer modulo four for one environment. The test combines the effect exports, verifies routing, amount, currency, count and response for each key, then checks a cached replay and a conflicting amount at each owner. This is a fixed-topology capacity test. The owners do not share durable state and cannot fail over safely. No random load balancing or service replacement occurs during a window.

## Interpreting the fields

* The clock synchronization, receipt spool, effect audit and commit timestamps follow [Step 0](../step-0/README.md). `commits` gives transaction times for admission, start and successful completion. The split barrier checks pending rows, worker readiness and absence of any claim. A commit before release invalidates the run. `from_release_per_s` includes worker startup and ends at the last relevant commit. `release_to_empty_s` includes relay drain and poll delay. `middle_80_per_s` is an approximate central rate, calculated using the 10th and 90th percentiles of commit times.
* `traffic_timers` and `drain_timers` aggregate fully contained half-second reporting intervals. Counts can differ slightly across boundaries. Timers record elapsed wall time, including scheduler delay. A batch or cycle observation covers many refunds. `before_identify` is per entry from request handling to batch pickup. It includes body reading and queue wait. `identify.checkout` includes the database pool's pre-ping. `tx_exit` includes the transaction context exit. Nested SQL, Redis and checkout measurements already contribute to their enclosing stage. Never add nested or concurrent times.
* `worker.call` and `worker.done_to_flush` are per item. `worker.cycle` covers acquiring a group, concurrent HTTP, writing one or more result batches and circuit bookkeeping. The CSV divides the summed claim and finish times by busy cycles. Idle polls are separate. A single slow job can affect siblings. The observed timings alone cannot assign all residual time to waiting on siblings.
* `traffic_waits` and `drain_waits` sample active PostgreSQL sessions about every 50 ms. `running` means no wait event was reported. It is not a CPU counter. Blocking observations can repeat the same wait. `deadlocks` is the change in PostgreSQL's database counter. `sql_errors` records only the role, time, section and SQLSTATE. Early runs without these additional fields have missing values, not measured zeros.
* Operators are created as expiring test sessions in the private database. The probe reads the actual SSE endpoint and coalesces changes with a 350 ms delay and a 15-second fallback. Snapshot refreshes are serialized for each operator. The stream and list measurements end after the last client response. Event age starts at event creation. Frames received by then are a partial feed, with possible repeats. Unseen frames cannot be classified as permanent loss. No browser rendering or external TLS time is included.
* `resources` and `drain_resources` use Docker samples. Costs divide observed cores by admission rate or successful completion rate as appropriate. These are short, shared-host experiments. Comparing the medians does not establish a hardware ceiling or certify a sustained 5,000/s deployment.
