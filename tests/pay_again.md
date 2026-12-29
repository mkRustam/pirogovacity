# Pay an already paid order again

Goal: after a successful online payment, a repeat checkout with the same key and a repeat webhook do not create a second payment or a second iiko order.

Base URL: `http://127.0.0.1:8000`

The API has no separate "pay again" method.

Precondition: `pickup_online.md` has reached `guest_status="Оплачен"`. Saved values: `access_token`, `order_id`, `order_key`, `confirmation_url`, `yookassa_payment_id`. In `pickup_online.md` the create response field is `id`; that value is `order_id`.

YooKassa stand-in is required, same as in `pickup_online.md`. Keep `GET /payments/{yookassa_payment_id}` at `status=succeeded`.

```mermaid
sequenceDiagram
    participant Guest
    participant API as Guest API
    participant Yoo as YooKassa stand-in

    Note over Guest,API: pickup_online.md already reached guest_status=Оплачен
    Guest->>API: POST /me/orders same Idempotency-Key order_key
    API-->>Guest: 200 id=order_id, same confirmation_url
    Note over API,Yoo: stand-in does not receive a second POST /payments
    Guest->>API: POST /yookassa/webhook object.id=yookassa_payment_id
    API->>Yoo: GET /payments/{yookassa_payment_id}
    Yoo-->>API: status=succeeded
    API-->>Guest: 200
    Note over Guest: check iiko/server log: still one deliveries/create for this order
    Guest->>API: GET /me/orders/{order_id}
    API-->>Guest: 200 id=order_id, submit_state=accepted
```

## Step 1

`POST /me/orders` with the same `Idempotency-Key: {order_key}` and the same body as the paid order.

Headers: `Authorization: Bearer {access_token}`, `Idempotency-Key: {order_key}`

```json
{
  "payment": "online",
  "fulfillment": "pickup",
  "items": [
    {
      "service_id": "104138",
      "product_id": "cb7c6eba-092d-414b-b5c7-305715d61b8a",
      "quantity": 1
    }
  ],
  "time": "asap"
}
```

Expected: `200`, `id={order_id}`, same `confirmation_url`. The YooKassa stand-in does not get a second `POST /payments`. iiko `deliveries/create` is not called on this step.

## Step 2

`POST /yookassa/webhook`

```json
{ "object": { "id": "{yookassa_payment_id}" } }
```

Expected: `200`. The server reads `GET /payments/{yookassa_payment_id}` from the stand-in. If `correlation_id` is already stored, iiko create is not called again.

## Step 3

Check the iiko or server call log for this order.

Expected: there is still only one `POST /api/1/deliveries/create` for `{order_id}`. `GET /me/orders/{order_id}` does not return `correlation_id`, so the guest response cannot prove that a second create was skipped. If the call log is not available, record that this step was not checked.

## Step 4

`GET /me/orders/{order_id}`

Headers: `Authorization: Bearer {access_token}`

Expected: `200`, `id={order_id}`, `submit_state=accepted`. `guest_status` is not `null`. While the kitchen status is still `Unconfirmed`, `WaitCooking`, or `ReadyForCooking`, `guest_status="Оплачен"`. The order does not return to `submit_state=pending` with `guest_status=null`.
