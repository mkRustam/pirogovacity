# Order with no login, and pickup key repeat

Goal: checkout is closed without a token, and a repeated pickup key does not create a second order.

This scenario has two parts, in this order. Finish Part A and record `401` before any login. Part B uses a new key. Do not reuse `order_key_guest` in Part B. Do not skip Part A.

Base URL: `http://127.0.0.1:8000`

On the current stand `SMSRU_API_ID` is empty, so the login code is `0000`.

`{PHONE}` is a phone the API accepts: `+7` and ten digits, or `8` / ten national digits, with optional spaces, brackets, or hyphens. After `POST /auth/call`, save the normalized `phone` from the response and use that saved value later.

Item: `service_id=104138`, `product_id=cb7c6eba-092d-414b-b5c7-305715d61b8a`.

Part A does not need a logged-in guest. Part B Step 4 needs the place open and this item on sale and not stopped.

Each `Idempotency-Key` must be a UUID. `order_key_guest` and `order_key` are two different UUIDs.

```mermaid
sequenceDiagram
    participant Tester
    participant API as Guest API
    Note over Tester: Part A, no Authorization
    Note over Tester: save new UUID as order_key_guest
    Tester->>API: POST /me/orders no Authorization Idempotency-Key=order_key_guest
    API-->>Tester: 401 {detail: authorization bearer token is required}
    Note over Tester: Part B, login then pickup
    Tester->>API: POST /auth/call {phone: PHONE}
    API-->>Tester: 200 {phone}
    Note over Tester: save phone
    Tester->>API: POST /auth/code {phone, code: 0000}
    API-->>Tester: 200 {access_token, token_type: bearer}
    Note over Tester: save access_token
    Note over Tester: save new UUID as order_key
    Tester->>API: POST /me/orders payment=on_receipt comment=first comment Idempotency-Key=order_key
    API-->>Tester: 200 {id: order_key}
    Tester->>API: POST /me/orders same Idempotency-Key=order_key comment=second comment
    API-->>Tester: 200 {id: order_key}
```

## Part A — no token

### Step 1

Create a UUID and save it as `order_key_guest`.

`POST /me/orders` with no `Authorization` header. Do not send `Authorization: Bearer`.

Headers: `Idempotency-Key: {order_key_guest}`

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

Expected: `401`, body `{"detail": "authorization bearer token is required"}`. Header `WWW-Authenticate: Bearer` is present. Do not start Part B until this `401` is recorded. Do not treat any other status as a pass for this step.

## Part B — login, pickup, same key

### Step 2

`POST /auth/call`

```json
{"phone": "{PHONE}"}
```

Expected: `200`, body `{"phone": "<normalized phone>"}`. Save the response `phone`.

### Step 3

`POST /auth/code`

```json
{"phone": "{phone}", "code": "0000"}
```

Expected: `200`, body contains `access_token` and `token_type` = `bearer`. Save `access_token`. Next calls use `Authorization: Bearer {access_token}`.

### Step 4

Create a new UUID and save it as `order_key`. Do not reuse `order_key_guest`.

`POST /me/orders`

Headers: `Authorization: Bearer {access_token}`, `Idempotency-Key: {order_key}`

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
  "comment": "first comment",
  "time": "asap"
}
```

Expected: `200`, body `{"id": "{order_key}"}`. Fields `confirmation_url` and `payment_expires_at` are absent.

### Step 5

Repeat `POST /me/orders` with the same `Authorization` and the same `Idempotency-Key: {order_key}`. Keep the same items, `payment`, `fulfillment`, and `time`. Change only `comment` to `second comment`.

Headers: `Authorization: Bearer {access_token}`, `Idempotency-Key: {order_key}`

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
  "comment": "second comment",
  "time": "asap"
}
```

Expected: `200`, body `{"id": "{order_key}"}`. The `id` is the same as Step 4. The server returns the order saved in Step 4 and does not create a second order. `POST /me/orders` does not return `comment`. `GET /me/orders/{order_key}` also does not return `comment`, so this run checks only the repeated `id`.
