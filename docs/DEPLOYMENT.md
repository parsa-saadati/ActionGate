# Hosting ActionGate

The Compose stack serves the compiled console, REST API and event stream from one origin. It includes a controlled refund simulator. The worker accepts only that destination. Connecting a payment provider requires a provider-specific adapter, destination checks and a tested recovery contract.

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

## Network and session boundary

- All published ports bind to loopback. Keep the database, Redis and simulator private. For a remote installation terminate TLS at a trusted reverse proxy and forward only the gateway port. Protect the installation with access controls appropriate to the operator group.
- Forward the original browser origin. Disable buffering and caching on `/v1/actions/stream` and allow long-lived HTTP responses. The gateway ignores forwarded client addresses. Visitors behind a shared proxy share its session creation budget of five starts per minute.
- Browser sessions use an HttpOnly, Secure, SameSite=Lax cookie. Local testing uses Chromium on the loopback address. Remote browsers need HTTPS. Default visitor lifetime is two hours with 100 requests per minute per sandbox. Resetting the demo revokes that visitor session.
- The two signed clients use a separate persistent environment. Operator credentials are issued in a trusted host shell, never through visitor login. The [operator example](../gateway/phase3.md) shows how to use a short-lived cookie for approvals. Keep the cookie out of URLs, logs and repository files.
- Keep `AG_HOSTED_RETENTION_SECONDS=0` unless the destination can guarantee cached-only recovery. An unverified outcome requires reconciliation. Never create a new key to retry it.

## Maintenance

Back up the PostgreSQL named volume or take a database dump before upgrading. Keep the matching environment settings separately. Test restores on an isolated instance. Redis and simulator state are ephemeral. A simulator restart can remove cached responses, so verify pending operations before restarting. Avoid sending real customer information to this stack.

Use `docker compose logs --tail=80 gateway worker gateway-init` to diagnose startup. Stop with `docker compose down` to retain PostgreSQL data. For upgrades review the migrations, rebuild, check the initialization job and health endpoint, then verify an action end to end.

## Typography

Vazir ships through the frontend package dependencies. The optional Morabba Pro font is excluded from Git. If your license covers the intended deployment, place the variable webfont at `console/public/fonts/MorabbaVF.woff2` before building. The console falls back to Vazir when the file is absent. Any included webfont will be accessible to site visitors.
