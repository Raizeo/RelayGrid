from fastapi import FastAPI, Request

app = FastAPI(title="RelayGrid Receiver")


@app.post("/webhooks/payments")
async def receive_payment(request: Request):

    payload = await request.json()

    print("Webhook received!")
    print(f"Event: {payload.get('event')}")
    print(f"Payment ID: {payload.get('payment_id')}")
    print(f"Amount: {payload.get('amount')}")

    return {
        "status": "received",
        "message": "Payment webhook processed successfully"
    }
