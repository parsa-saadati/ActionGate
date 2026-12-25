# Running the v2 preview

Use the `v2` branch or `v2.0.0-alpha.1` tag. The service keeps the `/v1` signing and receipt contract. The original source is available at [v1.0.0](https://github.com/parsa-saadati/ActionGate/tree/v1.0.0).

## Reproduce the load tests

Run one command at a time from the repository root with Docker Compose and uv. Each run builds the checked-out code and creates its own database, Redis, simulator, gateway, workers and load generator. The runner uses randomized credentials and ephemeral ports, removes its Compose project on exit and writes the JSON before returning a failed capacity check.

```sh
uv run --locked --project gateway python -m scripts.sustained --seconds 60 --rate 1600 --connections 512 --pending 512 --lanes 48 --processes 2 --replicas 4 --drain 75 --out sustained-1600.json
uv run --locked --project gateway python -m scripts.sustained --seconds 60 --rate 5000 --connections 4096 --pending 128 --lanes 24 --processes 2 --replicas 6 --drain 120 --out sustained-5000.json
uv run --locked --project gateway python -m scripts.burst --requests 5000 --duplicates 1000 --out burst-duplicates.json
```

The fixed-rate generator schedules individual signed HTTP requests independently of responses. It uses pre-signed packets, warm connections and an internal simulator. Test amounts cycle from 1 to 100 USD. Every key is unique in the sustained run. The separate burst deliberately repeats keys. These measurements exclude TLS, public routing, remote providers, approval waits and fault injection.

* `missed` counts scheduled arrivals with no free socket. `written_late` counts writes after the traffic deadline. Neither is an HTTP status.
* `http` counts actual responses. A 202 means the database committed the action. `receipt_ms` covers accepted requests only. A 503 is a failure at the tested rate even if a future retry would succeed.
* `window` is the nearest one-second sample. Client counters may advance during the database query. `final` includes the drain. Keep these observations separate.
* `reconciled` checks the accepted subset. The current runner checks receipt IDs, amounts, attempt outcomes, dispatch versions, audit statuses, simulator counts and the empty outbox. Counts are checked after traffic. `database` contains approximate cumulative PostgreSQL counters and `resources` contains sampled Docker CPU and memory. One CPU unit represents 100% in Docker stats.
* The command succeeds only with `within_budget`. Every scheduled request must be accepted and reconciled, with zero late writes, at least 99% completed near the deadline, scheduler p99 at most 100 ms and receipt p95 below 200 ms. Committed backlog must stay below or equal to half a second of arrivals at the deadline. The increase from the midpoint to the last sample may be at most 0.2 seconds of arrivals. Inspect all samples for transient stalls.

The generator caps runs at 180 seconds and 600,000 requests. A 30-minute test needs a streaming generator, fresh timestamps, more simulator retention capacity and an explicit storage budget.

## Running alongside v1

The benchmark is already isolated. For a persistent second stack, use a separate checkout with a private `.env`, unique keys and unused ports. For example, set `POSTGRES_PORT=55433`, `REDIS_PORT=56380`, `CHAOS_PORT=18001`, `GATEWAY_PORT=18081` and `AG_ORIGIN=http://127.0.0.1:18081`. Start it with `docker compose -p actiongate-v2 up --build --wait --scale worker=4`. Use the same project flag for subsequent commands. Keep the v1 volume separate.

The two-process test profile uses `AG_API_PROCESSES=2`, `AG_WORKER_CONCURRENCY=48` per replica, `AG_BATCH_SIZE=64`, `AG_PENDING_LIMIT=512` per principal per process, and `AG_ACCESS_LOG=false`. The benchmark seeds both quotas and the simulator key capacity for the scheduled volume. Default local quotas remain low. Seed changes do not raise quotas on existing accounts. Set quotas and retention deliberately for a real deployment.

## Migration and rollback

The init container runs Alembic. Revision 0004 switches audit and outbox triggers to statement-level writes. The row guard still validates each transition. Revision 0005 indexes the immutable timeline cursor, replaces the status index and reserves page space for updates. This can increase space usage and slow filters for rare statuses. Existing pages are not rewritten immediately. Test against a copy of representative data and budget a maintenance window for index creation and table locks.

For an in-place upgrade, take a verified backup and stop writers before migration. To roll back, stop the v2 API and workers, use the v2 image against the correct database to run `alembic downgrade 0003`, check the migration revision, then restart the v1 image. The test suite checks round trips in disposable schemas. Changing Git branches alone does not roll back a database.
