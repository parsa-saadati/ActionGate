# Hosting ActionGate

For the optional high-throughput refund profile, use the [stream launcher and upgrade instructions](stream/OPERATIONS.md). It runs a separate local receiver with a persistent journal. The commands below describe the classic installation. The current initializer applies revision `0006` even when the extra agent is disabled. Do not roll an installation with stream reservations back to a version that cannot see those keys.

The Compose stack serves the compiled console, REST API and event stream from one origin. Visitor sessions and demo agents use a controlled refund simulator. A dedicated signed agent can also deliver reviewed JSON events to one operator-configured [HTTPS webhook](WEBHOOK.md). Connecting a payment provider requires a provider-specific adapter, destination checks and a tested recovery contract.

## Install

1. Extract the archive or clone the repository. Use Docker Compose v2 with Linux containers. The build downloads base images and locked dependencies.
2. For a private installation, copy [the example configuration](../.env.example) to `.env` before first boot. Restrict its file permissions. Set independent random values for `POSTGRES_PASSWORD`, `CHAOS_TOKEN`, `ACTIONGATE_DEMO_KEY_1` and `ACTIONGATE_DEMO_KEY_2`. The shipped values are local fixtures. Changing the password in the environment does not rotate an existing PostgreSQL role.
3. Set `AG_ORIGIN` to the exact browser origin, without a trailing slash. The default is `http://127.0.0.1:18080`. Set `SANDBOX_ENABLED=false` to disable visitors on an operator-only instance.
4. From the project root run

```sh
docker compose config --quiet
docker compose up --build --wait --wait-timeout 180
docker compose ps -a
curl --fail http://127.0.0.1:18080/health
```

The initialization job migrates PostgreSQL and seeds missing agents and rules. Its expected exit code is zero. The health endpoint checks database and Redis connectivity. Verify worker processing separately with the successful refund scenario or the signed [client check](../examples/README.md). To add a worker run `docker compose up -d --scale worker=2`.

## Capacity settings

| Compose setting | Default | Scope |
| --- | ---: | --- |
| `AG_API_PROCESSES` | 1 | Uvicorn processes in the gateway container |
| `AG_BATCH_SIZE` | 64 | Maximum signed submissions per agent per transaction, from 1 to 128 |
| `AG_BATCH_WAIT_MS` | 0 | Optional coalescing delay from the oldest queued request, from 0 to 15 ms. Full and overdue groups skip the wait. |
| `AG_WORKER_CONCURRENCY` | 1 | Concurrent HTTP jobs per worker and the maximum claimed at once, from 1 to 128 |
| `AG_WORKER_PIPELINE` | 0 | Set to 1 to allow one group of finished calls to be saved while the worker refills available HTTP slots. Applies above concurrency 1. |
| `AG_PENDING_LIMIT` | 8192 | Maximum waiting requests per agent per API process, from 1 to 8192, excluding the active batch. Saturation returns 503 and a one-second retry hint before creating a receipt. |
| `AG_ACCESS_LOG` | true | Uvicorn access logs on the gateway and simulator. Disabling them leaves database audit records enabled. |
| `CHAOS_MAX_KEYS` | 10000 | Maximum retained keys per simulator environment. Raising it costs memory. |
| `AG_INITIAL_RPM` | 100 | Requests per minute when seeding persistent agents and their environment. Existing quotas survive a restart. |
| `SANDBOX_RPM` | 100 | Limit for each new visitor sandbox |

Run `docker compose up --wait --scale worker=4` to run four worker containers. Allow PostgreSQL connections for each API process, worker, monitoring client and migration job. Check database waits and upstream quotas before increasing concurrency. Use the [isolated burst test](BURST.md) to compare settings without touching the application volume. If a submission times out, preserve the signed payload and business key, then refresh the signature timestamp before submitting again.

