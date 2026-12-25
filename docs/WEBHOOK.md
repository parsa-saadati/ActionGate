# Deliver an event to your service

A team can send an order event to a fulfillment service through the same admission and review system as the refund sandbox. The receiver is configured by the host operator. Only its dedicated agent may submit to the exact HTTPS URL. Browser sandbox sessions and both demo agents remain restricted to the simulator.

## Set up the receiver

Start with [the deployment checklist](DEPLOYMENT.md). Configure these values in the private environment used by Compose before running `docker compose up --build --wait`.

| Variable | Purpose |
| --- | --- |
| `AG_WEBHOOK_URL` | One HTTPS endpoint you control, for example `https://receiver.example/events`. Use a lowercase DNS name and a literal path on port 443. Queries, embedded credentials and redirects are unsupported. |
| `AG_WEBHOOK_KEY` | Dedicated random signing key held by the agent and gateway. |
| `AG_WEBHOOK_TOKEN` | Independent bearer token held by the worker and receiver. Never give it to the agent. |

Use at least 32 random ASCII characters for each credential. Rotate the example Compose credentials as well. Leave the URL empty to disable delivery. The receiver must validate the bearer token, deduplicate the `Idempotency-Key` on each POST and respond 2xx when it accepts delivery. A 429 must mean no work was accepted. A 2xx confirms HTTP acceptance only. Application completion is the receiver's responsibility.

Initialization provisions an agent and a versioned approval policy for this URL. A URL change creates a different agent and policy. Existing queued work cannot be redirected by changing the setting. The default rule requires review for 60 minutes. An operator can add a higher priority exact-URL POST rule through `POST /v1/policies`, then use `POST /v1/policies/dry-run` with the proposed action to inspect the decision. Smaller priority numbers run first. With no matching rule the webhook is denied.

## Send and review

Give the client process only `AG_URL`, `AG_WEBHOOK_URL` and `AG_WEBHOOK_KEY`. From the project root submit the [sample event](../examples/shipment.json) with a stable business key.

```sh
uv run --project examples --locked examples/send_event.py --file examples/shipment.json --key shipment-8042
```

On the trusted host use PowerShell 7 to list pending reviews. Set the origin to the actual gateway origin. Select the matching receipt, review the destination and JSON, and approve only the intended action.

```powershell
$base = "http://127.0.0.1:18080"
$token = docker compose exec -T gateway python -m app.operator
$headers = @{ Origin = $base; Cookie = "ag_session=$token" }
$actionId = Read-Host "Action ID from the receipt"
$action = Invoke-RestMethod "$base/v1/actions/$actionId" -Headers $headers
$action.request | ConvertTo-Json -Depth 20
$pending = Invoke-RestMethod "$base/v1/approvals" -Headers $headers
$task = @($pending | Where-Object { $_.action_id -eq $actionId -and $_.status -eq "pending" })
if ($task.Count -eq 1 -and (Read-Host "Type APPROVE to deliver this event") -ceq "APPROVE") {
    Invoke-RestMethod "$base/v1/approvals/$($task[0].id)/approve" -Headers $headers -Method Post
}
```

Read the final delivery record with `uv run --project examples --locked examples/send_event.py --status ACTION_ID`. Reusing the same key returns the existing action. Keep sensitive data and credentials out of event bodies. Request JSON is visible to authorized operators and stored in PostgreSQL.

The worker validates DNS answers and connects to the selected public IP with the original certificate hostname. Private addresses and redirects are blocked. Only a fixed delivery receipt is saved from the response. Connection establishment failures and explicit 429s can retry within the configured budget. Ambiguous results, including dropped replies and 5xx responses, stop at `outcome_unknown` and require reconciliation. Each host has its own circuit available at `GET /v1/circuits`.

The [TLS integration test](../gateway/tests/test_webhook.py) uses a temporary certificate, local test receiver and test-only DNS selection. It verifies review, one delivery, host and authorization headers, duplicates and the stored result without an external account. The load test targets the simulator exclusively.
