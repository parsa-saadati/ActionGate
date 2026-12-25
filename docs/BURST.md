# What happens when 5,000 signed requests arrive together?

A support workflow can deliver thousands of cancellation events after reconnecting. The important questions are how many actions persist, how long the queue takes to drain, and whether retries create additional effects. This experiment runs the signed HTTP route and the real PostgreSQL, Redis and worker processes against an isolated refund simulator.

These burst recordings predate the worker and queue optimizations. See the [one-minute test](SUSTAINED.md) for controlled arrivals, overload responses and the cost of draining a growing queue.

## Recorded runs

| Run and raw samples | HTTP results | Completed operations | Response p95 | Drained |
| --- | --- | ---: | ---: | ---: |
| [Before grouped admission](burst-before.json) | 4,687 accepted, 313 unavailable | 4,687 | 35.54 s | 36.06 s |
| [5,000 unique keys](burst-5000.json) | 5,000 accepted | 5,000 | 9.33 s | 22.66 s |
| [1,000 repeated keys](burst-duplicates.json) | 4,000 accepted, 851 cached, 149 in flight | 4,000 | 10.10 s | 20.16 s |
| [100 requests per minute](burst-limit.json) | 100 accepted, 4,900 rate limited | 100 | 3.82 s | 4.00 s |

In the unique-key run the client wrote all requests in 87.19 ms. Response p50 was 3.96 s and p99 was 9.79 s. The last receipt arrived after 9.897 s. All 5,000 simulated refunds matched their request amounts and the simulator recorded 5,000 calls. The client observed no transport errors. The burst completed at an average of about 221 simulated operations per second over the drain interval. This test does **not** establish continuous throughput of 5,000 requests per second.

The baseline produced 313 HTTP 503 responses. Grouping pending submissions reduces repeated lookups and transactions under load. Each API process drains a bounded queue per signed agent in groups of up to 64, without waiting to fill a group. It verifies individual signatures and quotas, shares one policy snapshot under a database lock, inserts unique actions in key order and creates dispatch or approval records in the same transaction. Each caller gets a receipt only after commit. Retries must reuse the original key if a connection closes before the response.

## Reproduce

Run from the root with Docker Compose v2 and uv. Use a host that can open at least 5,000 concurrent sockets per container. The recorded Docker environment reported 16 logical CPUs and about 15.5 GiB RAM. Each command creates a fresh named project with generated test credentials, dynamic loopback ports and a dedicated load client inside the Docker network. It removes its own volumes at the end. External webhooks are disabled in this stack.

```sh
uv run --locked --project gateway python -m scripts.burst --out burst-unique.json
uv run --locked --project gateway python -m scripts.burst --duplicates 1000 --out burst-repeated.json
uv run --locked --project gateway python -m scripts.burst --rpm 100 --out burst-quota.json
```

Open the matching `.report.html` file locally. Replay the recorded samples or drag the timeline to inspect stored, queued and completed counts. **Open result JSON** loads any of the linked reports offline. The script exits with a failure if the expected receipts, terminal states, amounts, attempt totals, completed dispatch totals, simulator counts or final health check disagree.

Change `--requests`, `--duplicates`, `--rpm`, `--processes`, `--replicas` and `--lanes` to test a different configuration. The recorded runs used four API processes and four worker containers with six concurrent jobs each. The quota was 5,000 per minute except in the quota experiment. The default installation retains its original 100 RPM limit. Each push runs a smaller cross-process check. Manual CI runs also execute the full burst and save both reports as artifacts.

## Measurement boundaries

The generator preconnects one HTTP/1.1 socket per request, prepares signed JSON, then sends every request without waiting for any response. Timers start at the first write. The write window measures the client, not packet arrival at the server. Connection setup, public internet latency, reverse proxies, TLS and external provider throttling are outside this test. Each unique refund is a whole dollar amount between 1 and 100 so it can proceed automatically under the initial policy. A separate [fault experiment](../BENCHMARK.md) covers approvals, denials, rate limiting and temporary failures.

PostgreSQL is sampled approximately every 250 ms. Drain time ends when all client responses have settled and a sample shows no queued or executing actions. Final reconciliation reads stored rows by key and checks the simulator counters independently. The 503 baseline did not pass reconciliation. Each run represents one observation on a shared machine.
