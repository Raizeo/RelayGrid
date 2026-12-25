# RelayGrid

**Reliable webhook delivery infrastructure for modern applications.**

RelayGrid is an open-source webhook delivery infrastructure project designed to help applications reliably send, process, and track webhook events.

It provides persistent event storage, asynchronous delivery, delivery status tracking, and a foundation for retry handling and distributed worker processing.

## Live Demo

**[Open RelayGrid Dashboard](https://relaygrid-frontend.vercel.app/)**

The frontend prototype is publicly accessible. It currently uses sample data and simulated interactions. Backend integration for dashboard features is in progress.

![RelayGrid Dashboard](frontend/public/relaygrid-dashboard.png)




## Why RelayGrid?

Webhook delivery is not always reliable. Receiving endpoints can become unavailable, networks can fail, and requests can time out.

RelayGrid aims to address these challenges through:

- Durable event persistence.
- Asynchronous webhook delivery.
- Delivery status tracking.
- Retry scheduling.
- Concurrent event processing.
- Event inspection and replay capabilities (planned).

## Architecture

```text
        Application
             |
             v
       FastAPI Ingestion
             |
             v
          PostgreSQL
        (Persistent Events)
             |
             v
      Background Worker
             |
             v
      HTTP Webhook Target
             |
       +-----+-----+
       |           |
    Success      Failure
       |           |
    Delivered    Retry
```

## Tech Stack

| Component | Technology |
|---|---|
| Backend API | FastAPI |
| Language | Python |
| Database | PostgreSQL |
| ORM | SQLAlchemy |
| HTTP Client | HTTPX |
| Containerization | Docker |
| Frontend | Next.js, React, TypeScript |
| Styling | Tailwind CSS, Custom CSS |
| Charts | Recharts |
| Deployment | Vercel |

## Current Features

- Event ingestion through REST API.
- PostgreSQL-backed event persistence.
- JSONB payload storage.
- Background webhook delivery.
- Delivery attempt tracking.
- Basic exponential retry scheduling.
- Concurrent event claiming using PostgreSQL row locks.

## API

### Submit an event

`POST /v1/events`

Example request:

```json
{
  "event_type": "payment.succeeded",
  "payload": {
    "payment_id": "pay_123",
    "amount": 500,
    "currency": "INR"
  }
}
```

### Health check

`GET /health`

Returns API and database connectivity status.

## Getting Started

### Prerequisites

- Python 3.12+
- Docker and Docker Compose
- Git

### Clone the repository

```bash
git clone https://github.com/Raizeo/RelayGrid.git
cd RelayGrid
```

### Configure environment

```bash
cp .env.example .env
```

Update the database credentials in `.env`.

### Install dependencies

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### Start PostgreSQL

```bash
docker compose up -d postgres
```

### Start the API

```bash
uvicorn app.receiver.main:app --reload --port 8001
```

### Start the worker

In another terminal:

```bash
source .venv/bin/activate
python -m app.worker.main
```

## Roadmap

- [ ] Worker crash recovery and processing leases.
- [ ] Comprehensive retry and dead-letter handling.
- [ ] Idempotency and duplicate event prevention.
- [ ] Multi-tenant isolation and API authentication.
- [ ] Configurable webhook destinations.
- [ ] Delivery history and event replay.
- [ ] Automated test suite.
- [ ] GitHub Actions CI.
- [x] Next.js monitoring dashboard prototype.
- [ ] Integrate dashboard with backend APIs.
- [ ] Metrics and distributed tracing.

## Delivery Semantics

RelayGrid is being designed around **at-least-once delivery**.

Webhook consumers should implement idempotent processing because retries can result in duplicate requests.

Exactly-once HTTP delivery is not guaranteed.

## Contributing

Contributions, bug reports, and suggestions are welcome. See `CONTRIBUTING.md` for contribution guidelines.

## License

MIT License — see `LICENSE` for details.

---

## Project Resources

| Resource | Description |
|---|---|
| [Roadmap](ROADMAP.md) | Development milestones and planned features |
| [Contributing](CONTRIBUTING.md) | Guidelines for contributing |
| [Security](SECURITY.md) | Vulnerability reporting policy |
| [Code of Conduct](CODE_OF_CONDUCT.md) | Community standards |
| [Changelog](CHANGELOG.md) | Project development history |
| [Support](SUPPORT.md) | Getting help with RelayGrid |
| [License](LICENSE) | MIT License |

## Community

Contributions, bug reports, feature suggestions, and discussions are welcome.

Please read [CONTRIBUTING.md](CONTRIBUTING.md) before submitting a pull request.
