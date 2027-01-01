# ADR 0001: Use PostgreSQL `FOR UPDATE SKIP LOCKED` for Event Queueing

- **Status:** Accepted
- **Date:** 2026-12-29

## Context

RelayGrid must durably persist accepted webhook events and allow multiple worker processes to claim and process due events concurrently without double-claiming active work or introducing extra infrastructure dependencies before they are justified.

## Decision

Store events and delivery attempts in PostgreSQL and coordinate worker claims using transactional `SELECT ... FOR UPDATE SKIP LOCKED` queries. Expired leases are claimed first; the rest of a batch is shared between the event types with due events, each ordered by `created_at, id`.

## Alternatives Considered

- **Redis / Celery / RQ:** Adds another stateful broker, dual-write consistency hazards between PostgreSQL and Redis (unless paired with a separate outbox publisher), and higher operational complexity for early deployments.
- **In-memory asyncio queue:** Loses accepted events on API restart and cannot coordinate multiple workers.

## Consequences

- **Positive:** Atomic persistence and queueing in one ACID transaction; zero dual-write failure modes; straightforward local setup and horizontal worker scaling.
- **Positive:** Simple operator debugging using standard SQL against `events` and `delivery_attempts`.
- **Trade-off:** Polling introduces small idle latency (`WORKER_POLL_INTERVAL`) and steady read load when idle.
- **Trade-off:** Very high throughput or large historical event tables require partial queue indexes (#35), continuous slot-refill scheduling (#33), and bounded retention (#28) before considering a dedicated broker.
