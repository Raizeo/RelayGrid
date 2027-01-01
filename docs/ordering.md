# Destination delivery ordering

`POST /v1/events` accepts an optional `ordering_key`: 1–255 ASCII letters,
digits, `.`, `_`, `:`, or `-`. Keys are case-sensitive; surrounding whitespace
is trimmed by request validation. Omit it or use null for ordinary parallel
scheduling. Keys are inspectable metadata and must not contain secrets.

## Routing

Register destinations with authenticated `POST /v1/destinations`, supplying
`name`, a public HTTPS `url`, and optional `enabled`. List with GET and replace
configuration with `PUT /v1/destinations/{id}`. Disabled destinations reject new
work; already accepted deliveries drain to their snapshotted URL. Registration
checks resolved addresses and outbound transport rechecks and pins DNS at
connection time. Redirects are not followed.

Supply `destination_ids` on event creation to atomically create one work row
per destination. IDs must be unique, enabled, and exist; at most 100 destinations
are accepted per event. There is no additional implicit delivery to DELIVERY_URL.
An event with explicit routes has status `routed`; delivery status is available
from its independent delivery records. This is shared API-key authorization,
not tenant isolation. This issue adds explicit routing, not subscriptions or a
destination-management dashboard.

Existing installations and requests without destination_ids continue using
DELIVERY_URL and the existing event/attempt API. This legacy queue is its own
ordering scope. No data is silently rerouted during migration.

## Acceptance and claims

Each explicit `(destination_id, ordering_key)` has a persistent counter row.
Acceptance atomically increments that row and stores its returned position on
the delivery. The row lock is held through event commit; failed acceptance
rolls back the increment and all deliveries. Fan-out locks groups in destination
ID order to avoid deadlocks. Concurrent requests are ordered by this database
serialization, not by client clocks, HTTP response arrival, UUIDs, or timestamps.
Unrelated groups do not share an acceptance lock. Counter rows survive retention.

Claims use FOR UPDATE SKIP LOCKED and exclude rows with an earlier unresolved
predecessor in the same destination/key. A processing predecessor, a retry not
yet due, and a permanently failed predecessor all block. Unkeyed rows have no
predecessor constraint. Fresh claims and reclaims increment a lease generation;
the worker checks attempt identity, status, number, and generation before HTTP
and again under row locks before recording completion. Stale checks are counted
with bounded `stage=pre_send|record` labels. Locks are acquired work row first,
then attempt row.

The legacy queue retains its timestamp/UUID tie-breaker, with acceptance
serialized by key and strictly increasing timestamps. It cannot block an
explicit destination delivery with the same key, or vice versa.

This is database delivery scheduling order and at-least-once HTTP delivery.
It is not global FIFO or exactly once. An HTTP request already sent before lease
loss can still arrive late: downstream idempotency remains necessary. No claim
or fencing token can retract bytes already accepted by a remote endpoint.

## Permanently failed heads

Failure blocks the group indefinitely. Inspect payload-free metadata at
`GET /v1/events/{event_id}/deliveries`, `GET /v1/deliveries/{delivery_id}`, and
`GET /v1/deliveries/{delivery_id}/attempts`.

An operator explicitly acknowledges skipping a failed head with authenticated
`POST /v1/deliveries/{delivery_id}/ordering/release`. Only an unresolved failed
head may be released. The mutation and append-only audit record commit together;
the failure and attempts remain visible. A later head cannot be released first.
Legacy events use `/v1/events/{event_id}/ordering/release`.

Replay appends new work at the group's tail. It never implicitly releases the
original failure or inserts a predecessor before already accepted work. Unreleased
failed heads are never automatically removed. Explicit destination work is
retained; legacy retention only deletes legacy events. Future retention must
preserve unresolved heads and counter rows.

## Deployment and verification

Run `python -m app.db.migrate` before starting updated services. Migrations 0008
and 0009 are additive. Existing events have no explicit routes and generation 0.
Index construction and ALTER TABLE may lock tables; deploy migrations during an
appropriate maintenance window. Do not run old workers against newly accepted
explicit routes: they do not understand the routed status or delivery tables.

Run `python -m pytest` with TEST_DATABASE_URL pointed to PostgreSQL. Tests use
isolated schemas and cover fan-out, forced retries, failed heads, fencing,
concurrent accepts/claims, and equal timestamps. `python scripts/benchmark_ordering.py`
compares an unkeyed queue, many keys, and one hot key using an isolated schema.
It measures database claims plus immediate successful recording, without network
latency. A 200-event, four-worker run on local PostgreSQL measured 57.6 claims/s
with no ordering key, 58.2 claims/s across four ordered groups, and 13.7 claims/s
for one hot group. That run showed 1.01x throughput for many groups and 0.238x
for one group. Results are environment-specific and do not measure upstream HTTP
service throughput.

Integration with #70 should retain the predecessor predicate when changing
candidate ranking. #109's lease fencing checks are included at both pre-send and
completion. Full #13 subscription and dashboard work remains separate from the
explicit destination-routing foundation required here.
