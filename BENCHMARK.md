# ActionGate v1.0 · Local chaos benchmark

Measured 2026-12-25T20:39:21+00:00 on Docker Compose with PostgreSQL 16, Redis 7, one gateway, two workers and the local refund simulator. The test synchronizes 100 signed HTTP POSTs at one barrier. The simulator alternates 429 and confirmed 503 for the first attempts of 30 distinct upstream operations. Each 429 requests a one-second delay.

| Measurement | Observed |
| --- | ---: |
| Incoming requests | 100 |
| Unique actions | 81 |
| Same-key requests | 20 |
| Duplicate responses (409 / cached 200) | 19 / 0 |
| Accepted (202) | 71 |
| DELETE denied (403) | 10 |
| Waiting for human approval | 10 |
| First-attempt successes | 31 |
| Recovered after injected faults | 30 |
| Upstream replies (429 / 503) | 15 / 15 |
| Upstream calls / simulated refunds | 91 / 61 |
| Burst admission handler p50 / p95 | 284.15 / 341.24 ms |
| HTTP round trip p50 / p95 | 563.91 / 645.21 ms |
| Submission batch elapsed | 0.98 s |
| Batch through status verification | 2.97 s |

After the one-minute quota window cleared, a single client submitted 40 additional signed $80 refunds over a reused HTTP connection, pausing 250 ms between requests. Admission handler p50 / p95 was **11.35 / 19.58 ms**. These requests are excluded from the burst totals.

The handler timer includes database pool waits, signature verification, quota checks, policy evaluation and commit. The HTTP timer also includes client scheduling and loopback transport. Both stop before waiting for worker results. The 31 direct successes include the single winner from 20 requests sharing a key. The 10 pending requests are deliberately left for review. These measurements describe this run only.
