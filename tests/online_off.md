# Online pay is off

Goal: while online checkout is closed, `POST /me/orders` with `payment=online` is rejected, and the same pickup with `payment=on_receipt` still creates an order.

Base URL: `http://127.0.0.1:8000`

Online checkout is open only when `YOOKASSA_SHOP_ID`, `YOOKASSA_SECRET_KEY`, `YOOKASSA_RETURN_URL`, and `IIKO_ONLINE_PAYMENT_TYPE_ID` are all non-empty. If any one of those four is empty, online checkout is closed. Pay on receipt does not use that check.

On 2026-12-27 the stand had empty `YOOKASSA_SHOP_ID`, `YOOKASSA_SECRET_KEY`, `YOOKASSA_RETURN_URL`, and `IIKO_ONLINE_PAYMENT_TYPE_ID`. Do not change env for this scenario. If any of the four values is non-empty, stop: this scenario does not apply.

On the current stand `SMSRU_API_ID` is empty, so the login code is `0000`.

`{PHONE}` is a phone the API accepts: `+7` and ten digits, or `8` / ten national digits, with optional spaces, brackets, or hyphens. After `POST /auth/call`, save the normalized `phone` from the response and use that saved value later.

Item: `service_id=104138`, `product_id=cb7c6eba-092d-414b-b5c7-305715d61b8a`.

Step 3 is rejected before the place, menu, and stop-list checks. Step 5 needs the place open and this item on sale and not stopped.

Each `Idempotency-Key` must be a UUID. Use a new UUID for `order_key_online` and a different new UUID for `order_key_cash`. Do not reuse `order_key_online` in Step 4.

```mermaid
sequenceDiagram
    participant Tester
    participant API as Guest API
    Tester->>API: POST /auth/call {phone: PHONE}
    API-->>Tester: 200 {phone}
    Note over Tester: save phone
    Tester->>API: POST /auth/code {phone, code: 0000}
    API-->>Tester: 200 {access_token, token_type: bearer}
    Note over Tester: save access_token
    Note over Tester: save new UUID as order_key_online
    Tester->>API: POST /me/orders payment=online Idempotency-Key=order_key_online
    API-->>Tester: 422 {detail: online payment is not available}
    Tester->>API: GET /me/orders/{order_key_online}
    API-->>Tester: 404 {detail: order not found}
    Note over Tester: save new UUID as order_key_cash
    Tester->>API: POST /me/orders payment=on_receipt Idempotency-Key=order_key_cash
    API-->>Tester: 200 {id: order_key_cash}
```

## Step 1

`POST /auth/call`

```json
{"phone": "{PHONE}"}
```

Expected: `200`, body `{"phone": "<normalized phone>"}`. Save the response `phone`.

## Step 2

`POST /auth/code`

```json
{"phone": "{phone}", "code": "0000"}
```

Expected: `200`, body contains `access_token` and `token_type` = `bearer`. Save `access_token`. Next calls use `Authorization: Bearer {access_token}`.

## Step 3

Create a UUID and save it as `order_key_online`.

`POST /me/orders`

Headers: `Authorization: Bearer {access_token}`, `Idempotency-Key: {order_key_online}`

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

Expected: `422`, body `{"detail": "online payment is not available"}`. Do not continue if this call returns `200`.

## Step 4

`GET /me/orders/{order_key_online}`

Headers: `Authorization: Bearer {access_token}`

Use `{order_key_online}` from Step 3.

Expected: `404`, body `{"detail": "order not found"}`. The `422` in Step 3 does not save an order.

## Step 5

Create a new UUID and save it as `order_key_cash`. Use the same items as Step 3, with `payment` = `on_receipt`.

`POST /me/orders`

Headers: `Authorization: Bearer {access_token}`, `Idempotency-Key: {order_key_cash}`

```json
{
  "payment": "on_receipt",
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

Expected: `200`, body `{"id": "{order_key_cash}"}`. Fields `confirmation_url` and `payment_expires_at` are absent. Pay on receipt does not depend on YooKassa or on `IIKO_ONLINE_PAYMENT_TYPE_ID`.
