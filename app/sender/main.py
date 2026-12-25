import httpx


WEBHOOK_URL = "http://127.0.0.1:8001/webhooks/payments"


def send_payment_webhook():

    payload = {
        "event": "payment.succeeded",
        "payment_id": "pay_456",
        "amount": 1500,
        "currency": "INR"
    }

    print("Sending payment webhook...")

    try:
        response = httpx.post(
            WEBHOOK_URL,
            json=payload,
            timeout=10.0
        )

        print(f"HTTP Status: {response.status_code}")
        print(f"Receiver response: {response.json()}")

    except httpx.RequestError as error:
        print(f"Request failed: {error}")


if __name__ == "__main__":
    send_payment_webhook()
