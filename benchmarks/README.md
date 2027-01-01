# Benchmarks

Repeatable measurements of event ingestion and worker delivery, to compare a change with its base on the same machine. They run the real API and worker against PostgreSQL, and make no requests outside this machine.

They need only the packages in `requirements.txt`.

## Run them

Start PostgreSQL 16, for example the one in Compose, and point the benchmarks at it:

```bash
docker compose up -d postgres
python -m pip install -r requirements.txt
export BENCHMARK_DATABASE_URL=postgresql://relaygrid:YOUR_PASSWORD@127.0.0.1:5433/relaygrid

python -m benchmarks ingest    # about 2 minutes
python -m benchmarks deliver   # about 5 minutes
```

The user must be allowed to create a schema. `DATABASE_URL` and `.env` are ignored on purpose, and a database on another machine is refused without `--allow-remote-database`. Stop the Compose API and worker first (`docker compose stop api worker`), because they use the same CPU and the same PostgreSQL server.

Each run prints a Markdown table and writes it, with the full JSON, to `benchmarks/results/`. Git ignores that directory. The JSON follows [`result.schema.json`](result.schema.json).

### Compare two versions

```bash
git switch feat/durable-delivery && python -m benchmarks deliver --output /tmp/before
git switch my-branch             && python -m benchmarks deliver --output /tmp/after
python -m benchmarks summary /tmp/after/delivery-*.json --baseline /tmp/before/delivery-*.json
```

Use the same options both times. The summary says so if they differ. Repeat each run a few times: a difference that is smaller than the spread between two runs of the same commit means nothing.

## Ingestion

`ingest` starts the API and sends `POST /v1/events` with payloads of 1 KiB, 16 KiB, and 256 KiB, each in two modes:

| Mode | Load | Use it for |
| --- | --- | --- |
| `closed-loop` | `--connections` clients. Each sends its next event after the last answer. | The highest sustained rate |
| `open-loop` | `--rate` events per second, whether or not the API keeps up. | Latency |

**Closed-loop latency hides stalls.** While the API hangs, the clients send nothing, so the events that would have waited are missing from the percentiles. This is known as coordinated omission. In the open loop, latency counts from the time an event was *due*, so every event that a stall delayed shows it.

`dispatch_lag_ms` in the JSON is how late the load generator itself was. If it is close to the latency, the generator was the bottleneck and the result says little about the API.

To measure an API that is already running, such as the one in Compose:

```bash
python -m benchmarks ingest --api-url http://127.0.0.1:8001
```

Set `RELAYGRID_API_KEY` in the shell if the API needs it. `BENCHMARK_DATABASE_URL` must be the database of that API. From the outside, the pool and the memory of a process are only partly visible: the result has the peak number of connections to the database, and the memory if `/metrics` reports it, as it does on Linux. Stop the worker first, or it will deliver the synthetic events.

## Delivery

`deliver` stores 100,000 finished events (`--history-rows`) and then runs the worker at each `--concurrency` with two loads:

| Load | Events | Latency counts from |
| --- | --- | --- |
| `backlog` | All are due before the worker starts. Shows throughput. | The first claim, so it is mostly the place in the queue |
| `paced` | Arrive at `--rate` per second, independent of the worker (open loop). Shows latency. | The time the event was due |

Keep `--rate` below the throughput of the backlog, or the paced load turns into a backlog too.

Latency ends when the worker records the delivery, and includes all retries. Both ends use the clock of PostgreSQL.

### Failures

The mock receiver answers after `--latency-ms` (20 by default). It can fail a share of the requests:

```bash
python -m benchmarks deliver --error-ratio 0.2 --timeout-ratio 0.05
```

That is 20% `503` and 5% without an answer. `--rate-limit-ratio` adds `429` with `Retry-After`. The choice is seeded (`--seed`) and depends on the order of arrival, so it repeats exactly only at concurrency 1.

With failures, compare the events per second of the *first 90%*. At the end of a backlog the worker only waits for the last retries, and that wait is mostly random backoff.

To use the receiver with a worker of your own, run `python -m benchmarks receiver --help`.

### Settings of the worker

The runner uses a delivery timeout of 2 seconds and a retry backoff of 0.5 to 5 seconds, which are shorter than the defaults, so that a run with failures ends in reasonable time. The batch size equals the concurrency. Change these and others with `--set`, which works for `ingest` too:

```bash
python -m benchmarks deliver --set WORKER_POLL_INTERVAL=0.5 --set DB_POOL_SIZE=20
```

Settings in the shell and in `.env` are ignored, so that they cannot change a result unnoticed. Names that may hold a secret or an address are rejected, because `--set` is written to the JSON.

## What is measured

| Field | Meaning |
| --- | --- |
| `latency_ms`, `events_per_second` | See above. Percentiles are interpolated between samples. |
| `claim_query_ms` | The `SELECT … FOR UPDATE SKIP LOCKED` of the worker, as the worker sees it. Separate for claims that found events and for empty polls. |
| `db_pool` | Most connections in use at once, the time to get one, and how often that timed out |
| `rss_bytes` | Resident memory before the load and at its peak. macOS reports only the peak. |
| `receiver` | What the receiver saw. `duplicate_successes` counts events that it accepted more than once. |
| `environment` | CPU, RAM, operating system, Python, PostgreSQL version and settings, and Git commit |

The API and the worker are started through `benchmarks/probe.py`, which runs their normal code and adds timers to the SQLAlchemy engine.

When you post results, include the JSON or the whole table, and say what the JSON cannot know: whether the machine was a laptop on battery, a virtual machine, or a CI runner, and whether PostgreSQL ran in a container. Results from different machines cannot be compared.

## Cleaning up

Every run creates a schema named `relaygrid_bench_…`, applies the migrations there, and drops it at the end, also after an error or Ctrl+C. Other rows in the database are never read or changed. With `--api-url` the events go where the API stores them, and are deleted afterwards by their own event type.

A run that was killed cannot clean up. This lists what is left, and removes it with `--yes`:

```bash
python -m benchmarks cleanup
```

## In GitHub Actions

The **Benchmark** workflow can be started by hand and uploads the results. It never runs on its own and blocks nothing. Shared runners are noisy, so use it to check that the benchmarks work, or compare runs only roughly.
