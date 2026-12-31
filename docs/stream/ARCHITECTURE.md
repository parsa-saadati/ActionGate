# Refund admission and delivery

[Original plan in Persian](PLAN.fa.md) · [Local operation](OPERATIONS.md) · [Previous baseline](../v2/beta/README.md)

## Transaction boundaries

A signed client still sends one HTTP request per action. The relay recognizes a dedicated principal and envelopes the original timestamp, signature, operation key and UTF-8 body. It rejects repeated header fields and oversized bodies before batching. The Python service checks the internal credential, locks the current agent and environment, validates every HMAC over the original bytes, checks the logical destination, charges both Redis windows and evaluates the active policy revisions. An inactive credential fails closed. The local receiver never has access to the agent signing key.

```mermaid
sequenceDiagram
    participant A as Signed agent
    participant G as Go relay
    participant P as Python control service
    participant D as PostgreSQL
    participant R as Local refund receiver
    A->>G: POST /v1/execute
    G->>P: Signed originals, bounded group
    P->>P: Identity, quota, circuit, policy
    P->>D: Reserve keys and record dispatch rights
    D-->>P: Synchronous commit
    P-->>G: Decisions and private claim group
    G-->>A: Per-request receipt or error
    G->>R: One POST per granted refund
    R->>R: Check key, append effect and sync
    R-->>G: Confirmed amount or error
    G->>P: Group token, IDs, amounts and response codes
    P->>D: Consume lease, append outcomes, enqueue events
    D-->>P: Synchronous commit
    A->>G: Signed status lookup
    G->>P: Verify owner and fetch result
    P-->>A: Stored action and attempt
```

The reservation index is unique on agent and operation key. Conflicts are looked up in a second statement to see the concurrent winner. A different payload returns 409. Equal in-flight keys return 409, equal successful keys return the original result. The normal workflow retains review, denial and deferred circuit handling. It shares the key reservation for this principal. Existing agents keep the original storage path. The grouped commit API and the ordinary API cannot both issue a new claim for this principal.

For directly allowed refunds, one committed reservation represents the queued decision and the exclusive right to execute. Those two logical events have the same timestamp. The result is a second append in a different transaction. There is no separately committed queued interval for these actions. The three visible events are reconstructed from the claim and outcome records. A lease records the exact ordered array of action IDs. An attempt is not confirmed from its HTTP status alone. The locally refunded amount must also equal the signed request.

## Backpressure and durability

The first version held an admission slot until the slowest HTTP call in the group finished. In the second version 20 admission slots hand committed groups to a bounded delivery queue with 16 consumers. HTTP work and grouped result transactions proceed independently of the next admission. A received grant is the only instruction that can trigger a provider call. The in-memory queue is an execution aid. A process crash between the grant and dispatch can leave a committed claim with no effect. Recovery conservatively marks it unknown because a crash after dispatch can look identical. This design trades automatic recovery of unstarted claims for protection against repeating an unverified effect.

| Control | Profile value | Effect |
| --- | ---: | --- |
| `AG_STREAM_WAIT_MS` | 22 | Collect up to 128 independent signed requests |
| `AG_STREAM_PENDING` | 24,576 | Waiting HTTP requests, also limited by a 96 MiB body budget |
| `AG_STREAM_GROUPS` | 192 | Committed groups waiting for a delivery consumer |
| `AG_STREAM_HTTP_SLOTS` | 512 | Maximum simultaneous receiver calls across consumers |
| PostgreSQL buffers | 3 GiB | Cache frequently accessed pages |
| WAL compression | LZ4 | Compress full page images with synchronous commit and fsync enabled |
| WAL initialization | `wal_init_zero=off` | Skip the initial zero-fill of new WAL segments in this profile. Monitor free space during writes. |
| Receiver group delay | 10 ms | Share a file sync across up to 512 independent records |

Under sustained overload, a full waiting queue still yields a retryable 503 before admission. Quota exhaustion yields 429. Neither of these early rejections creates a receipt. A 503 can also follow an unconfirmed response from the control service. In that case or after a client disconnect a committed action may already exist. Check with the same key.

The delivery worker uses a fixed internal endpoint, prevents transparent POST replay, and refuses to start a delayed call after its local age limit. It may retry an unconfirmed **result transaction** with the same token and outcomes. Lease removal, outcome writes and event publication records use one SQL statement. An expired lease is consumed by a maintenance sweep. Whichever transaction commits first prevents the other from replacing the result. Unverified responses stay unknown. Recovery of a classic approved action uses the original policy, with cached-only queries when the destination permits them.

## Observation

The stream tables implement a separate write path and join the ordinary actions at read time. A consistent snapshot merges indexed pages under the current environment. A cursor from either source determines the next page. Pending reviews and unresolved classic failures remain available outside the current page.

The stream outbox contains an ordered group of IDs for each transition. Publication under a PostgreSQL advisory lock preserves per-action version order. Each packet retains the standard SSE shape and supports the existing compact refresh mode. A Redis error rolls back removal. Clients should tolerate duplicate notifications and fetch a fresh snapshot after reconnecting.

## Scope

This profile covers one trusted self-hosted refund principal, one fixed local HTTP receiver and a separate control service. Other principals, arbitrary webhooks, live payment processors, high availability and a large number of simultaneous console readers have different costs and failure modes. The loopback load test excludes TLS, external provider latency and human review. The deployment does not automatically forward arbitrary customer-supplied URLs.