The [sustained load test](SUSTAINED.md) uses a smaller waiting limit to return overload responses promptly. A bounded admission queue still allows the durable PostgreSQL dispatch queue to grow. Monitor the age of the oldest ready job and the number of unreported events alongside HTTP latency. Tune the agent and environment budgets to match worker and receiver capacity. On overload, wait at least the indicated interval and apply jitter and a retry budget. Preserve the same operation key.

Migration `0003` indexes pending dispatches and backfills timestamps for unpublished events. On a populated instance, plan for table locks and index construction. Allow running workers to finish before upgrading the gateway and workers together. The previous database schema cannot serve the updated event publisher.

## Optional single-host profile

Use [the throughput override](../compose.throughput.yml) together with the base file. It selects two API processes, two workers, 64 HTTP slots per worker, 12 ms of admission batching, a 384-entry waiting limit and 1 GiB of PostgreSQL buffers. The profile disables HTTP access logs. Database audit records remain enabled.

```sh
docker compose -f docker-compose.yml -f compose.throughput.yml config --quiet
docker compose -f docker-compose.yml -f compose.throughput.yml up --build --wait --wait-timeout 180
docker compose -f docker-compose.yml -f compose.throughput.yml ps -a
```

This file deliberately leaves the configured quotas and simulator key capacity unchanged. A fresh installation defaults to 100 requests per minute and 10,000 retained simulator keys. Choose operator-approved quotas for your receiver. Use the disposable [capacity tests](v2/beta/README.md) for load testing. They assign independent quotas and keys without touching a live environment. To return to the default settings, stop the profile with the same two files and `down`, then start the base file. Preserve the PostgreSQL volume.

The archived beta.1 tag used schema revision `0005`. Upgrade API processes and workers together after draining work. A publisher can now pack multiple events for one environment into one internal Redis message. Earlier API processes only decode individual events. The public SSE stream continues to send individual events by default. The console requests `?mode=latest` to refresh from a snapshot on each group. On reconnect, refresh the snapshot even if the previous event ID is known. Stop the beta before restarting the alpha against a compatible database. Use a separate project and a matching backup for v1.

## Network and session boundary

- All published ports bind to loopback. Keep the database, Redis and simulator private. For a remote installation terminate TLS at a trusted reverse proxy and forward only the gateway port. Protect the installation with access controls appropriate to the operator group.
- Forward the original browser origin. Disable buffering and caching on `/v1/actions/stream` and allow long-lived HTTP responses. The gateway ignores forwarded client addresses. Visitors behind a shared proxy share its session creation budget of five starts per minute.
- Browser sessions use an HttpOnly, Secure, SameSite=Lax cookie. Local testing uses Chromium on the loopback address. Remote browsers need HTTPS. Default visitor lifetime is two hours with 100 requests per minute per sandbox. Resetting the demo revokes that visitor session.
- The signed clients share a persistent environment separate from visitor sessions. Operator credentials are issued in a trusted host shell, never through visitor login. The [operator example](../gateway/phase3.md) shows how to use a short-lived cookie for approvals. Keep the cookie out of URLs, logs and repository files.
- Keep `AG_HOSTED_RETENTION_SECONDS=0` unless the destination can guarantee cached-only recovery. An unverified outcome requires reconciliation. Never create a new key to retry it.

## Maintenance

Back up the PostgreSQL named volume or take a database dump before upgrading. Keep the matching environment settings separately. Test restores on an isolated instance. In the classic deployment Redis and the original simulator are ephemeral. A simulator restart can remove cached responses, so verify pending operations before restarting. Avoid sending real customer information to this stack.

Use `docker compose logs --tail=80 gateway worker gateway-init` to diagnose startup. Stop with `docker compose down` to retain PostgreSQL data. For upgrades review the migrations, rebuild, check the initialization job and health endpoint, then verify an action end to end.

## Typography

Vazir ships through the frontend package dependencies. The optional Morabba Pro font is excluded from Git. If your license covers the intended deployment, place the variable webfont at `console/public/fonts/MorabbaVF.woff2` before building. The console falls back to Vazir when the file is absent. Any included webfont will be accessible to site visitors.
