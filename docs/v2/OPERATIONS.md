# Running the archived v2 preview

For the newer stream profile and migration `0006`, see the [stream operations guide](../stream/OPERATIONS.md) and [capacity measurements](../stream/README.md). The commands on this page refer to earlier tags.

Use `release/v2.0` or the `v2.0.0-beta.1` tag. Start with the [beta measurements](beta/README.md) and the [deployment guide](../DEPLOYMENT.md). The service keeps the `/v1` signing and receipt contract. The original source is available at [v1.0.0](https://github.com/parsa-saadati/ActionGate/tree/v1.0.0).

## Reproduce the archived alpha load tests

> These commands describe the archived `v2.0.0-alpha.1` runner. Check out that tag to reproduce the original pre-signed runs. The [Step 0 measurement guide](../performance/step-0/README.md) covers streaming signatures, commit-based cutoffs and per-effect verification on the performance branch.

Run one command at a time from the repository root with Docker Compose and uv. Each run builds the checked-out code and creates its own database, Redis, simulator, gateway, workers and load generator. The runner uses randomized credentials and ephemeral ports, removes its Compose project on exit and writes the JSON before returning a failed capacity check.

```sh
uv run --locked --project gateway python -m scripts.sustained --seconds 180 --rate 1400 --connections 1024 --pending 512 --lanes 48 --processes 3 --replicas 4 --drain 75 --buffers-mb 1024 --out sustained-1400-long.json
uv run --locked --project gateway python -m scripts.sustained --seconds 180 --rate 1800 --connections 1024 --pending 512 --lanes 48 --processes 3 --replicas 4 --drain 75 --out sustained-1800-long.json
uv run --locked --project gateway python -m scripts.sustained --seconds 60 --rate 1900 --connections 1024 --pending 512 --lanes 48 --processes 3 --replicas 4 --drain 75 --out sustained-1900.json
uv run --locked --project gateway python -m scripts.sustained --seconds 60 --rate 1600 --connections 512 --pending 512 --lanes 48 --processes 2 --replicas 4 --drain 75 --out sustained-1600.json
uv run --locked --project gateway python -m scripts.sustained --seconds 60 --rate 5000 --connections 4096 --pending 128 --lanes 24 --processes 2 --replicas 6 --drain 120 --out sustained-5000.json
uv run --locked --project gateway python -m scripts.sustained --seconds 60 --rate 5000 --connections 4096 --pending 192 --lanes 48 --processes 3 --replicas 4 --drain 120 --out sustained-5000-tuned.json
uv run --locked --project gateway python -m scripts.sustained --seconds 60 --rate 5000 --connections 4096 --pending 192 --lanes 48 --processes 4 --replicas 4 --drain 120 --buffers-mb 1024 --out sustained-5000-relay.json
uv run --locked --project gateway python -m scripts.burst --requests 5000 --duplicates 1000 --out burst-duplicates.json
```

The fixed-rate generator schedules individual signed HTTP requests independently of responses. It uses pre-signed packets, warm connections and an internal simulator. Test amounts cycle from 1 to 100 USD. Every key is unique in the sustained run. The separate burst deliberately repeats keys. These measurements exclude TLS, public routing, remote providers, approval waits and fault injection.

* `missed` counts scheduled arrivals with no free socket. `written_late` counts writes after the traffic deadline. Neither is an HTTP status.
* `http` counts actual responses. A 202 means the database committed the action. `receipt_ms` covers accepted requests only. A 503 is a failure at the tested rate even if a future retry would succeed.
* `window` is the nearest one-second sample. Client counters may advance during the database query. `final` includes the drain. Keep these observations separate.
* `reconciled` checks the accepted subset. The current runner checks receipt IDs, amounts, attempt outcomes, dispatch versions, audit statuses, simulator counts and the empty outbox. Counts are checked after traffic. `database` contains approximate cumulative PostgreSQL counters and `resources` contains sampled Docker CPU and memory. One CPU unit represents 100% in Docker stats.
* The command succeeds only with `within_budget`. Every scheduled request must be accepted and reconciled, with zero late writes, at least 99% completed near the deadline, scheduler p99 at most 100 ms and receipt p95 below 200 ms. Committed backlog must stay below or equal to half a second of arrivals at the deadline. The increase from the midpoint to the last sample may be at most 0.2 seconds of arrivals. The peak sampled outbox must not exceed one second of expected event production (three times the offered rate). This is a queue-size bound, not a per-event latency measurement. Inspect all samples for transient stalls.

The first 180-second 1,400/s run exposed an event relay stall even though its action and receipt checks passed. Its saved JSON uses the older definition of `within_budget`. The current runner reports `peak_unpublished` and `outbox_within_budget` separately. The repeated 1,400/s run uses this stricter gate. The 1,900/s trial and the two- and three-process 5,000/s trials predate the final relay change. The four-process 5,000/s run uses the updated query and 1,024 MiB of database cache. The test scripts use the current code in the checkout. The baseline trace was recorded with the v1 application at commit `4458deb`, which added service profiling to the previous version.

The default PostgreSQL page cache is 128 MiB. Use `--buffers-mb` for a disposable run or `AG_DB_BUFFERS_MB` for the local Compose service. The 1,400/s run used 1,024 MiB. Rate and cache size both changed between the two 180-second trials, so they cannot isolate a cache effect. The observer counts actions and statuses every second and adds work as the database grows.

The generator caps runs at 180 seconds and 600,000 requests. A 30-minute test needs a streaming generator, fresh timestamps, more simulator retention capacity and an explicit storage budget.

## Running alongside v1

The benchmark is already isolated. For a persistent second stack, use a separate checkout with a private `.env`, unique keys and unused ports. For example, set `POSTGRES_PORT=55433`, `REDIS_PORT=56380`, `CHAOS_PORT=18001`, `GATEWAY_PORT=18081` and `AG_ORIGIN=http://127.0.0.1:18081`. Start it with `docker compose -p actiongate-v2 up --build --wait --scale worker=4`. Use the same project flag for subsequent commands. Keep the v1 volume separate.

For beta, use the [single-host override](../../compose.throughput.yml) and [upgrade the API and workers together](../DEPLOYMENT.md#optional-single-host-profile). The archived alpha two-process test profile used `AG_API_PROCESSES=2`, `AG_WORKER_CONCURRENCY=48` per replica, `AG_BATCH_SIZE=64`, `AG_PENDING_LIMIT=512` per principal per process, and `AG_ACCESS_LOG=false`. The benchmark seeds both quotas and the simulator key capacity for the scheduled volume. Default local quotas remain low. Seed changes do not raise quotas on existing accounts. Set quotas and retention deliberately for a real deployment.

In the alpha run with three processes and four workers, each admitting process held its own bounded queue. Reserve some CPU for the database, HTTP destination and event outbox. The 1,900/s run used three API processes and the same worker profile. The 5,000/s overload run used a smaller pending limit to bound admission latency. Increasing this limit alone can move rejected work into a growing queue.

## Migration and rollback

The init container runs Alembic. Revision 0004 switches audit and outbox triggers to statement-level writes. The row guard still validates each transition. Revision 0005 indexes the immutable timeline cursor, replaces the status index and reserves page space for updates. This can increase space usage and slow filters for rare statuses. Existing pages are not rewritten immediately. Test against a copy of representative data and budget a maintenance window for index creation and table locks.

During initial growth, one worker at a time requests planner statistics after the action table reaches 1 MiB and grows to four times the last measured size. This stops once the planner estimates at least 5,000 actions. The worker uses a short lock timeout and skips this optional step on database errors. Keep normal database maintenance enabled.\n\nFor an in-place upgrade, take a verified backup and stop writers before migration. To roll back, stop the v2 API and workers, use the v2 image against the correct database to run `alembic downgrade 0003`, check the migration revision, then restart the v1 image. The test suite checks round trips in disposable schemas. Changing Git branches alone does not roll back a database.
