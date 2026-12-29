# Other guest order

Goal: guest B cannot read guest A's order. The guest API has no method to change order status.

Base URL: `http://127.0.0.1:8000`

On the current stand `SMSRU_API_ID` is empty, so the login code is `0000`.

Use two different phone numbers. Guest A uses `{PHONE_A}`. Guest B uses `{PHONE_B}`. After each `POST /auth/call`, use only the normalized `phone` from that response.

Keep the two tokens apart:
- guest A: `access_token_a`
- guest B: `access_token_b`

`order_id` is guest A's order. Guest B never receives a token that can read it.

Item used by `pickup_cash.md` and by the extra check:
- `service_id`: `104138`
- `product_id`: `cb7c6eba-092d-414b-b5c7-305715d61b8a`

```mermaid
sequenceDiagram
    participant GuestA
    participant GuestB
    participant API
    GuestA->>API: pickup_cash.md with PHONE_A
    API-->>GuestA: access_token_a, order_key, order_id
    GuestB->>API: POST /auth/call {phone: PHONE_B}
    API-->>GuestB: 200 phone_b
    GuestB->>API: POST /auth/code {phone_b, code: 0000}
    API-->>GuestB: 200 access_token_b
    GuestB->>API: GET /me/orders/{order_id} token B
    API-->>GuestB: 404 order not found
    GuestA->>API: GET /me/orders/{order_id} token A
    API-->>GuestA: 200 submit_state, guest_status
    GuestB->>API: PATCH /me/orders/{order_id} token B
    API-->>GuestB: 405 Method Not Allowed
    GuestA->>API: GET /me/orders/{order_id} token A
    API-->>GuestA: 200 same submit_state and guest_status
    GuestB->>API: POST /me/orders token B, Idempotency-Key=order_key
    API-->>GuestB: 404 order not found
    GuestB->>API: GET /me/orders/{order_id} token B
    API-->>GuestB: 404 order not found
    GuestA->>API: GET /me/orders/{order_id} token A
    API-->>GuestA: 200 same order_id
```

## Step 1

Guest A completes `pickup_cash.md`. In that file, replace `{PHONE}` with `{PHONE_A}`.

From `pickup_cash.md` save:
- `access_token` as `access_token_a`
- `order_key`
- `order_id`

`pickup_cash.md` expects `order_id` to equal `order_key`. After this step, every guest A call uses `Authorization: Bearer {access_token_a}`. Do not use `access_token_a` for guest B.

## Step 2

Guest B: `POST /auth/call` and `POST /auth/code` with `{PHONE_B}`.

`POST /auth/call`

```json
{"phone": "{PHONE_B}"}
```

Expected: `200`. Save the response field `phone` as `phone_b`.

`POST /auth/code`

```json
{"phone": "{phone_b}", "code": "0000"}
```

Expected: `200`, `token_type="bearer"`. Save `access_token` as `access_token_b`. Every later guest B call uses `Authorization: Bearer {access_token_b}`.

## Step 3

`GET /me/orders/{order_id}`

Headers: `Authorization: Bearer {access_token_b}`

Use guest A's `{order_id}` from step 1. Use guest B's token, not `access_token_a`.

Expected: `404`, `detail="order not found"`.

## Step 4

`GET /me/orders/{order_id}`

Headers: `Authorization: Bearer {access_token_a}`

Use the same `{order_id}` from step 1. Use guest A's token, not `access_token_b`.

Expected: `200`, `id="{order_id}"`. Save `submit_state` and `guest_status`.

## Step 5

`PATCH /me/orders/{order_id}`

Headers: `Authorization: Bearer {access_token_b}`

```json
{"guest_status": "Готовится"}
```

Expected: `405`, `detail="Method Not Allowed"`. The guest API has only `GET /me/orders/{order_id}` on this path.

Then `GET /me/orders/{order_id}` with `Authorization: Bearer {access_token_a}`.

Expected: `200`, `id="{order_id}"`. `submit_state` and `guest_status` match the values saved in step 4.

## Step 6

Guest B repeats checkout with guest A's key.

`POST /me/orders`

Headers: `Authorization: Bearer {access_token_b}`, `Idempotency-Key: {order_key}`

```json
{
  "payment": "on_receipt",
  "fulfillment": "pickup",
  "items": [
    {
      "service_id": "104138",
      "product_id": "cb7c6eba-092d-414b-b5c7-305715d61b8a",
      "size_id": null,
      "quantity": 1
    }
  ],
  "comment": "e2e other guest same key",
  "time": "asap"
}
```

Use `{order_key}` from step 1. Do not create a new key for this call. Use `access_token_b`, not `access_token_a`.

Expected: `404`, `detail="order not found"`. The response has no `id` and no `confirmation_url`. Guest A's order is unchanged.

Then `GET /me/orders/{order_id}` with `Authorization: Bearer {access_token_b}`.

Expected: `404`, `detail="order not found"`.

Then `GET /me/orders/{order_id}` with `Authorization: Bearer {access_token_a}`.

Expected: `200`, `id="{order_id}"`.
