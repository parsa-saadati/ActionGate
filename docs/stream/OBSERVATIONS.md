# PostgreSQL samples from the smooth split-delivery run

[Raw client recording](results/stream-final.json) · [PostgreSQL samples](postgres.csv) · [All tests](README.md)

These samples supplement the second 30-minute test. The first 76 seconds were not sampled. A separate psql process ran the read-only query below at five-second intervals with `\watch 5`. The first immediate repeat and rows beyond the client deadline were excluded. The first column was converted from UTC to seconds since the start of the traffic window. Sampling and statistics updates are asynchronous. These counters do not determine admission or deadline compliance.

```sql
SELECT to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"'),
 (SELECT coalesce(sum(cardinality(ids)),0) FROM stream_leases),
 (SELECT coalesce(sum(cardinality(ids)*CASE WHEN states IS NULL THEN 2 ELSE 1 END),0) FROM stream_outbox),
 (SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend' AND state='active' AND pid<>pg_backend_pid()),
 (SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend' AND state='active' AND wait_event IN ('WALSync','WALWrite','WALInitSync','WALInitWrite')),
 (SELECT n_tup_ins FROM pg_stat_user_tables WHERE relname='stream_actions'),
 (SELECT n_tup_ins FROM pg_stat_user_tables WHERE relname='stream_results'),
 wal_bytes::bigint,wal_write,wal_sync,round(wal_write_time::numeric,2),round(wal_sync_time::numeric,2),
 (SELECT checkpoints_timed+checkpoints_req FROM pg_stat_bgwriter)
 FROM pg_stat_wal;
```

* `leased` and `unpublished` count outstanding claims and events. One admission creates two events per action and completion creates one.
* `active_clients` counts active database clients other than the observer. `wal_waiters` counts those observed waiting on write-ahead log I/O or synchronization. At 1,111.342 seconds all 14 active clients were in this group. Some WAL waits were visible in 155 of the 345 snapshots. A count of snapshots is not a time-weighted measure of stall duration.
* The insert columns are cumulative statistics reported by separate backends. A result counter may momentarily exceed the corresponding reservation counter because each backend flushes its statistics on its own schedule. The authoritative timeline uses individual transaction commit timestamps.
* The WAL and checkpoint counters start at database initialization. Timing is cumulative across operations, in milliseconds. WAL generated during traffic is measured separately by log sequence number in the client recording. It differs from disk allocation or retained WAL size.

This experiment found a substantial delay between typical and tail receipt times. Even with all requests accepted, 11 writes occurred after the strict cutoff. The report preserves these as late.
