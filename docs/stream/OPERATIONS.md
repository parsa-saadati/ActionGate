# Operating the stream profile

The optional Compose override serves an independent signed refund agent. It keeps the default application, operator login, policies, review queue, shared Redis quota and console. The example receiver is a local service that persists simulated effects on disk. It has no bank connection. Webhooks, visitors, existing agents and reviewed work use the existing workflow. The measured rate applies only to the dedicated agent's directly permitted refunds.

## Start a private copy

Use Docker Compose v2 with Linux containers, Python 3.12 and uv. Run these commands in a fresh checkout. The first command builds the stack. The second sends a signed simulated refund, polls the result, then retries the same key to confirm that the saved response is returned.

```sh
uv run --project gateway --locked python -m scripts.stream_local start
uv run --project gateway --locked python -m scripts.stream_local example
uv run --project gateway --locked python -m scripts.stream_local status
```

Open [the local console](http://127.0.0.1:18081). A visitor sees a separate sandbox. Use an operator session for the stream agent. The private configuration in `.env.stream` contains both credentials and the Compose project name. Restrict the file to the operator. Keep a protected backup. Its contents must stay out of logs, Git and support bundles. The launcher never rewrites it. Docker assigns random loopback ports to the database, Redis, classic gateway and original simulator. The relay is the public entry point of this local stack.

For a local operator session, run `uv run --project gateway --locked python -m scripts.stream_local operator-cookie` only on the trusted host. The command prints a private two-hour operator credential. Set it as the `ag_session` cookie for the local console with path `/` using browser storage tools, then reload the page. Use an isolated browser profile. Cookies on the same host may be shared across ports. Do not paste the credential into a URL or issue tracker. Delete the cookie when finished.

For a different port or an intentionally higher initial quota, specify `--port 19081 --rpm 360000` on the **first** start. The default is 100 requests per minute. An increased initial quota also applies to other seeded agents and the shared environment. A seed value does not replace an existing quota. Review every principal and size the quota before accepting external traffic. Benchmark deployments have their own random credentials, volumes and ports and never target this installation.

```sh
uv run --project gateway --locked python -m scripts.stream_local stop
```

Stop keeps both the PostgreSQL volume and the receiver log. Use the same start command to resume. Do not remove the configuration, run `down -v` or replace the receiver journal while retaining live receipts.

## Connect an agent

Use the [Python example](../../examples/python_sdk_client.py) or the existing signed API. Read the signing secret from a secret store. The launcher uses the following settings.

| Property | Value |
| --- | --- |
| Origin | `AG_ORIGIN` in `.env.stream` |
| Agent ID | `10000000-0000-4000-8000-000000000013` |
| Agent signing key | `AG_STREAM_SECRET` |
| Method and logical target | `POST` to `http://chaos-upstream:8000/api/refunds` |
| Body | Positive integer amount and a three-letter uppercase currency |
| Receipt | `POST /v1/execute` with a unique operation key |
| Status | Signed `GET /v1/actions/{action_id}` |

For the dedicated principal the relay maps the fixed logical refund target to `stream-receiver`. The caller cannot provide a destination address for the relay. The original simulator serves the other agents. The receiver only listens on the internal Compose network. Treat that network and its containers as one trusted deployment boundary.

The relay forwards management requests through the same origin. For manual Compose deployment use both [the base file](../../docker-compose.yml) and [the override](../../compose.stream.yml) with the same project name and environment file on each command. A manual deployment needs independent random `AG_STREAM_SECRET`, `AG_STREAM_TOKEN` and `STREAM_RECEIVER_TOKEN` credentials as well as the normal credentials in the [deployment guide](../DEPLOYMENT.md). Keep the direct gateway private. The internal commit and result endpoints use a separate service token and are blocked at the relay. The local topology does not terminate TLS.

## Migration and rollback

Use the previous tag and the new profile side by side on different ports and independent volumes for a trial. Before upgrading any existing instance, stop admission, allow pending work to settle, back up PostgreSQL and the receiver journal together, and record the environment file and application revision. The initializer runs revision `0006` before the new gateway starts. It adds the reservation, outcome, lease and outbox tables. Enable the profile at the same time on the initializer, gateway and all workers. Use the matching relay and receiver.

Stop admission and check both queues before switching away. In PostgreSQL run

```sql
SELECT count(*) AS outstanding_batches FROM stream_leases;
SELECT count(*) AS pending_publications FROM stream_outbox;
SELECT status, count(*) FROM stream_results GROUP BY status;
```

On startup the receiver verifies the journal and rebuilds its key map. A truncated or damaged record stops startup. Restore a verified matching backup and reconcile new work before resuming. A lost admission reply must be retried with the **same key**. A missing outcome after 45 seconds becomes `outcome_unknown` when the maintenance worker sweeps the lease. The stream worker never posts that claim again. Compare the upstream key and amount with the receiver log before taking any manual action. Never issue a new key just to clear an unknown result.

For a directly admitted stream action, pause traffic and let all pending work settle. Replace `ACTION_UUID` with its receipt ID and run

```sh
uv run --project gateway --locked python -m scripts.stream_local inspect ACTION_UUID
```

This operator command reads the database and streams a snapshot of the receiver journal using GET. A full scan can be expensive on large journals. It reports the recorded status and whether the key, amount and currency match. It aborts if the journal count changes during inspection. Only a successful action with a matching effect returns exit code zero. An unknown outcome stays unknown even when the journal has a match. A missing record at inspection time does not authorize another refund. The command never sends a refund, mutates a result or resolves a dispute.

The previous release cannot read these new tables. Downgrade is guarded when any stream reservations exist. Restore the matched older backup in a separate project and keep the newer ledger available for reconciliation. A restored pre-upgrade database cannot recognize post-upgrade keys. Do not point those clients at it until the records are reconciled.

## Capacity boundaries

The receiver runs as a single writer with an exclusive file lock. Its key map and durable log grow with distinct operations. The database retains the audit trail and idempotency keys. Monitor disk, memory, oldest lease age and publication backlog. Plan archival and reconciliation before long-running deployments. The service does not automatically delete operation keys. The measured window does not establish indefinite storage capacity, high availability, live-provider latency or throughput with operator traffic.
