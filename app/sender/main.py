import os

import httpx


INGEST_URL = os.getenv("RELAYGRID_INGEST_URL", "http://127.0.0.1:8001/v1/events")
API_KEY = os.getenv("RELAYGRID_API_KEY")


def send_payment_webhook() -> None:
    event = {
        "event_type": "payment.succeeded",
        "payload": {
            "payment_id": "pay_456",
            "amount": 1500,
            "currency": "INR",
        },
    }
    headers = {"Idempotency-Key": "example-payment-pay_456"}
    if API_KEY:
        headers["X-API-Key"] = API_KEY

    try:
        response = httpx.post(INGEST_URL, json=event, headers=headers, timeout=10.0)
        response.raise_for_status()
    except httpx.HTTPError as error:
        print(f"Event submission failed: {error}")
        return

    result = response.json()
    print(f"Event accepted: {result['id']} ({result['status']})")


if __name__ == "__main__":
    send_payment_webhook()
