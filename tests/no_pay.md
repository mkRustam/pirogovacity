# Online order, guest did not pay

Goal: simulate no payment. After 15 minutes the server cancels the unpaid online order.

Base URL: `http://127.0.0.1:8000`

On the current stand YooKassa is not connected: `YOOKASSA_SHOP_ID`, `YOOKASSA_SECRET_KEY`, `YOOKASSA_RETURN_URL`, and `IIKO_ONLINE_PAYMENT_TYPE_ID` are empty. This test needs a YooKassa stand-in: set those four values non-empty, and replace answers from `POST/GET https://api.yookassa.ru/v3/payments...`.

The stand-in `POST /payments` must succeed and return a payment `id` and `confirmation.confirmation_url`. For the whole unpaid window, including the timeout pass, `GET /payments/{id}` returns `status=pending`. Do not pay and do not send a YooKassa webhook.

The guest API returns `id`, `confirmation_url`, and `payment_expires_at`. It does not return `yookassa_payment_id`. Take the payment id from the stand-in create call.

On the current stand `SMSRU_API_ID` is empty, so the login code is `0000`.

`{PHONE}` is a phone that `POST /auth/call` accepts.

Item: `service_id=104138`, `product_id=cb7c6eba-092d-414b-b5c7-305715d61b8a`.

```mermaid
sequenceDiagram
    participant Guest
    participant API as Guest API
    participant Yoo as YooKassa stand-in

    Guest->>API: POST /auth/call {phone}
    API-->>Guest: 200 phone
    Guest->>API: POST /auth/code {phone, code 0000}
    API-->>Guest: 200 access_token
    Guest->>API: POST /me/orders Idempotency-Key order_key
    API->>Yoo: POST /payments
    Yoo-->>API: id, confirmation_url
    API-->>Guest: 200 id=order_id, payment_expires_at
    Guest->>API: GET /me/orders/{order_id}
    API-->>Guest: 200 submit_state=pending, guest_status=null
    Guest->>API: GET /me/orders
    API-->>Guest: 200 unpaid order_id absent
    Note over Guest,API: Wait until payment_expires_at, then the background pass
    API->>Yoo: GET /payments/{yookassa_payment_id}
    Yoo-->>API: status=pending
    Guest->>API: GET /me/orders/{order_id}
    API-->>Guest: poll until submit_state=cancelled
    Guest->>API: GET /me/orders/{order_id}
    API-->>Guest: 200 submit_state=cancelled, guest_status=Отменён
    Guest->>API: GET /me/orders
    API-->>Guest: 200 order_id status=Отменён
    Note over Yoo: recorded calls include GET /payments/{yookassa_payment_id}
    Note over Yoo: recorded calls do not include POST /refunds
```

## Step 1

`POST /auth/call`

```json
{"phone": "{PHONE}"}
```

Expected: `200`. Save the response `phone`.

## Step 2

`POST /auth/code`

```json
{"phone": "{phone}", "code": "0000"}
```

Expected: `200`. Save `access_token`. Next calls use `Authorization: Bearer {access_token}`.

## Step 3

Create a UUID and save it as `order_key`.

`POST /me/orders`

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

Expected: `200`. Save response `id` as `order_id`. `order_id` equals `order_key`. Save `payment_expires_at` and `confirmation_url`. Save `yookassa_payment_id` from the stand-in `POST /payments` response `id`. iiko `deliveries/create` is not called on this step.

## Step 4

`GET /me/orders/{order_id}`

Headers: `Authorization: Bearer {access_token}`

Expected: `200`, `id={order_id}`, `submit_state=pending`, `guest_status=null`.

## Step 5

`GET /me/orders`

Headers: `Authorization: Bearer {access_token}`

Expected: `200`. The unpaid online order is not in `orders`. There is no row with `id={order_id}`.

## Step 6

Do not pay. Keep the stand-in `GET /payments/{yookassa_payment_id}` at `status=pending`.

Wait until `payment_expires_at`. The payment window is 15 minutes from create. After that instant the background pass reads YooKassa. The loop in the running server runs that pass and then sleeps 30 seconds, so the cancel can appear up to 30 seconds after `payment_expires_at`, plus the time of the pass itself.

Poll `GET /me/orders/{order_id}` with `Authorization: Bearer {access_token}` until `submit_state=cancelled`.

## Step 7

`GET /me/orders/{order_id}`

Headers: `Authorization: Bearer {access_token}`

Expected: `200`, `id={order_id}`, `submit_state=cancelled`, `guest_status="Отменён"`. The order is not created in iiko.

## Step 8

`GET /me/orders`

Headers: `Authorization: Bearer {access_token}`

Expected: `200`. `orders` contains a row with `id={order_id}` and `status="Отменён"`. A cancelled online order with no `correlation_id` is added from the local database.

If `GET /payments` is down at timer time, the order stays `pending`. That is the behavior in `timeout.py`.

## Step 9

On the YooKassa stand-in, read the calls recorded for this payment.

Expected: the stand-in received `GET /payments/{yookassa_payment_id}` (the client path is `/v3/payments/{yookassa_payment_id}`). The stand-in did not receive `POST /refunds` for this payment. An unpaid `pending` cancel does not refund.
