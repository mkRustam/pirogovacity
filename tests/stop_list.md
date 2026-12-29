# Item on stop list

Goal: the guest cannot order a dish that is stopped.

Base URL: `http://127.0.0.1:8000`

On the current stand `SMSRU_API_ID` is empty, so the login code is `0000`.

Replace `{PHONE}` with the guest phone used for this run. This scenario does not name a specific number. `POST /auth/call` returns the normalized `phone`.

Stopped item from `GET /stop-list` and `GET /services/103037/menu` on 2026-12-27:

- `service_id`: `103037`
- `product_id`: `833e14a1-882a-4ecb-9b09-798b60d21754`
- name: `Грушевый лимонад`
- `stopped`: `true`

The place must be open: `POST /me/orders` returns `422` with `detail="place is closed"` when `GET /place` has `open=false`. That check runs before the stop-list check.

Order only this dish. Confirm it is still stopped in steps 4, 5, and 6. If any of those checks is not `stopped=true`, stop the run. Do not substitute another dish. A successful `POST /me/orders` would mean the dish was not rejected.

This dish has `size_id` `null`. Do not send `size_id` in step 8.

`POST /me/orders` and `GET /me/orders/{order_key}` require `Authorization: Bearer {access_token}`.

```mermaid
sequenceDiagram
    participant Tester
    participant API as Guest API
    Tester->>API: POST /auth/call {"phone": "{PHONE}"}
    API-->>Tester: 200 {"phone"}
    Note over Tester: save phone from the response
    Tester->>API: POST /auth/code {"phone": "{phone}", "code": "0000"}
    API-->>Tester: 200 {"access_token"}
    Note over Tester: save access_token
    Tester->>API: GET /place
    API-->>Tester: 200 open=true
    Tester->>API: GET /services/103037/menu
    API-->>Tester: 200 Грушевый лимонад stopped=true
    Note over Tester: save product_id
    Tester->>API: GET /stop-list/{product_id}
    API-->>Tester: 200 in_stop_list=true stopped=true
    Tester->>API: POST /stop-list/check product_id={product_id}
    API-->>Tester: 200 items[0].stopped=true
    Note over Tester: create UUID and save as order_key
    Tester->>API: POST /me/orders product_id={product_id} Idempotency-Key={order_key}
    API-->>Tester: 409 detail="item is in the stop list"
    Tester->>API: GET /me/orders/{order_key}
    API-->>Tester: 404 detail="order not found"
```

## Step 1

`POST /auth/call`

```json
{"phone": "{PHONE}"}
```

Expected: `200`. Save `phone` from the response body. Use this saved `phone` in step 2.

## Step 2

`POST /auth/code`

```json
{"phone": "{phone}", "code": "0000"}
```

Expected: `200`. Save `access_token` from the response body. Next calls that need a guest session use `Authorization: Bearer {access_token}`.

## Step 3

`GET /place`

Expected: `200`, `open=true`. If `open=false`, stop the run. A closed place makes `POST /me/orders` return `422` with `detail="place is closed"` before the stop-list check.

## Step 4

`GET /services/103037/menu`

Expected: `200`. Find the dish with name `Грушевый лимонад` and `product_id=833e14a1-882a-4ecb-9b09-798b60d21754`. Save that `product_id`. Check `stopped=true`. Do not copy a `size_id` from this menu into the order. If the dish is missing or `stopped` is not `true`, stop the run.

## Step 5

`GET /stop-list/{product_id}`

Expected: `200`, `product_id` matches the saved value, `in_stop_list=true`, `stopped=true`. If `stopped` is not `true`, stop the run.

## Step 6

`POST /stop-list/check`

```json
{
  "items": [
    { "product_id": "{product_id}" }
  ]
}
```

Expected: `200`. `items` has one object. That object has the saved `product_id`, `in_stop_list=true`, and `stopped=true`. If `stopped` is not `true`, stop the run.

## Step 7

Create a UUID and save it as `order_key`. Use this same value as `Idempotency-Key` in step 8 and as the path id in step 9.

## Step 8

`POST /me/orders`

Headers: `Authorization: Bearer {access_token}`, `Idempotency-Key: {order_key}`

```json
{
  "payment": "on_receipt",
  "fulfillment": "pickup",
  "items": [
    {
      "service_id": "103037",
      "product_id": "{product_id}",
      "quantity": 1
    }
  ],
  "time": "asap"
}
```

Use the `product_id` saved in step 4. Expected: `409`, `detail="item is in the stop list"`. Do not treat `200` as success. No order is created.

## Step 9

`GET /me/orders/{order_key}`

Headers: `Authorization: Bearer {access_token}`

Expected: `404`, `detail="order not found"`.
