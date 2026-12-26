# Measuring signed refunds

[Results and interpretation in Persian](RESULTS.fa.md) · [Raw recordings](results/) · [Original preview results](../../v2/RESULTS.fa.md)

The application is based on [ed4f3b7](https://github.com/parsa-saadati/ActionGate/tree/ed4f3b7). The experiment changes the measurement tools and the private refund simulator. The gateway, workers, migrations and standard Compose configuration are unchanged.

## Findings

In 24 short windows at 1,200 requests/s, all 345,600 receipts matched exactly one local effect each. With 14,400 existing actions, switching from full counts to pending-work counts reduced median observer round-trip time per window from 125.86 to 15.70 ms. Median receipt p95 moved from 154.38 to 151.19 ms. The [summary](summary.json) reports medians and worst cases for each group.

In the [separate 5,000/s run](results/s0-overload.json), the client sent 300,000 requests over 60 seconds with zero missed or late writes. The gateway accepted 118,470 and returned 181,530 overload responses. There were 115,817 completed operations before cutoff, or 1,930.28/s. Receipt p95 reached 648.36 ms. After drain, every accepted refund matched a single effect. **The zero-rejection target remains unmet.**

## Reproduce the comparison

Run from the repository root with Docker Desktop and uv. Use a new directory for the live matrix. Each pair starts in a separate Compose project. Budget about 12 minutes for all 12 stacks on the reference machine. Keep other load tests off the host.

The separate one-minute overload check uses the preview relay settings shown below. This is a diagnostic run, so a failed capacity check is expected. The matrix and this command never target external services.

```sh
uv run --locked --project gateway python -m scripts.sustained --seconds 60 --rate 5000 --connections 4096 --pending 192 --lanes 48 --processes 4 --replicas 4 --drain 120 --buffers-mb 1024 --observer light --out sustained-overload.json
```

```sh
# Read and validate all 24 recorded windows without starting Docker.
uv run --locked --project gateway python -m scripts.measure_matrix docs/performance/step-0/results

# Calibrate the driver against a separate HTTP process in a network-disabled container.
uv run --locked --project gateway python -m scripts.probe --rates 6000 10000 15000 20000 --seconds 8 --connections 512 --repeats 3 --out sustained-probe.json

# Run the full comparison serially. Each summary pair is [median, worst].
uv run --locked --project gateway python -m scripts.measure_matrix deliverables/new-comparison --run

# Or record one pair on a fresh and then populated database.
uv run --locked --project gateway python -m scripts.sustained --rate 1200 --seconds 12 --connections 512 --pending 512 --processes 3 --replicas 4 --lanes 48 --buffers-mb 1024 --paired --drain 30 --observer light --out sustained-pair.json
```

Each window sends 14,400 independently signed POSTs with unique keys, amounts from 1 to 100 USD and a local HTTP destination. The second window starts after the first has drained and reconciled, with the original 14,400 actions, audit history, quota usage and simulator keys still present. This also warms caches. Compare observer modes within the same window type. Connect times, TLS, a remote provider and retry scenarios are outside this workload.

| Mode | During traffic | After traffic |
| --- | --- | --- |
| `full` | Count all actions by status and the outbox every second | Drain and reconcile |
| `light` (default) | Count open dispatches and the outbox every second | Same checks |
| `off` | No observer SQL | Same checks, no live outbox evidence |
| `plain` (matrix only) | Light observer with `--no-profile` | Same checks |

The matrix reverses the order on the second pass and changes it on the third. The profiler enables Docker resource sampling, statement statistics and PostgreSQL I/O timing. All four modes keep commit timestamps, fsync, full-page writes and synchronous commits enabled. The unprofiled mode still uses the driver and the same final audit. Its comparison estimates the combined profiler overhead only. The probe uses the same signing, scheduling, HTTP parsing and receipt storage. Its responder returns synthetic 202s without a database or workers.

## Reading the evidence

* **Arrival** — `scheduled` equals `sent + missed`. Sending uses persistent connections, without waiting for a previous response to schedule the next arrival. A write is timestamped at the client socket. Late writes are reported separately. An exhausted socket pool misses arrivals. There are no hidden retries. Signatures are created just before each write. The latency histogram stores upper bucket edges at 10 µs through 1 second, 1 ms through 60 seconds and 1 second above that.
* **Receipt** — `http` covers every returned status. `receipt_ms` measures HTTP 202 from the actual write. `scheduled_receipt_ms` includes the scheduler delay. The driver spools only the client key, receipt ID, amount and two relative times to a temporary file in a disposable volume. It streams those records into temporary PostgreSQL tables after the run.
* **Completion** — the client estimates its offset from PostgreSQL using the shortest of seven clock round trips. `clock_sync_ms` records the half round trip and the change in estimated offset at the end. `timeline` uses commit timestamps of immutable audit versions 1 and 3. Each bucket covers a half-open second. The last point excludes later commits. The transaction timestamp is a server-side observation, distinct from the instant at which the acknowledgement reaches the caller. `completion_ms` and `scheduled_completion_ms` include eventual successes during drain. `window` counts only activity before the deadline. `final` includes drain.
* **Consistency** — the benchmark-only simulator records actual effects independently of the replay cache. Its token-protected export streams the upstream key, amount, currency and effect count. A full outer join checks both directions. A separate join checks each client key, action ID, request amount and refund. Counts and uniqueness constraints check one completed dispatch, one successful attempt and the ordered audit versions for every action. History is excluded from new receipt counts but rechecked in the cumulative effect audit. No tokens, raw receipts or signing keys enter the public recordings.
* **Cost** — `samples` measures the observer query round trip, including scheduling and network time. `resources` divides sampled mean CPU cores by in-window completions per second and reports the peak sampled MiB per role. Short windows have few Docker samples. WAL position, PostgreSQL I/O, Redis EVAL and table deltas include the drain, up to the snapshot before the offline audit. PostgreSQL statistics can lag across windows. Table growth counts five application tables including indexes. WAL generated is separate from retained disk space. Query plans are taken after drain on the disposable database. They do not prove which plan ran during every sample.

A single `scripts.sustained` run exits 1 when the budget fails and saves the observations first. The `off` control always fails the outbox evidence requirement. The matrix checks comparability and returns a report even when a latency or queue budget fails. A missing pair or a failed reconciliation is an error. The short-run budget retains the preview thresholds in [Operations](../../v2/OPERATIONS.md) with the cutoff now based on commits. Passing it alone cannot establish sustained production throughput.

The runner limits a stack to 1,000,000 scheduled operations across both windows and 1,800 seconds per window. Simulator capacity is independent of the rolling quota, which has 20% headroom. The default 24-hour key lifetime is preserved. A 30-minute run at 5,000/s requires 9 million keys plus warm-up, a larger independently validated effect store and a storage preflight. This guard remains in place.
